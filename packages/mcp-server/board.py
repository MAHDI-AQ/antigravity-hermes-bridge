"""Unified SQLite-backed Swarm v2 board service, channels, roster, claims, and screenshot indexing."""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
import uuid

import db as db_mod
import models
import store

MAX_BOARD_MESSAGES = 1000
MAX_SCREENSHOTS = 24

_SCREENSHOT_RE = re.compile(r"(?im)^\s*(?:[-*]\s*)?Screenshot\s*:\s*`?([^|`\r\n]+?)`?(?:\s*\|\s*(.*?))?\s*$")
_ROLE_WORKER_NAME_RE = re.compile(r"^(?:narrator|monitor)(?:-\d+)?$", re.IGNORECASE)

# Single canonical exports shared with db.py and wakeup.py
ScopeConflictError = db_mod.ScopeConflictError
channel_display_name = db_mod.channel_display_name
extract_mentions = db_mod.extract_mentions
extract_channel_mentions = db_mod.extract_channel_mentions
effective_member_channels = db_mod.effective_member_channels
sees_in = db_mod.sees_in
compute_visible_unread = db_mod.compute_visible_unread
_mention_matches_name = db_mod._mention_matches_name


def find_member_ci(members: dict[str, Any], target: str | None) -> tuple[str | None, dict[str, Any] | None]:
    """Find a member entry by exact or case-insensitive name."""
    clean = str(target or "").strip().lstrip("@")
    if not clean or not isinstance(members, dict):
        return None, None
    if clean in members and isinstance(members[clean], dict):
        return clean, members[clean]
    low = clean.lower()
    for mname, mrec in members.items():
        if mname.lower() == low and isinstance(mrec, dict):
            return mname, mrec
    return None, None


def resolve_board_location(
    swarm_id: str | None = None,
    *,
    state_dir: Path | str | None = None,
    board_dir: Path | str | None = None,
) -> tuple[str, Path, Path]:
    """Resolve `(swarm_id, board_file, legacy_lock_placeholder)` cleanly for state_dir or direct board_dir."""
    sid = store.sanitize_swarm_id(swarm_id or os.environ.get("HERMES_A2A_SWARM_ID")) or "default"
    if board_dir is not None:
        bdir_norm = store.normalize_local_path(str(board_dir))
        bdir = Path(bdir_norm) if bdir_norm else Path(str(board_dir))
        if (bdir / "swarms").is_dir() and not (bdir / "board.json").is_file():
            paths = store.resolve_swarm_paths(sid, state_dir=bdir)
            return paths.swarm_id, paths.board_file, paths.swarm_dir / "board.lock"
        return sid, bdir / "board.json", bdir / "board.lock"
    sdir = Path(store.normalize_local_path(str(state_dir))) if state_dir is not None else None
    paths = store.resolve_swarm_paths(sid, state_dir=sdir)
    return paths.swarm_id, paths.board_file, paths.swarm_dir / "board.lock"


def read_archived_messages(board_file: Path) -> list[dict[str, Any]]:
    """Read legacy archived messages from `board_archive.jsonl` if present on disk."""
    archive_file = board_file.with_name("board_archive.jsonl")
    if not archive_file.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        with archive_file.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    out.append(item)
    except OSError:
        return []
    return out


def count_archived_messages(board_file: Path) -> int:
    """Count non-empty lines in legacy `board_archive.jsonl` without caching stale stats."""
    archive_file = board_file.with_name("board_archive.jsonl")
    if not archive_file.is_file():
        return 0
    try:
        with archive_file.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for raw_line in fh if raw_line.strip())
    except OSError:
        return 0


def _advance_contiguous_last_read(
    agent: str,
    member_rec: dict[str, Any],
    messages: list[dict[str, Any]],
    channels_map: dict[str, Any],
    *,
    head: int,
) -> int:
    """Advance `member_rec['lastReadSeq']` contiguously without jumping past earlier unread visible messages."""
    cur_lr = int(member_rec.get("lastReadSeq") or 0)
    _, unseen = compute_visible_unread(agent, member_rec, messages, channels_map)
    new_lr = max(cur_lr, min(unseen) - 1) if unseen else max(cur_lr, int(head or 0))
    member_rec["lastReadSeq"] = new_lr
    return new_lr


def _resolve_screenshot_path(raw_path: str, base_ws: str | None = None) -> str | None:
    cleaned = str(raw_path or "").strip().strip("`\"'")
    if not cleaned:
        return None
    norm = store.normalize_local_path(cleaned)
    if not norm:
        return None
    p = Path(norm)
    if not p.is_absolute():
        if ".." in p.parts:
            return None
        if base_ws and str(base_ws).strip():
            ws_norm = store.normalize_local_path(base_ws)
            if not ws_norm:
                return None
            ws_resolved = Path(ws_norm).resolve()
            try:
                cand = (ws_resolved / p).resolve()
                if not cand.is_relative_to(ws_resolved):
                    return None
                return str(cand)
            except OSError:
                return None
    return str(p)


def extract_screenshots(
    board: dict[str, Any],
    tasks: list[dict[str, Any]] | None = None,
    *,
    workspace_path: str | None = None,
    frames_dir: str | Path | None = None,
    limit: int = MAX_SCREENSHOTS,
) -> list[dict[str, Any]]:
    """Extract `Screenshot: <path> | <caption>` frames from Tier-2 worker posts and task artifacts."""
    members_map = board.get("members") if isinstance(board.get("members"), dict) else {}
    sender_wt_map: dict[str, str] = {}
    for mname, mrec in members_map.items():
        if isinstance(mrec, dict) and mrec.get("worktreePath"):
            sender_wt_map[str(mname).strip().lower()] = str(mrec["worktreePath"])
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        t_meta = t.get("metadata") or {}
        t_wcfg = t_meta.get("workerConfig") or {}
        t_wn = str(t_wcfg.get("worker_name") or "").strip().lower()
        t_wt = t_meta.get("worktreePath") or t_wcfg.get("workdir")
        if t_wn and t_wt and t_wn not in sender_wt_map:
            sender_wt_map[t_wn] = str(t_wt)

    clamped_limit = max(1, int(limit))
    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    frames_str = str(frames_dir) if frames_dir else None

    def _try_add(entry: dict[str, Any]) -> bool:
        raw_p = str(entry["path"])
        try:
            key = os.path.normcase(os.path.realpath(raw_p)) if os.path.isabs(raw_p) else os.path.normcase(raw_p)
        except OSError:
            key = os.path.normcase(raw_p)
        if key in seen_keys:
            return False
        seen_keys.add(key)
        deduped.append(entry)
        return len(deduped) >= clamped_limit

    msgs_rev = sorted(
        (m for m in (board.get("messages") or []) if isinstance(m, dict) and not isinstance(m.get("control"), dict)),
        key=lambda m: int(m.get("seq") or 0),
        reverse=True,
    )
    for m in msgs_rev:
        sender = str(m.get("sender") or "")
        srole = str(m.get("senderRole") or (members_map.get(sender) or {}).get("role") or "").lower()
        if srole in (models.Role.COORDINATOR.value, models.Role.MONITOR.value, models.Role.NARRATOR.value, models.Role.SUBAGENT.value):
            continue
        if _ROLE_WORKER_NAME_RE.match(sender):
            continue
        text = "\n".join(x for x in (str(m.get("summary") or ""), str(m.get("details") or "")) if x)
        if not text:
            continue
        seq = int(m.get("seq") or 0)
        ts = str(m.get("createdAt") or "")
        sender_wt = sender_wt_map.get(sender.strip().lower())
        bases = [b for b in (frames_str, sender_wt, workspace_path) if b and str(b).strip()]
        done = False
        for match in _SCREENSHOT_RE.finditer(text):
            raw_shot = match.group(1)
            resolved: str | None = None
            first_resolved: str | None = None
            for base in bases:
                cand_res = _resolve_screenshot_path(raw_shot, base)
                if not cand_res:
                    continue
                if first_resolved is None:
                    first_resolved = cand_res
                if Path(cand_res).is_file():
                    resolved = cand_res
                    break
            if resolved is None:
                resolved = first_resolved or _resolve_screenshot_path(raw_shot, frames_str or workspace_path)
            if not resolved:
                continue
            if _try_add({
                "path": resolved,
                "caption": str(match.group(2) or "").strip()[:90],
                "agent": sender or "worker",
                "seq": seq,
                "time": ts,
            }):
                done = True
                break
        if done:
            break

    if len(deduped) < clamped_limit:
        task_entries: list[dict[str, Any]] = []
        for t in tasks or []:
            if not isinstance(t, dict):
                continue
            meta = t.get("metadata") or {}
            wcfg = meta.get("workerConfig") or {}
            task_ws = frames_str or meta.get("worktreePath") or wcfg.get("workdir") or workspace_path
            agent = str(wcfg.get("worker_name") or t.get("id") or "worker")
            t_time = str(((t.get("status") or {}).get("timestamp")) or meta.get("createdAt") or "")
            for art in t.get("artifacts") or []:
                if not isinstance(art, dict):
                    continue
                for part in art.get("parts") or []:
                    if not isinstance(part, dict) or part.get("text") is None:
                        continue
                    for match in _SCREENSHOT_RE.finditer(str(part["text"])):
                        resolved = _resolve_screenshot_path(match.group(1), task_ws)
                        if not resolved:
                            continue
                        task_entries.append({
                            "path": resolved,
                            "caption": str(match.group(2) or "").strip()[:90],
                            "agent": agent,
                            "seq": 0,
                            "time": t_time,
                        })
        task_entries.sort(key=lambda e: str(e.get("time") or ""), reverse=True)
        for entry in task_entries:
            if _try_add(entry):
                break

    deduped.reverse()
    return deduped


class BoardService:
    """SQLite WAL-backed, event-driven v2 Swarm Board service with transactional deliveries."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self._store = store.SwarmStore(state_dir)
        self._listeners: list[Callable[[str, str, dict[str, Any]], None]] = []

    @property
    def state_dir(self) -> Path:
        return self._store.state_dir

    @property
    def db(self) -> db_mod.SwarmDB:
        return self._store.db

    def _resolve_db_and_sid(
        self,
        swarm_id: str | None = None,
        *,
        board_dir: Path | str | None = None,
    ) -> tuple[db_mod.SwarmDB, str]:
        sid = store.sanitize_swarm_id(swarm_id or os.environ.get("HERMES_A2A_SWARM_ID")) or "default"
        if board_dir is not None:
            bdir = Path(store.assert_safe_local_path(board_dir))
            # If board_dir is `<state_dir>/swarms/<sid>`, reuse `<state_dir>`'s canonical DB
            if bdir.parent.name == "swarms":
                return db_mod.get_db(bdir.parent.parent), store.sanitize_swarm_id(bdir.name) or sid
            if (bdir / "swarms").is_dir() or (bdir / "swarm.db").is_file():
                return db_mod.get_db(bdir), sid
            return db_mod.get_db(bdir), sid
        return self.db, sid

    def add_listener(self, callback: Callable[[str, str, dict[str, Any]], None]) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[str, str, dict[str, Any]], None]) -> None:
        self._listeners = [cb for cb in self._listeners if cb is not callback]

    def _emit(self, swarm_id: str, event_type: str, payload: dict[str, Any]) -> None:
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        for cb in list(self._listeners):
            try:
                cb(sid, event_type, payload)
            except Exception:
                pass

    def read_board(
        self,
        swarm_id: str = "default",
        *,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        return target_db.read_board_dict(sid)

    def head_seq(self, board: dict[str, Any]) -> int:
        msgs = board.get("messages") or []
        max_msg_seq = max((int(m.get("seq") or 0) for m in msgs if isinstance(m, dict)), default=0)
        next_seq = int(board.get("nextSeq") or 1)
        return max(max_msg_seq, max(0, next_seq - 1))

    def post_message(
        self,
        *,
        sender: str,
        summary: str,
        msg_type: str = models.MessageType.POST.value,
        channel: str = models.DEFAULT_CHANNEL,
        to: list[str] | None = None,
        details: str = "",
        files: list[str] | None = None,
        refs: list[dict[str, Any]] | None = None,
        reply_to: int | str | None = None,
        thread_id: str | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        sender_role: str | None = None,
        control: dict[str, Any] | None = None,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        created_msg, deliveries = target_db.post_message(
            swarm_id=sid,
            sender=sender,
            summary=summary,
            msg_type=msg_type,
            channel=channel,
            to=to,
            details=details,
            files=files,
            refs=refs,
            reply_to=reply_to,
            thread_id=thread_id,
            task_id=task_id,
            context_id=context_id,
            sender_role=sender_role,
            control=control,
        )
        self._emit(sid, "board_post", {"message": created_msg, "seq": created_msg["seq"], "deliveries": deliveries})
        return created_msg

    def read_messages(
        self,
        *,
        swarm_id: str | None = None,
        since: int | None = None,
        seqs: list[int] | None = None,
        status: bool = False,
        agent: str | None = None,
        channel: str | None = None,
        mention: str | None = None,
        sender: str | None = None,
        msg_type: str | None = None,
        limit: int = 100,
        mark_read_by: str | None = None,
        include_control: bool = True,
        include_archive: bool = False,
        before_seq: int | None = None,
        search: str | None = None,
        full: bool = False,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        if status:
            return self.get_status(swarm_id=swarm_id, board_dir=board_dir)

        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        max_limit = 2000 if full else 500
        clamped = max(1, min(max_limit, int(limit)))
        ch_raw = str(channel).strip() if channel is not None else ""
        is_all_channels = ch_raw == "*"
        norm_ch = models.normalize_channel_name(ch_raw) if (ch_raw and not is_all_channels) else None
        norm_type = models.normalize_message_type(msg_type) if msg_type else None
        mention_low = mention.strip().lstrip("@").lower() if mention else None
        sender_low = sender.strip().lower() if sender else None
        search_q = search.strip().lower() if search and str(search).strip() else None
        seq_set = {int(s) for s in seqs if int(s) > 0} if seqs is not None else None
        reader_agent = str(agent or mark_read_by or "").strip()

        effective_since: int | None = int(since) if since is not None else None
        if effective_since == 0 and before_seq is None and not full:
            effective_since = None
        before_val: int | None = int(before_seq) if before_seq is not None else None

        board = target_db.read_board_dict(sid)
        msgs = [m for m in (board.get("messages") or []) if isinstance(m, dict)]
        msgs.sort(key=lambda m: int(m.get("seq") or 0))
        _ = include_archive  # Unified SQLite corpus retains full message history without truncation.
        head = self.head_seq(board)
        channels_map = board.get("channels") or {}
        members = board.get("members") or {}

        if seq_set is not None:
            selected = [m for m in msgs if int(m.get("seq") or 0) in seq_set]
        else:
            filtered = msgs
            if effective_since is not None:
                filtered = [m for m in filtered if int(m.get("seq") or 0) > effective_since]
            if before_val is not None:
                filtered = [m for m in filtered if int(m.get("seq") or 0) < before_val]
            if not include_control:
                filtered = [m for m in filtered if not isinstance(m.get("control"), dict)]
            if norm_ch:
                filtered = [m for m in filtered if models.normalize_channel_name(m.get("channel")) == norm_ch]
            elif not is_all_channels and reader_agent:
                _, mrec = find_member_ci(members, reader_agent)
                eff_chs = effective_member_channels((mrec or {}).get("role"), (mrec or {}).get("channels"), reader_agent)
                filtered = [m for m in filtered if sees_in(reader_agent, eff_chs, m, channels_map)]
            if sender_low:
                filtered = [m for m in filtered if str(m.get("sender") or "").lower() == sender_low]
            if norm_type:
                filtered = [m for m in filtered if models.normalize_message_type(m.get("type")) == norm_type]
            if mention_low:
                def _matches_mention(m: dict[str, Any]) -> bool:
                    for x in (m.get("mentions") or []):
                        xl = str(x).strip().lstrip("@").lower()
                        if mention_low == "all":
                            if xl == "all":
                                return True
                        elif _mention_matches_name(xl, mention_low) or _mention_matches_name(mention_low, xl):
                            return True
                    return False
                filtered = [m for m in filtered if _matches_mention(m)]
            if search_q:
                filtered = [
                    m for m in filtered
                    if search_q in str(m.get("summary") or "").lower()
                    or search_q in str(m.get("details") or "").lower()
                    or search_q in str(m.get("sender") or "").lower()
                ]
            selected = filtered[-clamped:] if effective_since is None else filtered[:clamped]

        if mark_read_by and str(mark_read_by).strip() and target_db.swarm_exists(sid):
            selected_seqs = {int(m.get("seq") or 0) for m in selected if int(m.get("seq") or 0) > 0}
            target_db.mark_messages_read(sid, str(mark_read_by).strip(), selected_seqs=selected_seqs, advance_contiguous=True)
            board = target_db.read_board_dict(sid)
            msgs = [m for m in (board.get("messages") or []) if isinstance(m, dict)]
            members = board.get("members") or {}

        result: dict[str, Any] = {
            "swarmId": sid,
            "head": head,
            "count": len(selected),
            "messages": selected,
        }
        if reader_agent:
            _, r_rec = find_member_ci(members, reader_agent)
            vis_cnt, unseen_seqs = compute_visible_unread(reader_agent, r_rec, msgs, channels_map)
            result["visibleUnread"] = vis_cnt
            result["unseen"] = unseen_seqs
        return result

    def channel_action(
        self,
        op: str,
        *,
        channel: str | None = None,
        topic: str = "",
        description: str = "",
        members: list[str] | None = None,
        actor: str = "coordinator",
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        res = target_db.channel_action(
            sid,
            op,
            channel=channel,
            topic=topic,
            description=description,
            members=members,
            actor=actor,
        )
        ctl = res.get("controlMessage")
        if isinstance(ctl, dict):
            self._emit(sid, "channel_updated", {"op": str(op).strip().lower(), "channel": channel_display_name(channel), "seq": ctl["seq"]})
        return res

    def upsert_member(
        self,
        name: str,
        *,
        role: str = models.Role.WORKER.value,
        tier: int = 2,
        runtime: str = "hermes",
        state: str = models.MemberState.WORKING.value,
        assignment: str | None = None,
        channels: list[str] | None = None,
        parent: str | None = "coordinator",
        parent_task_id: str | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        workdir: str | None = None,
        worktree_path: str | None = None,
        worktree_branch: str | None = None,
        wait_since: str | None = None,
        killed: bool | None = None,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        entry = target_db.upsert_member(
            sid,
            name,
            role=role,
            tier=tier,
            runtime=runtime,
            state=state,
            assignment=assignment,
            channels=channels,
            parent=parent,
            parent_task_id=parent_task_id,
            task_id=task_id,
            context_id=context_id,
            session_id=session_id,
            conversation_id=conversation_id,
            model=model,
            provider=provider,
            workdir=workdir,
            worktree_path=worktree_path,
            worktree_branch=worktree_branch,
            wait_since=wait_since,
            killed=killed,
        )
        self._emit(sid, "member_updated", {"member": entry.get("name") or name, "state": entry.get("state")})
        return entry

    def kill_member(
        self,
        name: str,
        *,
        role: str | None = None,
        runtime: str | None = None,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        res = target_db.kill_member(sid, name, role=role, runtime=runtime)
        self._emit(sid, "member_killed", {"member": res["member"]["name"], "droppedDeliveries": res["droppedDeliveries"]})
        return res

    def close_swarm(
        self,
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        res = target_db.close_swarm(sid)
        self._emit(sid, "swarm_closed", {"swarmId": sid, "closed": True, "archived": True})
        return res

    def mint_capability_token(
        self,
        member_name: str,
        *,
        role: str = models.Role.WORKER.value,
        signing_key: str,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> str:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        return target_db.mint_member_capability_token(sid, member_name, role, signing_key)

    def set_member_wait(
        self,
        name: str,
        *,
        waiting: bool,
        last_read_seq: int | None = None,
        read_seqs: list[int] | None = None,
        waiter_id: str | None = None,
        advance_contiguous: bool = False,
        on_timeout: bool = False,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        return target_db.set_member_wait(
            sid,
            name,
            waiting=waiting,
            last_read_seq=last_read_seq,
            read_seqs=read_seqs,
            waiter_id=waiter_id,
            advance_contiguous=advance_contiguous,
            on_timeout=on_timeout,
        )

    def mark_member_read(
        self,
        name: str,
        seq: int,
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> int:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        target_seq = max(0, int(seq or 0))
        if not name or target_seq <= 0:
            return 0
        return target_db.mark_messages_read(sid, name, advance_contiguous=False, min_last_read_seq=target_seq)

    def upsert_subagents(
        self,
        parent_worker: str,
        records: list[dict[str, Any]],
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> None:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        target_db.upsert_subagents(sid, parent_worker, records)
        self._emit(sid, "subagents_updated", {"parentWorker": parent_worker, "count": len(records)})

    def claim_scope(
        self,
        *,
        scope: str,
        holder: str,
        notes: str = "",
        task_id: str | None = None,
        worktree_path: str | None = None,
        force: bool = False,
        ttl_seconds: float | None = 3600.0,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        res = target_db.claim_scope(
            swarm_id=sid,
            scope=scope,
            holder=holder,
            notes=notes,
            task_id=task_id,
            worktree_path=worktree_path,
            force=force,
            ttl_seconds=ttl_seconds,
        )
        self._emit(sid, "claim_updated", {"scope": res["claimed"]["scope"], "holder": holder})
        return res

    def release_scope(
        self,
        *,
        scope: str | None = None,
        holder: str | None = None,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        res = target_db.release_scope(swarm_id=sid, scope=scope, holder=holder)
        if res.get("released"):
            self._emit(sid, "claim_updated", {"released": res["released"]})
        return res

    def list_claims(
        self,
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        return target_db.list_claims(sid)

    def set_plan(
        self,
        plan: dict[str, Any],
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(plan, dict):
            raise ValueError("`plan` must be an object.")
        raw_goal = plan.get("goal")
        clean_goal: dict[str, str] | None = None
        if isinstance(raw_goal, dict):
            clean_goal = {
                "title": str(raw_goal.get("title") or "").strip(),
                "line": str(raw_goal.get("line") or "").strip(),
            }
        elif isinstance(raw_goal, str) and raw_goal.strip():
            clean_goal = {"title": raw_goal.strip(), "line": ""}

        raw_tasks = plan.get("tasks")
        clean_tasks: dict[str, Any] | list[dict[str, Any]] = {}
        if isinstance(raw_tasks, dict):
            clean_tasks = {str(k).strip().lstrip("@"): v for k, v in raw_tasks.items() if str(k).strip()}
        elif isinstance(raw_tasks, list):
            clean_tasks = [dict(t) for t in raw_tasks if isinstance(t, dict)]

        clean_threads: list[dict[str, Any]] = []
        for idx, th in enumerate(plan.get("threads") or []):
            if not isinstance(th, dict):
                continue
            tid = str(th.get("id") or f"t-{idx + 1}").strip()
            task_refs = th.get("tasks") if isinstance(th.get("tasks"), list) else (th.get("workstreams") or [])
            clean_threads.append({
                "id": tid,
                "title": str(th.get("title") or tid).strip(),
                "goal": str(th.get("goal") or "").strip(),
                "now": str(th.get("now") or "").strip(),
                "state": str(th.get("state") or "").strip(),
                "tasks": [str(x).strip().lstrip("@") for x in task_refs if str(x).strip()],
            })

        ts = models.now_iso()
        summary_text = str(plan.get("summary") or (clean_goal["line"] if clean_goal else "") or "").strip()
        plan_doc: dict[str, Any] = {
            "summary": summary_text,
            "threads": clean_threads,
            "tasks": clean_tasks,
            "updatedAt": ts,
        }
        if clean_goal is not None:
            plan_doc["goal"] = clean_goal

        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        res = target_db.set_plan(
            sid,
            plan_doc,
            title=(clean_goal.get("title") if clean_goal else None),
            goal=(clean_goal.get("line") if clean_goal else None),
        )
        self._emit(sid, "plan_updated", {"plan": plan_doc})
        return res

    def enqueue_pending_mention(
        self,
        worker_name: str,
        entry: dict[str, Any],
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> list[dict[str, Any]]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        return target_db.enqueue_pending_mention(sid, worker_name, entry)

    def drain_pending_mentions(
        self,
        worker_name: str,
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> list[dict[str, Any]]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        return target_db.drain_pending_mentions(sid, worker_name)

    def get_status(
        self,
        *,
        swarm_id: str | None = None,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        board = target_db.read_board_dict(sid)
        meta = target_db.read_meta(sid) or models.default_swarm_meta(sid)
        msgs = [m for m in (board.get("messages") or []) if isinstance(m, dict)]
        channels_map = board.get("channels") or {}
        members = dict(board.get("members") or {})
        roster: list[dict[str, Any]] = []
        for mname, mrec in members.items():
            if not isinstance(mrec, dict):
                continue
            vis_cnt, _ = compute_visible_unread(mname, mrec, msgs, channels_map)
            eff_chs = effective_member_channels(mrec.get("role"), mrec.get("channels"), mname)
            roster.append({
                "name": mname,
                "role": mrec.get("role") or models.Role.WORKER.value,
                "state": mrec.get("state") or models.MemberState.WAITING.value,
                "waitSince": mrec.get("waitSince"),
                "lastReadSeq": int(mrec.get("lastReadSeq") or 0),
                "visibleUnread": vis_cnt,
                "channels": ["*" if c == "*" else channel_display_name(c) for c in eff_chs],
                "model": mrec.get("model"),
            })
        return {
            "swarmId": sid,
            "title": meta.get("title") or board.get("title") or sid,
            "head": self.head_seq(board),
            "members": members,
            "roster": roster,
            "channels": list(channels_map.values()),
            "claims": dict(board.get("claims") or {}),
            "pendingMentions": {k: len(v) for k, v in (board.get("pendingMentions") or {}).items() if v},
            "updatedAt": board.get("updatedAt"),
        }

    def message_matches_target(
        self,
        msg: dict[str, Any],
        *,
        target: str,
        board: dict[str, Any],
        mentions_only: bool = True,
    ) -> bool:
        if not isinstance(msg, dict) or isinstance(msg.get("control"), dict):
            return False
        if str(msg.get("senderRole") or "").lower() == models.Role.SUBAGENT.value or int(msg.get("senderTier") or 2) == 3:
            return False
        sender_low = str(msg.get("sender") or "").strip().lower()
        tlow = str(target or "coordinator").strip().lstrip("@").lower()
        if sender_low == tlow:
            return False
        if not mentions_only:
            _, mem = find_member_ci(board.get("members") or {}, target)
            eff_chs = effective_member_channels((mem or {}).get("role"), (mem or {}).get("channels"), target)
            return sees_in(target, eff_chs, msg, board.get("channels") or {})

        raw_mentions = [str(x).strip().lstrip("@").lower() for x in (msg.get("mentions") or []) if str(x).strip()]
        if msg.get("mentions") is None:
            for x in extract_mentions(str(msg.get("summary") or msg.get("text") or "")):
                if x.lower() not in raw_mentions:
                    raw_mentions.append(x.lower())
        if "all" in raw_mentions or tlow in raw_mentions:
            return True
        if "-" in tlow:
            prefix, _, suffix = tlow.rpartition("-")
            if suffix.isdigit() and prefix in raw_mentions:
                return True

        if tlow == models.Role.COORDINATOR.value and not raw_mentions:
            mtype = str(msg.get("type") or "").lower()
            raw_kind = str(msg.get("kind") or mtype).lower()
            summary_low = str(msg.get("summary") or "").strip().lower()
            if mtype in (models.MessageType.QUESTION.value, models.MessageType.ESCALATION.value, models.MessageType.HANDOFF.value):
                return True
            if raw_kind in ("question", "escalation", "blocker", "handoff", "handoff_ready", "approval_request"):
                return True
            if summary_low.startswith(("[done]", "[stall]")):
                return True

        chan_mentions = [models.normalize_channel_name(c) for c in (msg.get("channelMentions") or [])]
        if chan_mentions:
            _, mem = find_member_ci(board.get("members") or {}, target)
            eff_chs = effective_member_channels((mem or {}).get("role"), (mem or {}).get("channels"), target)
            channels_map = board.get("channels") or {}
            for ch in chan_mentions:
                ch_rec = channels_map.get(ch)
                if isinstance(ch_rec, dict) and ch_rec.get("archived"):
                    continue
                if "*" in eff_chs or ch in eff_chs:
                    return True

        if tlow == models.Role.COORDINATOR.value and str(msg.get("senderRole") or "").strip().lower() != models.Role.COORDINATOR.value:
            for mem_key, mem_rec in (board.get("members") or {}).items():
                if not isinstance(mem_rec, dict) or bool(mem_rec.get("killed")) or str(mem_rec.get("state") or "").lower() == models.MemberState.KILLED.value:
                    continue
                if str(mem_rec.get("runtime") or "").strip().lower() != "antigravity":
                    continue
                mlow = str(mem_key or "").strip().lower()
                mrole = str(mem_rec.get("role") or "").strip().lower()
                if mlow == sender_low or mlow in (models.Role.COORDINATOR.value, models.Role.PRIMARY.value) or mrole in (models.Role.COORDINATOR.value, models.Role.PRIMARY.value, models.Role.SUBAGENT.value):
                    continue
                if not models.is_member_actively_waiting(mem_rec.get("waiterId"), mem_rec.get("waitExpiresAt")):
                    if self.message_matches_target(msg, target=str(mem_key), board=board, mentions_only=True):
                        return True
        return False

    async def wait_for_update(
        self,
        *,
        swarm_id: str = "default",
        since: int = 0,
        target: str = "coordinator",
        mentions_only: bool = True,
        timeout_seconds: float = 300.0,
        board_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Reactive zero-polling wait on SQLite notifier waking on mentions, kill, or swarm close."""
        target_db, sid = self._resolve_db_and_sid(swarm_id, board_dir=board_dir)
        since_int = max(0, int(since))
        try:
            raw_timeout = float(timeout_seconds)
        except (TypeError, ValueError):
            raw_timeout = 300.0
        if not math.isfinite(raw_timeout):
            raw_timeout = 300.0
        timeout = max(0.2, min(1800.0, raw_timeout))
        deadline = time.monotonic() + timeout
        waiter_id = uuid.uuid4().hex
        wait_set = False
        wait_cleared = False

        def _check() -> dict[str, Any] | None:
            if not target_db.swarm_exists(sid):
                return None
            board = target_db.read_board_dict(sid)
            head = self.head_seq(board)
            if str(board.get("lifecycle") or "active") != "active":
                return {"woken": True, "timedOut": False, "reason": "swarm_closed", "swarmId": sid, "head": head, "messages": []}
            _, mem = find_member_ci(board.get("members") or {}, target)
            if isinstance(mem, dict) and (bool(mem.get("killed")) or str(mem.get("state") or "").lower() == "killed"):
                return {"woken": True, "timedOut": False, "reason": "killed", "swarmId": sid, "head": head, "messages": []}
            msgs = [m for m in (board.get("messages") or []) if isinstance(m, dict) and int(m.get("seq") or 0) > since_int]
            msgs.sort(key=lambda m: int(m.get("seq") or 0))
            matched = [m for m in msgs if self.message_matches_target(m, target=target, board=board, mentions_only=mentions_only)]
            if matched:
                return {"woken": True, "timedOut": False, "reason": "message", "swarmId": sid, "head": head, "messages": matched}
            return None

        def _complete_wait(matched_msgs: list[dict[str, Any]], *, timed_out: bool = False) -> None:
            nonlocal wait_cleared
            matched_seqs = [int(m.get("seq") or 0) for m in matched_msgs if int(m.get("seq") or 0) > 0]
            if target_db.swarm_exists(sid):
                target_db.set_member_wait(
                    sid,
                    target,
                    waiting=False,
                    read_seqs=matched_seqs,
                    waiter_id=waiter_id,
                    advance_contiguous=bool(matched_seqs),
                    on_timeout=timed_out,
                )
            wait_cleared = True

        # Register notifier BEFORE initial check so zero events are missed between check and wait!
        ev, _, reg_tok = target_db.notifier.register(sid, None if not mentions_only else target)
        try:
            immediate = await asyncio.to_thread(_check)
            if immediate is not None:
                if immediate.get("messages"):
                    await asyncio.to_thread(_complete_wait, immediate["messages"], timed_out=False)
                else:
                    wait_cleared = True
                return immediate

            if await asyncio.to_thread(target_db.swarm_exists, sid):
                await asyncio.to_thread(
                    target_db.set_member_wait,
                    sid,
                    target,
                    waiting=True,
                    waiter_id=waiter_id,
                    lease_seconds=timeout + 30.0,
                )
                wait_set = True

            # Re-check after setting wait flag in case an event landed concurrently
            immediate2 = await asyncio.to_thread(_check)
            if immediate2 is not None:
                await asyncio.to_thread(_complete_wait, immediate2.get("messages") or [], timed_out=False)
                return immediate2

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    head_val = await asyncio.to_thread(target_db.get_head_seq, sid)
                    await asyncio.to_thread(_complete_wait, [], timed_out=True)
                    return {"woken": False, "timedOut": True, "reason": "timeout", "swarmId": sid, "head": head_val, "messages": []}
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=min(1.0, remaining))
                except asyncio.TimeoutError:
                    pass
                hit = await asyncio.to_thread(_check)
                if hit is not None:
                    await asyncio.to_thread(_complete_wait, hit.get("messages") or [], timed_out=False)
                    return hit
        finally:
            target_db.notifier.unregister(reg_tok)
            if not wait_cleared and wait_set:
                try:
                    await asyncio.to_thread(_complete_wait, [], timed_out=True)
                except Exception:
                    pass
