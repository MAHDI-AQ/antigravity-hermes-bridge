"""Transactional SQLite-outbox MentionRouter and 3-tier wakeup classifier (zero disk polling)."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import re
import threading
import time
from typing import Any, Awaitable, Callable

import board as board_mod
import models
import store

_MAX_DEDUPE_ENTRIES = 4096
_OBSERVER_ROLES = frozenset({models.Role.MONITOR.value, models.Role.NARRATOR.value})
_OBSERVER_NAME_RE = re.compile(r"^(?:narrator|monitor)(?:-\d+)?$", re.IGNORECASE)
_DONE_OR_STALL_RE = re.compile(r"^(?:@[A-Za-z0-9_-]+[\s,:–—-]*)*\[(?:done|stall)\]", re.IGNORECASE)
_COORDINATOR_WAKE_TYPES = frozenset({
    models.MessageType.QUESTION.value,
    models.MessageType.ESCALATION.value,
    models.MessageType.HANDOFF.value,
})
_COORDINATOR_WAKE_RAW_KINDS = frozenset({
    "question",
    "blocker",
    "escalation",
    "handoff",
    "handoff_ready",
    "approval_request",
})


def _parse_sender_tier(raw: Any) -> int:
    if raw is None or raw == "":
        return 2
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 2


def classify_wake_event(msg: dict[str, Any], board: dict[str, Any] | None = None) -> str | None:
    """Classify a board message into `coordinator_wake`, `primary_wake`, or `None`."""
    if not isinstance(msg, dict) or isinstance(msg.get("control"), dict):
        return None
    if str(msg.get("status") or "open").strip().lower() != "open":
        return None
    sender_role = str(msg.get("senderRole") or "").strip().lower()
    if sender_role == models.Role.SUBAGENT.value or _parse_sender_tier(msg.get("senderTier")) == 3:
        return None

    sender = str(msg.get("sender") or "").strip().lower()
    raw_kind = str(msg.get("kind") or msg.get("type") or "").strip().lower()
    mtype = models.normalize_message_type(msg.get("type") or msg.get("kind"))
    summary_raw = str(msg.get("summary") or msg.get("text") or "").strip()
    summary_low = summary_raw.lower()

    mentions: set[str] = set()
    if msg.get("mentions") is not None:
        for x in (msg.get("mentions") or []):
            cleaned = str(x).strip().lstrip("@").lower()
            if cleaned:
                mentions.add(cleaned)
    else:
        for x in (msg.get("to") or []):
            cleaned = str(x).strip().lstrip("@").lower()
            if cleaned:
                mentions.add(cleaned)
        for inline in board_mod.extract_mentions(summary_raw):
            mentions.add(inline.lower())

    if sender_role == models.Role.COORDINATOR.value or sender == models.Role.COORDINATOR.value:
        if mtype == models.MessageType.ESCALATION.value or raw_kind == "escalation" or models.Role.PRIMARY.value in mentions:
            return "primary_wake"
        return None
    if sender_role == models.Role.PRIMARY.value or sender == models.Role.PRIMARY.value:
        if models.Role.COORDINATOR.value in mentions:
            return "coordinator_wake"
        return None
    if models.Role.COORDINATOR.value in mentions or raw_kind in _COORDINATOR_WAKE_RAW_KINDS or mtype in _COORDINATOR_WAKE_TYPES:
        return "coordinator_wake"
    if summary_low.startswith(("[done]", "[stall]")) or bool(_DONE_OR_STALL_RE.match(summary_raw)):
        return "coordinator_wake"
    if isinstance(board, dict) and board_mod.BoardService.message_matches_target(
        board_mod.BoardService.__new__(board_mod.BoardService),
        msg,
        target=models.Role.COORDINATOR.value,
        board=board,
        mentions_only=True,
    ):
        return "coordinator_wake"
    return None


def resolve_worker_targets(msg: dict[str, Any], board: dict[str, Any]) -> list[str]:
    """Resolve live Tier-2 Hermes worker member names addressed by `@peer`, `@#channel`, or `@all`."""
    if not isinstance(msg, dict) or isinstance(msg.get("control"), dict):
        return []
    sender_role = str(msg.get("senderRole") or "").strip().lower()
    if sender_role == models.Role.SUBAGENT.value or _parse_sender_tier(msg.get("senderTier")) == 3:
        return []

    sender_low = str(msg.get("sender") or "").strip().lower()
    members = board.get("members") if isinstance(board.get("members"), dict) else {}
    live_workers: list[tuple[str, dict[str, Any]]] = []
    for name, mem in members.items():
        if not isinstance(mem, dict):
            continue
        role = str(mem.get("role") or "").strip().lower()
        if role in (models.Role.PRIMARY.value, models.Role.COORDINATOR.value, models.Role.SUBAGENT.value):
            continue
        if name.lower() in (models.Role.PRIMARY.value, models.Role.COORDINATOR.value):
            continue
        if mem.get("killed") or str(mem.get("state") or "").lower() == models.MemberState.KILLED.value:
            continue
        if str(mem.get("runtime") or "hermes").lower() != "hermes":
            continue
        live_workers.append((name, mem))
    if not live_workers:
        return []

    raw_mentions = [str(x).strip().lstrip("@").lower() for x in (msg.get("mentions") or []) if str(x).strip()]
    if msg.get("mentions") is None:
        raw_mentions = [x.lower() for x in board_mod.extract_mentions(str(msg.get("summary") or msg.get("text") or ""))]
    has_all = "all" in raw_mentions
    chan_mentions = [models.normalize_channel_name(c) for c in (msg.get("channelMentions") or [])]
    channels_map = board.get("channels") if isinstance(board.get("channels"), dict) else {}
    active_chan_mentions = [
        ch for ch in chan_mentions
        if ch != models.DEFAULT_CHANNEL and not (isinstance(channels_map.get(ch), dict) and channels_map[ch].get("archived"))
    ]

    targets: list[str] = []
    seen_low: set[str] = set()

    def _add(wname: str) -> None:
        wlow = wname.lower()
        if wlow == sender_low or wlow in seen_low:
            return
        seen_low.add(wlow)
        targets.append(wname)

    # 1) Direct @mentions (and sharded prefixes) in explicit mention order first
    for m_tok in raw_mentions:
        if m_tok == "all":
            continue
        for wname, _mem in live_workers:
            wlow = wname.lower()
            if wlow == m_tok:
                _add(wname)
            elif "-" in wlow:
                prefix, suffix = wlow.rsplit("-", 1)
                if suffix.isdigit() and prefix == m_tok:
                    _add(wname)

    # 2) @all broadcasts to non-observer live workers
    if has_all:
        for wname, mem in live_workers:
            wrole = str(mem.get("role") or "").strip().lower()
            is_observer = wrole in _OBSERVER_ROLES or bool(_OBSERVER_NAME_RE.match(wname))
            if not is_observer:
                _add(wname)

    # 3) @#channel mentions in channel mention order
    if active_chan_mentions:
        for ch_target in active_chan_mentions:
            for wname, mem in live_workers:
                wrole = str(mem.get("role") or "").strip().lower()
                eff_chs = board_mod.effective_member_channels(wrole, mem.get("channels"), wname)
                if "*" in eff_chs or ch_target in eff_chs:
                    _add(wname)
    return targets


def format_wake_prompt(messages: list[dict[str, Any]], *, target_worker: str) -> str:
    """Format one or more board messages into a clean wakeup prompt for a Tier-2 worker."""
    if len(messages) == 1:
        m = messages[0]
        seq = m.get("seq")
        ch = board_mod.channel_display_name(m.get("channel"))
        mtype = m.get("type") or "post"
        sender = m.get("sender") or "peer"
        summary = str(m.get("summary") or "").strip()
        details = str(m.get("details") or "").strip()
        files = [str(f) for f in (m.get("files") or []) if str(f).strip()]
        lines = [
            f"[Board @mention wakeup #{seq} in #{ch} ({mtype}) from @{sender} to @{target_worker}]",
            f"Summary: {summary}",
        ]
        if details:
            lines.append(f"Details:\n{details}")
        if files:
            lines.append("Files: " + ", ".join(files))
        lines.append("Act on this message in your workspace and post your update back to the Swarm Board.")
        return "\n".join(lines)

    lines = [f"[Batched Board @mention wakeup ({len(messages)} messages) for @{target_worker}]"]
    for m in messages:
        seq = m.get("seq")
        ch = board_mod.channel_display_name(m.get("channel"))
        mtype = m.get("type") or "post"
        sender = m.get("sender") or "peer"
        summary = str(m.get("summary") or "").strip()
        details = str(m.get("details") or "").strip()
        lines.append(f"- #{seq} in #{ch} ({mtype}) from @{sender}: {summary}")
        if details:
            lines.append(f"  Details: {details[:400]}")
    lines.append("Process these messages in order and post your response on the Swarm Board.")
    return "\n".join(lines)


class MentionRouter:
    """Transactional SQLite-outbox router with per-worker serialized dispatch and zero 500ms disk polling."""

    def __init__(
        self,
        board_service: board_mod.BoardService,
        *,
        is_worker_busy: Callable[[str, str], bool] | None = None,
        wake_worker: Callable[[str, str, str], Awaitable[bool]] | None = None,
        emit_event: Callable[[str, str, dict[str, Any]], None] | None = None,
        poll_interval: float = 0.5,
        debounce_seconds: float = 0.05,
    ) -> None:
        _ = poll_interval
        self._board = board_service
        self._is_worker_busy = is_worker_busy
        self._wake_worker = wake_worker
        self._emit_event = emit_event
        self._debounce_seconds = max(0.0, float(debounce_seconds))

        self._state_lock = threading.Lock()
        self._pending_swarms_lock = threading.Lock()
        self._swarms_with_pending: set[str] = set()
        self._dispatched: OrderedDict[tuple[str, int, str], float] = OrderedDict()
        self._worker_locks: dict[tuple[int, str, str], asyncio.Lock] = {}
        self._debounce_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._debounce_buffers: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._watcher_task: asyncio.Task[None] | None = None
        self._watcher_stop: asyncio.Event | None = None

    def _get_worker_lock(self, swarm_id: str, worker_name: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        key = (id(loop), swarm_id, worker_name.strip().lower())
        with self._state_lock:
            lock = self._worker_locks.get(key)
            if lock is None:
                if len(self._worker_locks) > 512:
                    self._worker_locks.clear()
                lock = asyncio.Lock()
                self._worker_locks[key] = lock
            return lock

    def set_callbacks(
        self,
        *,
        is_worker_busy: Callable[[str, str], bool] | None = None,
        wake_worker: Callable[[str, str, str], Awaitable[bool]] | None = None,
        emit_event: Callable[[str, str, dict[str, Any]], None] | None = None,
    ) -> None:
        if is_worker_busy is not None:
            self._is_worker_busy = is_worker_busy
        if wake_worker is not None:
            self._wake_worker = wake_worker
        if emit_event is not None:
            self._emit_event = emit_event

    def _mark_dispatched(self, swarm_id: str, seq: int, target_low: str) -> None:
        key = (swarm_id, int(seq), target_low)
        with self._state_lock:
            self._dispatched[key] = time.monotonic()
            self._dispatched.move_to_end(key)
            while len(self._dispatched) > _MAX_DEDUPE_ENTRIES:
                self._dispatched.popitem(last=False)

    def _is_dispatched(self, swarm_id: str, seq: int, target_low: str) -> bool:
        with self._state_lock:
            return (swarm_id, int(seq), target_low) in self._dispatched

    def _claim_dispatched(self, swarm_id: str, seq: int, target_low: str) -> bool:
        """Atomically check-and-mark `(swarm_id, seq, target_low)` under `_state_lock` (prevents duplicate SSE wakes)."""
        key = (swarm_id, int(seq), target_low)
        with self._state_lock:
            if key in self._dispatched:
                return False
            self._dispatched[key] = time.monotonic()
            self._dispatched.move_to_end(key)
            while len(self._dispatched) > _MAX_DEDUPE_ENTRIES:
                self._dispatched.popitem(last=False)
            return True

    def _emit_wake_if_needed(self, swarm_id: str, msg: dict[str, Any]) -> str | None:
        wake_kind = classify_wake_event(msg)
        if not wake_kind and (msg.get("mentions") or msg.get("channelMentions")):
            wake_kind = classify_wake_event(msg, self._board.read_board(swarm_id))
        if not wake_kind or self._emit_event is None:
            return wake_kind
        # Never emit wakes for closed/archived swarms or killed coordinator/primary!
        _, lifecycle, _ = self._board.db.get_swarm_revision(swarm_id)
        if lifecycle != "active":
            return None
        target_role = models.Role.COORDINATOR.value if wake_kind == "coordinator_wake" else models.Role.PRIMARY.value
        if self._board.db.is_member_killed(swarm_id, target_role):
            return None
        seq = int(msg.get("seq") or 0)
        if self._claim_dispatched(swarm_id, seq, f"__sse:{wake_kind}"):
            self._emit_event(swarm_id, wake_kind, {"swarmId": swarm_id, "seq": seq, "message": msg})
        return wake_kind

    async def process_message(
        self,
        swarm_id: str,
        msg: dict[str, Any],
        *,
        board: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Route a newly posted message using transactional SQLite deliveries (no lock swap, no drop)."""
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        if not isinstance(msg, dict):
            return {"wakeEvent": None, "woken": [], "queued": []}

        wake_event = await asyncio.to_thread(self._emit_wake_if_needed, sid, msg)
        cur_board = board if isinstance(board, dict) else await asyncio.to_thread(self._board.read_board, sid)
        if str(cur_board.get("lifecycle") or "active") != "active":
            return {"wakeEvent": None, "woken": [], "queued": []}

        targets = resolve_worker_targets(msg, cur_board)
        if not targets:
            return {"wakeEvent": wake_event, "woken": [], "queued": []}

        seq = int(msg.get("seq") or 0)
        woken: list[str] = []
        queued: list[str] = []

        for target in targets:
            if await asyncio.to_thread(self._board.db.is_member_killed, sid, target):
                continue
            # Ensure a pending delivery row exists in SQLite even if process_message was called directly in tests
            if seq > 0:
                await asyncio.to_thread(
                    self._board.enqueue_pending_mention,
                    target,
                    {
                        "seq": seq,
                        "sender": msg.get("sender"),
                        "channel": msg.get("channel"),
                        "type": msg.get("type"),
                        "summary": msg.get("summary"),
                        "details": msg.get("details"),
                        "files": list(msg.get("files") or []),
                        "createdAt": msg.get("createdAt"),
                    },
                    swarm_id=sid,
                )
            if self._is_worker_busy and self._is_worker_busy(sid, target):
                with self._pending_swarms_lock:
                    self._swarms_with_pending.add(sid)
                queued.append(target)
                continue

            if self._debounce_seconds > 0:
                self._schedule_debounced_flush(sid, target)
                woken.append(target)
            else:
                ok = await self.flush_pending_for_worker(sid, target)
                if ok:
                    woken.append(target)

        return {"wakeEvent": wake_event, "woken": woken, "queued": queued}

    def _enqueue_batch_on_failure(self, swarm_id: str, target: str, batch: list[dict[str, Any]]) -> None:
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        for m in batch:
            try:
                self._board.enqueue_pending_mention(
                    target,
                    {
                        "seq": int(m.get("seq") or 0),
                        "sender": m.get("sender"),
                        "channel": m.get("channel"),
                        "type": m.get("type"),
                        "summary": m.get("summary"),
                        "details": m.get("details"),
                        "files": list(m.get("files") or []),
                        "createdAt": m.get("createdAt"),
                    },
                    swarm_id=sid,
                )
            except Exception:
                pass
        if batch:
            with self._pending_swarms_lock:
                self._swarms_with_pending.add(sid)

    def _schedule_debounced_flush(self, swarm_id: str, target: str) -> None:
        """Schedule coalesced DB-delivery flush; cancelling this timer loses ZERO rows because rows stay in SQLite."""
        key = (swarm_id, target.lower())
        prev = self._debounce_tasks.get(key)
        if prev and not prev.done():
            prev.cancel()

        async def _fire() -> None:
            try:
                await asyncio.sleep(self._debounce_seconds)
                await self.flush_pending_for_worker(swarm_id, target)
            except asyncio.CancelledError:
                return
            except Exception:
                return
            finally:
                if self._debounce_tasks.get(key) is asyncio.current_task():
                    self._debounce_tasks.pop(key, None)

        self._debounce_tasks[key] = asyncio.create_task(_fire())

    async def flush_pending_for_worker(self, swarm_id: str, worker_name: str) -> bool:
        """Atomically lease pending SQLite deliveries -> wake worker -> ack on success or release lease on failure."""
        if self._wake_worker is None:
            return False
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        wname = str(worker_name or "").strip().lstrip("@")
        if not wname:
            return False

        async with self._get_worker_lock(sid, wname):
            if self._is_worker_busy and self._is_worker_busy(sid, wname):
                with self._pending_swarms_lock:
                    self._swarms_with_pending.add(sid)
                return False

            claimed = await asyncio.to_thread(
                self._board.db.claim_deliveries,
                sid,
                wname,
                lease_owner=f"router:{wname}",
                lease_seconds=60.0,
                limit=100,
                ack=False,
            )
            if claimed["reason"] in ("killed", "swarm_closed"):
                return False
            deliveries = claimed.get("deliveries") or []
            if not deliveries:
                return False

            delivery_ids = [int(d["deliveryId"]) for d in deliveries]
            mem = await asyncio.to_thread(self._board.db.get_member, sid, wname)
            last_read = int((mem or {}).get("lastReadSeq") or 0)

            unread_msgs: list[dict[str, Any]] = []
            already_read_ids: list[int] = []
            to_dispatch_ids: list[int] = []
            for d in deliveries:
                d_id = int(d["deliveryId"])
                ev_seq = int(d.get("eventSeq") or 0)
                if ev_seq > 0 and last_read >= ev_seq:
                    already_read_ids.append(d_id)
                    continue
                payload = dict(d.get("payload") or {})
                payload.setdefault("seq", ev_seq)
                unread_msgs.append(payload)
                to_dispatch_ids.append(d_id)

            if already_read_ids:
                await asyncio.to_thread(self._board.db.ack_deliveries, sid, wname, already_read_ids)
            if not unread_msgs:
                return False

            unread_msgs.sort(key=lambda m: int(m.get("seq") or 0))
            prompt = format_wake_prompt(unread_msgs, target_worker=wname)
            seqs = [int(m.get("seq") or 0) for m in unread_msgs if int(m.get("seq") or 0) > 0]
            try:
                ok = await self._wake_worker(sid, wname, prompt)
            except asyncio.CancelledError:
                await asyncio.to_thread(self._board.db.release_delivery_leases, sid, wname, to_dispatch_ids)
                raise
            except Exception as exc:
                await asyncio.to_thread(self._board.db.release_delivery_leases, sid, wname, to_dispatch_ids)
                await asyncio.to_thread(
                    store.append_swarm_log,
                    sid,
                    "wakeup",
                    {"event": "wake_dispatch_error", "target": wname, "seqs": seqs, "error": str(exc)},
                    state_dir=self._board.state_dir,
                )
                return False

            if ok:
                await asyncio.to_thread(self._board.db.ack_deliveries, sid, wname, to_dispatch_ids)
                for s in seqs:
                    self._mark_dispatched(sid, s, wname.lower())
                if seqs:
                    # Mark delivered seqs read and advance last_read_seq to max(seqs) to prevent duplicate re-wakes.
                    await asyncio.to_thread(
                        self._board.db.mark_messages_read,
                        sid,
                        wname,
                        selected_seqs=set(seqs),
                        advance_contiguous=False,
                        min_last_read_seq=max(seqs),
                    )
                await asyncio.to_thread(
                    store.append_swarm_log,
                    sid,
                    "wakeup",
                    {"event": "wake_dispatch_ok", "target": wname, "seqs": seqs},
                    state_dir=self._board.state_dir,
                )
                return True

            await asyncio.to_thread(self._board.db.release_delivery_leases, sid, wname, to_dispatch_ids)
            await asyncio.to_thread(
                store.append_swarm_log,
                sid,
                "wakeup",
                {"event": "wake_dispatch_failed", "target": wname, "seqs": seqs},
                state_dir=self._board.state_dir,
            )
            return False

    async def _dispatch_worker_wake(
        self,
        swarm_id: str,
        worker_name: str,
        batch: list[dict[str, Any]],
    ) -> bool:
        """Ensure `batch` entries are durably queued in SQLite deliveries and dispatch via serialized flush."""
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        if batch:
            await asyncio.to_thread(self._enqueue_batch_on_failure, sid, worker_name, list(batch))
        return await self.flush_pending_for_worker(sid, worker_name)

    async def poll_disk_once(self, swarm_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """Flush unclaimed SQLite outbox deliveries for idle non-killed workers & emit coordinator/primary wakes off-loop."""
        results: list[dict[str, Any]] = []
        target_sids = {store.sanitize_swarm_id(s) for s in (swarm_ids or []) if store.sanitize_swarm_id(s)}
        pairs = await asyncio.to_thread(self._board.db.list_swarms_with_pending_deliveries)
        for sid, recip in pairs:
            if target_sids and sid not in target_sids:
                continue
            rlow = recip.strip().lower()
            if rlow in (models.Role.COORDINATOR.value, models.Role.PRIMARY.value):
                if self._emit_event is not None:
                    pend = await asyncio.to_thread(self._board.db.list_pending_deliveries, sid, recip, limit=50)
                    for d in pend:
                        payload = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                        wake_kind = str(d.get("kind") or "")
                        if wake_kind not in ("coordinator_wake", "primary_wake"):
                            wake_kind = "coordinator_wake" if rlow == models.Role.COORDINATOR.value else "primary_wake"
                        ev_seq = int(d.get("eventSeq") or payload.get("seq") or 0)
                        if not await asyncio.to_thread(self._board.db.is_member_killed, sid, rlow):
                            if self._claim_dispatched(sid, ev_seq, f"__sse:{wake_kind}"):
                                self._emit_event(sid, wake_kind, {"swarmId": sid, "seq": ev_seq, "message": payload})
                                results.append({"swarmId": sid, "wakeEvent": wake_kind, "woken": [], "queued": []})
                continue
            mem = await asyncio.to_thread(self._board.db.get_member, sid, recip)
            if not mem or str(mem.get("runtime") or "hermes").lower() != "hermes":
                continue
            if mem.get("killed") or str(mem.get("role") or "").lower() in (models.Role.COORDINATOR.value, models.Role.PRIMARY.value):
                continue
            ok = await self.flush_pending_for_worker(sid, recip)
            if ok:
                results.append({"swarmId": sid, "woken": [recip], "queued": []})
        return results

    def seed_existing(self, swarm_ids: list[str] | None = None) -> None:
        """Populate `_swarms_with_pending` directly from durable SQLite deliveries (zero disk stat scan)."""
        target_sids = {store.sanitize_swarm_id(s) for s in (swarm_ids or []) if store.sanitize_swarm_id(s)}
        pairs = self._board.db.list_swarms_with_pending_deliveries()
        with self._pending_swarms_lock:
            for sid, _recip in pairs:
                if not target_sids or sid in target_sids:
                    self._swarms_with_pending.add(sid)

    def start_watcher(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Start a zero-polling reactive listener on `SwarmDB.notifier` to flush out-of-band SQLite deliveries."""
        try:
            target_loop = loop or asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._watcher_task is not None and not self._watcher_task.done():
            return

        async def _reactive_loop() -> None:
            stop_ev = asyncio.Event()
            self._watcher_stop = stop_ev
            ev, _reasons, reg_tok = self._board.db.notifier.register("*")
            try:
                # Drain any already-pending deliveries once at startup
                try:
                    await self.poll_disk_once()
                except Exception:
                    pass
                while not stop_ev.is_set():
                    ev.clear()
                    wait_notify = asyncio.create_task(ev.wait())
                    wait_stop = asyncio.create_task(stop_ev.wait())
                    try:
                        done, pending = await asyncio.wait(
                            (wait_notify, wait_stop),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if stop_ev.is_set():
                            break
                        if wait_notify in done:
                            try:
                                await self.poll_disk_once()
                            except Exception:
                                pass
                    except asyncio.CancelledError:
                        wait_notify.cancel()
                        wait_stop.cancel()
                        raise
            finally:
                self._board.db.notifier.unregister(reg_tok)
                if self._watcher_stop is stop_ev:
                    self._watcher_stop = None

        self._watcher_task = target_loop.create_task(_reactive_loop())

    async def stop_watcher(self) -> None:
        """Stop the reactive outbox listener and cancel debounce timers (deliveries remain durable in SQLite)."""
        if self._watcher_stop is not None:
            self._watcher_stop.set()
        if self._watcher_task is not None and not self._watcher_task.done():
            self._watcher_task.cancel()
            try:
                await self._watcher_task
            except (asyncio.CancelledError, Exception):
                pass
        self._watcher_task = None
        for task in list(self._debounce_tasks.values()):
            if not task.done():
                task.cancel()
        self._debounce_tasks.clear()
        self._debounce_buffers.clear()
