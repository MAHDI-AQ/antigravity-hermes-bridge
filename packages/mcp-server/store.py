"""Unified SQLite-backed Swarm v2 store facade, pre-resolve path safety, and server PID registry."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import sys
import threading
import time
from typing import Any, Iterator
import uuid

import db as db_mod
import models

_BASE_DIR = Path(__file__).resolve().parent
_DRIVE_PATH_RE = re.compile(r"^([A-Za-z]):[\\/]?(.*)$")
_LOG_STREAM_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_MAX_SWARM_LOG_BYTES = 5 * 1024 * 1024

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}
_SWARM_RLOCKS: dict[str, threading.RLock] = {}
_SWARM_LOG_LOCKS: dict[str, threading.RLock] = {}
_REGISTRY_LOCK = threading.RLock()

# Re-export canonical pre-resolve hardened path & ID helpers from db.py
sanitize_swarm_id = db_mod.sanitize_swarm_id
assert_safe_local_path = db_mod.assert_safe_local_path
is_safe_local_path = db_mod.is_safe_local_path
normalize_local_path = db_mod.safe_normalize_local_path
paths_equal = db_mod.paths_equal
is_path_within = db_mod.is_path_within
write_secret_file_atomic = db_mod.write_secret_file_atomic
get_db = db_mod.get_db
SwarmDB = db_mod.SwarmDB


def to_wsl_path(raw: str | None) -> str:
    """Convert a safe Windows local path (or local file:// URI) to a WSL `/mnt/<drive>/...` path."""
    if not raw:
        return ""
    norm = normalize_local_path(raw)
    if not norm:
        return ""
    m = _DRIVE_PATH_RE.match(norm)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return norm.replace("\\", "/")


def _get_bounded_lock(bucket: dict[str, threading.RLock], key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = bucket.get(key)
        if lock is None:
            if len(bucket) > 256:
                bucket.clear()
            lock = threading.RLock()
            bucket[key] = lock
        return lock


def get_swarm_thread_lock(swarm_id: str) -> threading.RLock:
    """Return a strong-referenced per-swarm RLock."""
    sid = sanitize_swarm_id(swarm_id) or "default"
    return _get_bounded_lock(_SWARM_RLOCKS, sid)


def get_swarm_log_lock(swarm_id: str) -> threading.RLock:
    """Return a strong-referenced per-swarm RLock dedicated to JSONL log appends."""
    sid = sanitize_swarm_id(swarm_id) or "default"
    return _get_bounded_lock(_SWARM_LOG_LOCKS, sid)


def get_state_dir() -> Path:
    """Resolve the dynamic root state directory (honors `HERMES_A2A_STATE_DIR` at call time)."""
    raw = os.environ.get("HERMES_A2A_STATE_DIR", "").strip()
    if raw:
        norm = normalize_local_path(raw)
        if norm:
            return Path(norm)
    return _BASE_DIR / "state"


def get_swarms_dir() -> Path:
    return get_state_dir() / "swarms"


def get_registry_file() -> Path:
    return get_state_dir() / "registry.json"


def default_hermes_home() -> Path:
    """Resolve the active Hermes home directory dynamically from env/platform conventions."""
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        norm = normalize_local_path(env_home)
        if norm:
            return Path(norm)
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        local_base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        win_candidate = local_base / "hermes"
        home_candidate = Path.home() / ".hermes"
        if win_candidate.exists():
            return win_candidate
        if home_candidate.exists():
            return home_candidate
        return win_candidate
    return Path.home() / ".hermes"


def default_hermes_exe() -> Path:
    """Resolve the Hermes CLI executable dynamically without hardcoded user paths."""
    env_exe = os.environ.get("HERMES_EXE", "").strip()
    if env_exe:
        norm = normalize_local_path(env_exe)
        if norm:
            return Path(norm)
    bin_name = "hermes.exe" if sys.platform == "win32" else "hermes"
    home_bin = default_hermes_home() / "bin" / bin_name
    if home_bin.is_file():
        return home_bin
    which_exe = shutil.which("hermes")
    if which_exe:
        return Path(which_exe)
    return home_bin


if sys.platform == "win32":
    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _K32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _K32.OpenProcess.restype = wintypes.HANDLE
    _K32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _K32.GetExitCodeProcess.restype = wintypes.BOOL
    _K32.CloseHandle.argtypes = [wintypes.HANDLE]
    _K32.CloseHandle.restype = wintypes.BOOL
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
else:
    _K32 = None
    _INVALID_HANDLE_VALUE = -1


def pid_alive(pid: int) -> bool:
    """Return True if a process with `pid` is currently running."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32" and _K32 is not None:
        process_query_limited_info = 0x1000
        still_active = 259
        error_access_denied = 5
        handle = _K32.OpenProcess(process_query_limited_info, False, int(pid))
        if not handle or handle == _INVALID_HANDLE_VALUE:
            return ctypes.get_last_error() == error_access_denied
        try:
            code = wintypes.DWORD()
            if not _K32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == still_active
        finally:
            _K32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@contextmanager
def atomic_file_lock(
    lock_path: Path | str,
    timeout: float = 5.0,
    stale_seconds: float = 30.0,
) -> Iterator[None]:
    """Transitional in-process thread lock for legacy JSON files (`tasks.json` until Wave 3; zero `.lock` files)."""
    _ = stale_seconds
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    lock = _get_bounded_lock(_PATH_LOCKS, key)
    if not lock.acquire(timeout=max(0.05, float(timeout))):
        raise TimeoutError(f"Timed out after {timeout:.2f}s acquiring lock {lock_path}")
    try:
        yield
    finally:
        lock.release()


def atomic_write_json(path: Path | str, data: Any) -> None:
    """Atomically write JSON with `fsync()` before `os.replace`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    encoded = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
    last_exc: Exception | None = None
    try:
        with tmp.open("wb") as fh:
            fh.write(encoded)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        for attempt in range(16):
            try:
                os.replace(str(tmp), str(target))
                return
            except (PermissionError, OSError) as exc:
                last_exc = exc
                time.sleep(min(0.15, 0.006 * (1.35 ** attempt)) * random.uniform(0.7, 1.3))
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def read_json_safe(
    path: Path | str,
    default: Any = None,
    *,
    raise_on_error: bool = False,
) -> Any:
    """Read JSON from disk with brief retry across concurrent replace."""
    target = Path(path)
    if not target.is_file():
        return default
    last_exc: Exception | None = None
    for attempt in range(6):
        try:
            raw = target.read_text(encoding="utf-8", errors="replace")
            return json.loads(raw)
        except FileNotFoundError:
            return default
        except (OSError, ValueError) as exc:
            last_exc = exc
            if attempt < 5:
                time.sleep(min(0.04, 0.006 * (attempt + 1)))
    if raise_on_error and last_exc is not None:
        raise last_exc
    return default


def derive_swarm_id(
    swarm_id: str | None = None,
    conversation_id: str | None = None,
    workspace: str | None = None,
    workspace_path: str | None = None,
) -> str:
    """Derive canonical 1:1 swarm_id: conversation_id > explicit swarm_id > ws-<slug>-<sha1[:8]> > 'default'."""
    conv_slug = sanitize_swarm_id(conversation_id)
    if conv_slug:
        return conv_slug
    explicit = sanitize_swarm_id(swarm_id)
    if explicit:
        return explicit
    raw_ws = workspace if workspace is not None else workspace_path
    if raw_ws and str(raw_ws).strip():
        norm = normalize_local_path(raw_ws)
        if norm:
            hkey = db_mod._norm_compare_key(norm)
            leaf = sanitize_swarm_id(Path(norm).name)[:24] or "workspace"
            digest = hashlib.sha1(hkey.encode("utf-8")).hexdigest()[:8]
            return f"ws-{leaf}-{digest}"
    return "default"


@dataclass(frozen=True)
class SwarmPaths:
    """Scoped filesystem paths for a single swarm under `<state_dir>/swarms/<swarm_id>/`."""

    swarm_id: str
    swarm_dir: Path
    meta_file: Path
    tasks_file: Path
    tasks_lock: Path
    board_file: Path
    frames_dir: Path
    logs_dir: Path


def resolve_swarm_paths(
    swarm_id: str = "default",
    *,
    state_dir: Path | None = None,
    create: bool = False,
) -> SwarmPaths:
    """Return scoped filesystem paths for `swarm_id` (never creates directories when `create=False`)."""
    sid = sanitize_swarm_id(swarm_id) or "default"
    base = (state_dir / "swarms") if state_dir is not None else get_swarms_dir()
    sdir = base / sid
    if create:
        sdir.mkdir(parents=True, exist_ok=True)
    return SwarmPaths(
        swarm_id=sid,
        swarm_dir=sdir,
        meta_file=sdir / "meta.json",
        tasks_file=sdir / "tasks.json",
        tasks_lock=sdir / "tasks.lock",
        board_file=sdir / "board.json",
        frames_dir=sdir / "frames",
        logs_dir=sdir / "logs",
    )


def append_swarm_log(
    swarm_id: str,
    stream: str,
    event: Any,
    *,
    state_dir: Path | None = None,
    max_bytes: int = _MAX_SWARM_LOG_BYTES,
) -> Path | None:
    """Append a structured JSONL event to `<swarm_dir>/logs/<stream>.jsonl` with ~5 MiB rotation."""
    paths = resolve_swarm_paths(swarm_id, state_dir=state_dir, create=False)
    safe_stream = _LOG_STREAM_CLEAN_RE.sub("_", str(stream or "events").strip()).strip("._-") or "events"
    log_file = paths.logs_dir / f"{safe_stream}.jsonl"
    if isinstance(event, dict):
        record = dict(event)
        record.setdefault("ts", models.now_iso())
        record.setdefault("swarmId", paths.swarm_id)
    else:
        record = {"ts": models.now_iso(), "swarmId": paths.swarm_id, "event": event}
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    limit = max(1024, int(max_bytes))
    try:
        with get_swarm_log_lock(paths.swarm_id):
            paths.logs_dir.mkdir(parents=True, exist_ok=True)
            try:
                if log_file.is_file() and log_file.stat().st_size >= limit:
                    os.replace(log_file, log_file.with_name(f"{safe_stream}.jsonl.1"))
            except OSError:
                pass
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return log_file
    except OSError:
        return None


def migrate_meta_v1_to_v2(raw: dict[str, Any] | None, swarm_id: str) -> dict[str, Any]:
    """Normalize a v1 or partial meta record into the canonical v2 schema in memory."""
    base = models.default_swarm_meta(swarm_id)
    if not isinstance(raw, dict):
        return base
    ws_raw = raw.get("workspace") or raw.get("workspacePath")
    norm_ws = normalize_local_path(str(ws_raw)) if ws_raw else None
    primary_cid = raw.get("primaryConversationId") or raw.get("conversationId")
    coord_cid = raw.get("coordinatorConversationId")
    conv_ids: list[str] = []
    for item in [*(raw.get("conversationIds") or []), primary_cid, coord_cid]:
        clean = str(item or "").strip()
        if clean and clean not in conv_ids:
            conv_ids.append(clean)
    title = str(raw.get("title") or "").strip()
    if not title:
        title = Path(norm_ws).name if norm_ws else ("Default Swarm" if swarm_id == "default" else swarm_id)
    return {
        "schemaVersion": models.SCHEMA_VERSION,
        "swarmId": swarm_id,
        "title": title,
        "goal": str(raw.get("goal") or ""),
        "mission": str(raw.get("mission") or ""),
        "workspace": norm_ws,
        "primaryConversationId": str(primary_cid).strip() if primary_cid else None,
        "coordinatorConversationId": str(coord_cid).strip() if coord_cid else None,
        "conversationIds": conv_ids,
        "projectId": str(raw.get("projectId")).strip() if raw.get("projectId") else None,
        "createdAt": str(raw.get("createdAt") or base["createdAt"]),
        "updatedAt": str(raw.get("updatedAt") or base["updatedAt"]),
        "archived": bool(raw.get("archived", False)),
        "wakeSeq": max(0, int(raw.get("wakeSeq") or 0)),
    }


def migrate_board_v1_to_v2(raw: dict[str, Any] | None, swarm_id: str) -> dict[str, Any]:
    """Normalize a v1 or partial board payload into the canonical v2 schema in memory (preserving IDE roles)."""
    base = models.default_board_state(swarm_id)
    if not isinstance(raw, dict):
        return base
    base["title"] = str(raw.get("title") or base["title"])
    base["goal"] = str(raw.get("goal") or "")
    base["mission"] = str(raw.get("mission") or "")
    if isinstance(raw.get("channels"), dict):
        for ch_key, ch_val in raw["channels"].items():
            norm_ch = models.normalize_channel_name(str(ch_key))
            if isinstance(ch_val, dict):
                rec = models.new_channel_record(
                    norm_ch,
                    description=str(ch_val.get("description") or ""),
                    topic=str(ch_val.get("topic") or ch_val.get("description") or ""),
                    subscribers=[str(s) for s in (ch_val.get("subscribers") or []) if str(s).strip()],
                    archived=bool(ch_val.get("archived", False)),
                )
                if ch_val.get("createdAt"):
                    rec["createdAt"] = str(ch_val["createdAt"])
                if ch_val.get("updatedAt"):
                    rec["updatedAt"] = str(ch_val["updatedAt"])
                base["channels"][norm_ch] = rec
    if isinstance(raw.get("members"), dict):
        for mname, mval in raw["members"].items():
            if not isinstance(mval, dict):
                continue
            name = str(mval.get("name") or mname).strip()
            if not name:
                continue
            raw_role = str(mval.get("role") or (models.Role.COORDINATOR.value if name == "coordinator" else models.Role.WORKER.value))
            eff_runtime = str(mval.get("runtime") or ("antigravity" if raw_role.strip().lower() == models.Role.COORDINATOR.value else "hermes"))
            role = models.normalize_member_role(raw_role, runtime=eff_runtime, default=models.Role.WORKER.value)
            raw_chs = mval.get("channels")
            ch_list = None if raw_chs is None else ["*" if str(c).strip() == "*" else models.normalize_channel_name(str(c)) for c in raw_chs]
            member = models.new_board_member(
                name,
                role=role,
                tier=int(mval.get("tier") or (3 if role == models.Role.SUBAGENT.value else 2)),
                runtime=eff_runtime,
                state=str(mval.get("state") or models.MemberState.WAITING.value),
                assignment=str(mval.get("assignment") or ""),
                channels=ch_list,
                parent=mval.get("parent"),
                parent_task_id=mval.get("parentTaskId"),
                task_id=mval.get("taskId"),
                context_id=mval.get("contextId"),
                session_id=mval.get("sessionId"),
                conversation_id=mval.get("conversationId"),
                model=mval.get("model"),
                provider=mval.get("provider"),
                workdir=mval.get("workdir"),
                worktree_path=mval.get("worktreePath"),
                worktree_branch=mval.get("worktreeBranch"),
                wait_since=mval.get("waitSince"),
                last_read_seq=int(mval.get("lastReadSeq") or 0),
                last_post_seq=int(mval.get("lastPostSeq") or 0),
                killed=bool(mval.get("killed", False)),
                subagents=list(mval.get("subagents") or []) if isinstance(mval.get("subagents"), list) else [],
            )
            if mval.get("waiterId"):
                member["waiterId"] = str(mval["waiterId"])
            if mval.get("lastHeartbeatAt"):
                member["lastHeartbeatAt"] = str(mval["lastHeartbeatAt"])
            if mval.get("updatedAt"):
                member["updatedAt"] = str(mval["updatedAt"])
            base["members"][name] = member
    if isinstance(raw.get("subagents"), dict):
        base["subagents"] = dict(raw["subagents"])
    if isinstance(raw.get("claims"), dict):
        clean_claims: dict[str, Any] = {}
        for scope_key, cval in raw["claims"].items():
            if not isinstance(cval, dict):
                continue
            holder = str(cval.get("holder") or cval.get("member") or cval.get("taskId") or "unknown")
            rec = models.new_scope_claim(
                str(cval.get("scope") or scope_key),
                holder=holder,
                task_id=cval.get("taskId"),
                worktree_path=cval.get("worktreePath"),
                notes=str(cval.get("notes") or ""),
                ttl_seconds=cval.get("ttlSeconds") if "ttlSeconds" in cval else 3600.0,
                expires_at=cval.get("expiresAt"),
            )
            if cval.get("claimedAt"):
                rec["claimedAt"] = str(cval["claimedAt"])
            clean_claims[str(scope_key)] = rec
        base["claims"] = clean_claims
    if isinstance(raw.get("plan"), dict):
        base["plan"] = dict(raw["plan"])
    if isinstance(raw.get("pendingMentions"), dict):
        base["pendingMentions"] = {
            str(k): [dict(item) for item in v if isinstance(item, dict)]
            for k, v in raw["pendingMentions"].items()
            if isinstance(v, list)
        }
    if isinstance(raw.get("frames"), list):
        base["frames"] = [dict(f) for f in raw["frames"] if isinstance(f, dict)]
    raw_msgs = raw.get("messages")
    messages_out: list[dict[str, Any]] = []
    max_seq = 0
    if isinstance(raw_msgs, list):
        for idx, item in enumerate(raw_msgs, start=1):
            if not isinstance(item, dict):
                continue
            seq_val = int(item.get("seq") or idx)
            if seq_val > max_seq:
                max_seq = seq_val
            ch = models.normalize_channel_name(item.get("channel"))
            raw_kind = item.get("kind")
            msg = models.new_board_message(
                seq=seq_val,
                sender=str(item.get("sender") or item.get("agent") or "worker"),
                summary=str(item.get("summary") or item.get("text") or ""),
                channel=ch,
                channels=item.get("channels") if isinstance(item.get("channels"), list) else [ch],
                msg_type=models.normalize_message_type(item.get("type") or raw_kind),
                kind=str(raw_kind).strip().lower() if raw_kind is not None and str(raw_kind).strip() else None,
                control=dict(item["control"]) if isinstance(item.get("control"), dict) else None,
                sender_role=models.normalize_member_role(item.get("senderRole"), runtime=None, default=models.Role.WORKER.value),
                sender_tier=int(item.get("senderTier") or 2),
                mentions=[str(m) for m in (item.get("mentions") or []) if str(m).strip()],
                channel_mentions=[str(c) for c in (item.get("channelMentions") or []) if str(c).strip()],
                reply_to=item.get("replyTo"),
                thread_id=item.get("threadId"),
                task_id=item.get("taskId"),
                context_id=item.get("contextId"),
                details=str(item.get("details") or ""),
                files=[str(f) for f in (item.get("files") or []) if str(f).strip()],
                refs=[dict(r) for r in (item.get("refs") or []) if isinstance(r, dict)],
                status=str(item.get("status") or "open"),
                msg_id=str(item.get("id") or models.new_id("bmsg-")),
            )
            if isinstance(item.get("readBy"), list):
                msg["readBy"] = [str(r) for r in item["readBy"] if str(r).strip()]
            if item.get("createdAt"):
                msg["createdAt"] = str(item["createdAt"])
            if item.get("updatedAt"):
                msg["updatedAt"] = str(item["updatedAt"])
            messages_out.append(msg)
    base["messages"] = messages_out
    base["nextSeq"] = max(int(raw.get("nextSeq") or (max_seq + 1)), max_seq + 1)
    base["updatedAt"] = str(raw.get("updatedAt") or base["updatedAt"])
    return base


# ---------------------------------------------------------------------------
# SQLite-Backed Swarm Store Operations
# ---------------------------------------------------------------------------


def _db_for(state_dir: Path | str | None = None) -> SwarmDB:
    base = Path(normalize_local_path(str(state_dir))) if state_dir is not None else get_state_dir()
    return get_db(base)


def read_swarm_meta(swarm_id: str, *, state_dir: Path | None = None) -> dict[str, Any] | None:
    return _db_for(state_dir).read_meta(swarm_id)


def upsert_swarm_meta(
    swarm_id: str,
    *,
    title: str | None = None,
    goal: str | None = None,
    mission: str | None = None,
    workspace: str | None = None,
    workspace_path: str | None = None,
    primary_conversation_id: str | None = None,
    coordinator_conversation_id: str | None = None,
    conversation_id: str | None = None,
    extra_conversation_ids: list[str] | None = None,
    project_id: str | None = None,
    archived: bool | None = None,
    lifecycle: str | None = None,
    wake_seq: int | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    return _db_for(state_dir).upsert_meta(
        swarm_id,
        title=title,
        goal=goal,
        mission=mission,
        workspace=workspace,
        workspace_path=workspace_path,
        primary_conversation_id=primary_conversation_id,
        coordinator_conversation_id=coordinator_conversation_id,
        conversation_id=conversation_id,
        extra_conversation_ids=extra_conversation_ids,
        project_id=project_id,
        archived=archived,
        lifecycle=lifecycle,
        wake_seq=wake_seq,
    )


def read_board_raw(swarm_id: str, *, state_dir: Path | None = None) -> dict[str, Any]:
    return _db_for(state_dir).read_board_dict(swarm_id)


def write_board_raw(swarm_id: str, board: dict[str, Any], *, state_dir: Path | None = None) -> None:
    _db_for(state_dir).write_board_dict(swarm_id, board)


def archive_swarm(swarm_id: str, *, archived: bool = True, state_dir: Path | None = None) -> dict[str, Any]:
    sid = sanitize_swarm_id(swarm_id) or "default"
    if sid == "default" and archived:
        raise ValueError("Cannot archive the default swarm.")
    db = _db_for(state_dir)
    if not db.swarm_exists(sid):
        raise KeyError(f"Swarm '{sid}' not found.")
    return db.upsert_meta(sid, archived=bool(archived))


def rename_swarm(swarm_id: str, title: str, *, state_dir: Path | None = None) -> dict[str, Any]:
    sid = sanitize_swarm_id(swarm_id) or "default"
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Swarm title must be non-empty.")
    db = _db_for(state_dir)
    if sid != "default" and not db.swarm_exists(sid):
        raise KeyError(f"Swarm '{sid}' not found.")
    return db.upsert_meta(sid, title=clean_title)


def is_conversation_in_swarm(meta: dict[str, Any] | None, conversation_id: str | None) -> bool:
    if not isinstance(meta, dict) or not conversation_id:
        return False
    clean = str(conversation_id).strip()
    if not clean:
        return False
    for key in ("primaryConversationId", "coordinatorConversationId", "conversationId"):
        if str(meta.get(key) or "").strip() == clean:
            return True
    return clean in [str(x).strip() for x in (meta.get("conversationIds") or [])]


def resolve_swarm_for_conversation(
    conversation_id: str | None,
    *,
    state_dir: Path | str | None = None,
    include_closed: bool = False,
) -> str | None:
    """O(1) SQLite conversation lookup (zero brain-dir scan or read-time mutation)."""
    return _db_for(state_dir).resolve_swarm_for_conversation(conversation_id, include_closed=include_closed)


def resolve_swarm_id(
    *,
    swarm_id: str | None = None,
    conversation_id: str | None = None,
    workspace: str | None = None,
    workspace_path: str | None = None,
    state_dir: Path | None = None,
) -> str:
    explicit = sanitize_swarm_id(swarm_id)
    if explicit:
        return explicit
    clean_conv = str(conversation_id).strip() if conversation_id and str(conversation_id).strip() else None
    if clean_conv:
        matched = resolve_swarm_for_conversation(clean_conv, state_dir=state_dir)
        if matched:
            return matched
        return derive_swarm_id(conversation_id=clean_conv)
    raw_ws = workspace if workspace is not None else workspace_path
    if raw_ws and str(raw_ws).strip():
        norm_ws = normalize_local_path(raw_ws)
        if norm_ws:
            return derive_swarm_id(workspace=norm_ws)
    env_sid = sanitize_swarm_id(os.environ.get("HERMES_A2A_SWARM_ID"))
    if env_sid:
        return env_sid
    return "default"


def resolve_scoped_swarms(
    *,
    conversation_id: str | None = None,
    workspace: str | None = None,
    swarm_id: str | None = None,
    include_archived: bool = False,
    state_dir: Path | None = None,
) -> list[dict[str, Any]]:
    metas = _db_for(state_dir).list_swarm_metas(include_archived=include_archived)
    explicit = sanitize_swarm_id(swarm_id)
    if explicit:
        return [m for m in metas if sanitize_swarm_id(m.get("swarmId")) == explicit]
    clean_conv = str(conversation_id).strip() if conversation_id and str(conversation_id).strip() else None
    if clean_conv:
        return [m for m in metas if is_conversation_in_swarm(m, clean_conv)]
    if workspace and str(workspace).strip():
        norm_ws = normalize_local_path(workspace)
        if norm_ws:
            return [m for m in metas if m.get("workspace") and paths_equal(str(m["workspace"]), norm_ws)]
    return []


# ---------------------------------------------------------------------------
# Multi-Swarm-Aware Server PID Registry (`registry.json`, Zero `.lock` Files)
# ---------------------------------------------------------------------------


def _registry_file(state_dir: Path | None = None) -> Path:
    base = state_dir if state_dir is not None else get_state_dir()
    return base / "registry.json"


def _prune_registry_unlocked(reg: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    changed = False
    if "activeSwarmId" in reg:
        reg.pop("activeSwarmId", None)
        changed = True
    servers = reg.get("servers")
    if not isinstance(servers, dict):
        servers = {}
        reg["servers"] = servers
        changed = True
    for key in list(servers.keys()):
        entry = servers.get(key)
        if not isinstance(entry, dict):
            servers.pop(key, None)
            changed = True
            continue
        try:
            pid_val = int(entry.get("pid") or key)
        except Exception:
            pid_val = 0
        if not pid_alive(pid_val):
            servers.pop(key, None)
            changed = True
    return reg, changed


def get_registry(*, state_dir: Path | None = None) -> dict[str, Any]:
    rfile = _registry_file(state_dir)
    if not rfile.is_file():
        return {"servers": {}, "updatedAt": models.now_iso()}
    with _REGISTRY_LOCK:
        raw = read_json_safe(rfile, {})
        reg = dict(raw) if isinstance(raw, dict) else {}
        reg, changed = _prune_registry_unlocked(reg)
        if changed:
            reg["updatedAt"] = models.now_iso()
            atomic_write_json(rfile, reg)
        return reg


def register_server_instance(
    *,
    http_url: str,
    swarm_id: str = "default",
    workspace: str | None = None,
    workspace_path: str | None = None,
    conversation_id: str | None = None,
    conversation_ids: list[str] | None = None,
    token_file: str | Path | None = None,
    pid: int | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Register or merge a live HTTP server entry in `registry.json` (preserving sibling swarms on the same PID)."""
    proc_pid = int(pid or os.getpid())
    sid = sanitize_swarm_id(swarm_id) or "default"
    raw_ws = workspace if workspace is not None else workspace_path
    norm_ws = normalize_local_path(raw_ws) if raw_ws else None
    ts = models.now_iso()
    rfile = _registry_file(state_dir)
    with _REGISTRY_LOCK:
        raw = read_json_safe(rfile, {})
        reg = dict(raw) if isinstance(raw, dict) else {}
        reg, _ = _prune_registry_unlocked(reg)
        servers = reg.setdefault("servers", {})
        prev = servers.get(str(proc_pid))
        prev_dict = dict(prev) if isinstance(prev, dict) else {}

        # Merge lists across swarms served by this same process so sibling swarms are never clobbered
        sids: list[str] = []
        for s_item in [*(prev_dict.get("swarmIds") or []), prev_dict.get("swarmId"), sid]:
            sc = sanitize_swarm_id(str(s_item or ""))
            if sc and sc not in sids:
                sids.append(sc)

        workspaces: list[str] = []
        for w_item in [*(prev_dict.get("workspaces") or []), prev_dict.get("workspace"), norm_ws]:
            wn = normalize_local_path(str(w_item or "")) if w_item else ""
            if wn and not any(paths_equal(wn, ex) for ex in workspaces):
                workspaces.append(wn)

        cids: list[str] = []
        for c_item in [
            *(prev_dict.get("conversationIds") or []),
            prev_dict.get("conversationId"),
            conversation_id,
            *(conversation_ids or []),
        ]:
            cc = str(c_item or "").strip()
            if cc and cc not in cids:
                cids.append(cc)

        entry: dict[str, Any] = {
            "pid": proc_pid,
            "swarmId": sid,
            "swarmIds": sids,
            "workspace": norm_ws or prev_dict.get("workspace"),
            "workspaces": workspaces,
            "conversationId": str(conversation_id).strip() if conversation_id else prev_dict.get("conversationId"),
            "conversationIds": cids,
            "httpUrl": str(http_url).rstrip("/"),
            "updatedAt": ts,
        }
        if token_file:
            entry["tokenFile"] = str(token_file)
        elif prev_dict.get("tokenFile"):
            entry["tokenFile"] = prev_dict["tokenFile"]
        servers[str(proc_pid)] = entry
        reg["updatedAt"] = ts
        atomic_write_json(rfile, reg)
        return entry


def unregister_server_instance(
    *,
    pid: int | None = None,
    http_url: str | None = None,
    state_dir: Path | None = None,
) -> None:
    proc_pid = str(int(pid or os.getpid()))
    rfile = _registry_file(state_dir)
    if not rfile.is_file():
        return
    try:
        with _REGISTRY_LOCK:
            raw = read_json_safe(rfile, {})
            if not isinstance(raw, dict):
                return
            reg, changed = _prune_registry_unlocked(dict(raw))
            servers = reg.get("servers") or {}
            if proc_pid in servers:
                servers.pop(proc_pid, None)
                changed = True
            if http_url:
                clean_url = str(http_url).rstrip("/")
                for k in [k for k, v in servers.items() if isinstance(v, dict) and v.get("httpUrl") == clean_url]:
                    servers.pop(k, None)
                    changed = True
            if changed:
                reg["updatedAt"] = models.now_iso()
                atomic_write_json(rfile, reg)
    except Exception:
        pass


def list_swarms(
    *,
    include_archived: bool = True,
    current_http_url: str | None = None,
    runtime_tasks_by_swarm: dict[str, list[dict[str, Any]]] | None = None,
    conversation_id: str | None = None,
    workspace: str | None = None,
    state_dir: Path | None = None,
) -> list[dict[str, Any]]:
    db = _db_for(state_dir)
    reg = get_registry(state_dir=state_dir)
    servers = reg.get("servers") or {}
    live_by_swarm: dict[str, str] = {}
    fallback_live_url: str | None = str(current_http_url).rstrip("/") if current_http_url else None
    for srv in servers.values():
        if not isinstance(srv, dict) or not srv.get("httpUrl"):
            continue
        url = str(srv["httpUrl"]).rstrip("/")
        for raw_s in [*(srv.get("swarmIds") or []), srv.get("swarmId")]:
            sid_r = sanitize_swarm_id(str(raw_s or ""))
            if sid_r:
                live_by_swarm.setdefault(sid_r, url)
        if fallback_live_url is None:
            fallback_live_url = url

    metas = db.list_swarm_metas(include_archived=include_archived)
    metas_by_id = {str(m["swarmId"]): m for m in metas}
    swarm_ids: list[str] = ["default"]
    for sid_k in metas_by_id:
        if sid_k not in swarm_ids:
            swarm_ids.append(sid_k)
    for sid_rt in (runtime_tasks_by_swarm or {}).keys():
        clean = sanitize_swarm_id(sid_rt)
        if clean and clean not in swarm_ids:
            swarm_ids.append(clean)

    items: list[dict[str, Any]] = []
    clean_conv = str(conversation_id).strip() if conversation_id and str(conversation_id).strip() else None
    norm_ws = normalize_local_path(workspace) if workspace and str(workspace).strip() else None

    for sid in swarm_ids:
        meta = metas_by_id.get(sid) or db.read_meta(sid) or models.default_swarm_meta(sid)
        if not include_archived and meta.get("archived"):
            continue
        if clean_conv and not is_conversation_in_swarm(meta, clean_conv):
            continue
        elif not clean_conv and norm_ws:
            if not (meta.get("workspace") and paths_equal(str(meta["workspace"]), norm_ws)):
                continue

        in_mem = (runtime_tasks_by_swarm or {}).get(sid)
        db_active, db_total, msg_count, latest_ts = db.summarize_counts(sid)
        if in_mem is not None:
            active_tasks = sum(
                1 for t in in_mem
                if ((t.get("status") or {}).get("state") or "") in models.ACTIVE_STATES
            )
            total_tasks = len(in_mem)
        else:
            active_tasks, total_tasks = db_active, db_total
        updated_at = max(str(meta.get("updatedAt") or ""), latest_ts) or str(meta.get("createdAt") or "")
        http_url = live_by_swarm.get(sid) or fallback_live_url
        items.append({
            "swarmId": sid,
            "title": meta.get("title") or ("Default Swarm" if sid == "default" else sid),
            "goal": meta.get("goal") or "",
            "mission": meta.get("mission") or "",
            "workspace": meta.get("workspace"),
            "primaryConversationId": meta.get("primaryConversationId"),
            "coordinatorConversationId": meta.get("coordinatorConversationId"),
            "conversationIds": list(meta.get("conversationIds") or []),
            "projectId": meta.get("projectId"),
            "createdAt": meta.get("createdAt"),
            "updatedAt": updated_at,
            "archived": bool(meta.get("archived", False)),
            "closed": bool(meta.get("closed", False)),
            "lifecycle": meta.get("lifecycle") or ("archived" if meta.get("archived") else "active"),
            "revision": int(meta.get("revision") or 1),
            "activeTasks": active_tasks,
            "totalTasks": total_tasks,
            "messageCount": msg_count,
            "httpUrl": http_url,
            "online": bool(http_url),
        })

    default_items = [x for x in items if x["swarmId"] == "default"]
    other_active = sorted(
        [x for x in items if x["swarmId"] != "default" and not x.get("archived")],
        key=lambda x: str(x.get("updatedAt") or ""),
        reverse=True,
    )
    other_archived = sorted(
        [x for x in items if x["swarmId"] != "default" and x.get("archived")],
        key=lambda x: str(x.get("updatedAt") or ""),
        reverse=True,
    )
    return default_items + other_active + other_archived


class SwarmStore:
    """Object-oriented facade over the unified SQLite WAL `SwarmDB` and server registry."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self._state_dir = Path(normalize_local_path(str(state_dir))) if state_dir else None

    @property
    def state_dir(self) -> Path:
        return self._state_dir if self._state_dir is not None else get_state_dir()

    @property
    def db(self) -> SwarmDB:
        return get_db(self.state_dir)

    def paths(self, swarm_id: str = "default") -> SwarmPaths:
        return resolve_swarm_paths(swarm_id, state_dir=self.state_dir)

    def thread_lock(self, swarm_id: str = "default") -> threading.RLock:
        return get_swarm_thread_lock(swarm_id)

    def swarm_exists(self, swarm_id: str) -> bool:
        return self.db.swarm_exists(swarm_id)

    def get_revision(self, swarm_id: str) -> tuple[int, str, str]:
        return self.db.get_swarm_revision(swarm_id)

    def read_meta(self, swarm_id: str) -> dict[str, Any] | None:
        return self.db.read_meta(swarm_id)

    def upsert_meta(self, swarm_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.db.upsert_meta(swarm_id, **kwargs)

    def read_board(self, swarm_id: str) -> dict[str, Any]:
        return self.db.read_board_dict(swarm_id)

    def write_board(self, swarm_id: str, board: dict[str, Any]) -> None:
        self.db.write_board_dict(swarm_id, board)

    def kill_member(self, swarm_id: str, name: str, **kwargs: Any) -> dict[str, Any]:
        return self.db.kill_member(swarm_id, name, **kwargs)

    def close_swarm(self, swarm_id: str) -> dict[str, Any]:
        return self.db.close_swarm(swarm_id)

    def mint_capability_token(self, swarm_id: str, member_name: str, role: str, signing_key: str) -> str:
        return self.db.mint_member_capability_token(swarm_id, member_name, role, signing_key)

    def verify_capability_token(self, token: str, signing_key: str) -> dict[str, Any] | None:
        return self.db.verify_member_capability_token(token, signing_key)

    def resolve_swarm_for_conversation(self, conversation_id: str | None, *, include_closed: bool = False) -> str | None:
        return self.db.resolve_swarm_for_conversation(conversation_id, include_closed=include_closed)

    def resolve_swarm_id(self, **kwargs: Any) -> str:
        return resolve_swarm_id(state_dir=self.state_dir, **kwargs)

    def resolve_scoped_swarms(self, **kwargs: Any) -> list[dict[str, Any]]:
        return resolve_scoped_swarms(state_dir=self.state_dir, **kwargs)

    def list_swarms(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list_swarms(state_dir=self.state_dir, **kwargs)

    def archive_swarm(self, swarm_id: str, *, archived: bool = True) -> dict[str, Any]:
        return archive_swarm(swarm_id, archived=archived, state_dir=self.state_dir)

    def rename_swarm(self, swarm_id: str, title: str) -> dict[str, Any]:
        return rename_swarm(swarm_id, title, state_dir=self.state_dir)

    def allocate_wake_seq(self, swarm_id: str) -> int:
        return self.db.allocate_wake_seq(swarm_id)

    def persist_wake_seq(self, swarm_id: str, min_wake_seq: int) -> int:
        return self.db.persist_wake_seq(swarm_id, min_wake_seq)
