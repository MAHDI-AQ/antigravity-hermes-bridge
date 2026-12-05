"""Unified SQLite WAL storage core, transactional deliveries outbox, and capability auth for Hermes Swarm."""

from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
from typing import Any, Iterator
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

import models

_SWARM_ID_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_DRIVE_PATH_RE = re.compile(r"^([A-Za-z]):[\\/]?(.*)$")
_WSL_MNT_RE = re.compile(r"^[\\/]mnt[\\/]([A-Za-z])([\\/].*)?$")
_WIN_RESERVED_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
})

_MENTION_RE = re.compile(r"(?<![\w.-])@([\w][\w-]*)")
_CHANNEL_MENTION_RE = re.compile(r"(?<![\w.-])@#([a-z0-9][a-z0-9_-]{0,47})(?![\w-])", re.IGNORECASE)
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1)[^\r\n])*\1")
_DONE_OR_STALL_RE = re.compile(r"^(?:@[A-Za-z0-9_-]+[\s,:–—-]*)*\[(?:done|stall)\]", re.IGNORECASE)
_RESERVED_CHANNELS = frozenset({"main", "general", "all", "here"})
_CHANNEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_ALL_CHANNEL_ROLES = frozenset({
    models.Role.COORDINATOR.value,
    models.Role.MONITOR.value,
    models.Role.NARRATOR.value,
})
_OBSERVER_ROLES = frozenset({models.Role.MONITOR.value, models.Role.NARRATOR.value})
_OBSERVER_NAME_RE = re.compile(r"^(?:narrator|monitor)(?:-\d+)?$", re.IGNORECASE)
_TERMINAL_CLAIM_STATES = frozenset({
    models.MemberState.KILLED.value,
    models.MemberState.DONE.value,
    models.MemberState.FAILED.value,
    models.MemberState.CANCELED.value,
})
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
_CANCEL_KILL_CAUSES = frozenset({"canceled", "cancelled", "cancel", "killed", "kill", "aborted", "stopped"})
_VALID_LIFECYCLES = frozenset({"active", "paused", "closed", "archived"})

_DB_LOCKS_GUARD = threading.Lock()
_DB_PATH_LOCKS: dict[str, threading.RLock] = {}
_INIT_CACHE_GUARD = threading.Lock()
_INITIALIZED_DBS: dict[str, tuple[int, int]] = {}
_DB_INSTANCES_GUARD = threading.Lock()
_DB_INSTANCES: dict[str, "SwarmDB"] = {}


class ScopeConflictError(ValueError):
    """Raised when a scope claim conflicts with an active claim held by another agent."""


# ---------------------------------------------------------------------------
# Pre-resolve Path Safety & Secret File ACL Helpers
# ---------------------------------------------------------------------------


def sanitize_swarm_id(raw: str | None) -> str:
    """Sanitize a swarm identifier to lowercase `[a-z0-9_-]` and reject Windows device names."""
    if not raw:
        return ""
    cleaned = _SWARM_ID_CLEAN_RE.sub("-", str(raw).strip().lower()).strip("-")
    cleaned = cleaned[:64].strip("-")
    if not cleaned or cleaned in _WIN_RESERVED_DEVICE_NAMES:
        return ""
    return cleaned


def _check_reserved_segments(path_str: str) -> None:
    for seg in re.split(r"[\\/]+", path_str):
        if not seg or seg in (".", ".."):
            continue
        if _DRIVE_PATH_RE.match(seg) and len(seg) == 2:
            continue
        base = seg.rstrip(". ").split(".", 1)[0].lower()
        if base in _WIN_RESERVED_DEVICE_NAMES:
            raise ValueError(f"Path contains reserved Windows device name segment: {seg!r}")


def assert_safe_local_path(raw: str | Path | None) -> str:
    """Validate and normalize a local path, rejecting UNC, remote file://, ADS, NUL, and device names BEFORE resolve()."""
    if raw is None:
        raise ValueError("Path is empty.")
    s = str(raw).strip()
    if not s:
        raise ValueError("Path is empty.")
    if "\x00" in s:
        raise ValueError("Path contains NUL byte.")
    if s.startswith("\\\\") or s.startswith("//"):
        raise ValueError("UNC / network paths are forbidden.")

    is_uri_or_mnt = False
    if s.lower().startswith("file://"):
        is_uri_or_mnt = True
        parsed = urlparse(s)
        netloc = (parsed.netloc or "").strip().lower()
        if netloc and netloc != "localhost":
            raise ValueError(f"Remote file:// URI is forbidden: {parsed.netloc!r}")
        path_str = url2pathname(unquote(parsed.path))
        if "\x00" in path_str or path_str.startswith("\\\\") or path_str.startswith("//"):
            raise ValueError("Resolved file:// URI is unsafe or UNC.")
        s = path_str

    m = _WSL_MNT_RE.match(s)
    if m:
        is_uri_or_mnt = True
        drive = m.group(1).upper()
        rest = (m.group(2) or "/").replace("/", "\\")
        if not rest.startswith("\\"):
            rest = "\\" + rest
        s = f"{drive}:{rest}"

    if s.startswith("~"):
        s = os.path.expanduser(s)
        is_uri_or_mnt = True

    if s.startswith("\\\\") or s.startswith("//"):
        raise ValueError("UNC / network paths are forbidden.")

    # Reject NTFS Alternate Data Streams (`:` anywhere except Windows drive letter prefix `X:`).
    drive_match = _DRIVE_PATH_RE.match(s)
    rest_after_drive = s[2:] if drive_match else s
    if ":" in rest_after_drive:
        raise ValueError("Path contains forbidden colon / NTFS Alternate Data Stream.")

    _check_reserved_segments(s)

    if is_uri_or_mnt or os.path.isabs(s) or drive_match:
        try:
            return str(Path(s).resolve())
        except OSError:
            return os.path.normpath(os.path.abspath(s))
    return os.path.normpath(s)


def is_safe_local_path(raw: str | Path | None) -> bool:
    try:
        assert_safe_local_path(raw)
        return True
    except ValueError:
        return False


def safe_normalize_local_path(raw: str | Path | None) -> str:
    """Normalize a local path safely, returning `''` for empty or unsafe (UNC/ADS/NUL/device) inputs."""
    if not raw:
        return ""
    try:
        return assert_safe_local_path(raw)
    except ValueError:
        return ""


def _norm_compare_key(raw: str | Path | None) -> str:
    norm = safe_normalize_local_path(raw)
    if not norm:
        return ""
    if sys.platform == "win32" or _DRIVE_PATH_RE.match(norm):
        return norm.replace("\\", "/").rstrip("/").lower()
    return norm.rstrip("/") or "/"


def paths_equal(a: str | Path | None, b: str | Path | None) -> bool:
    ka = _norm_compare_key(a)
    kb = _norm_compare_key(b)
    return bool(ka and kb and ka == kb)


def is_path_within(candidate: str | Path, allowed_roots: list[str | Path]) -> bool:
    """Return True if `candidate` safely resolves inside one of `allowed_roots` (pre-resolve checked + symlink-safe)."""
    if not candidate or not allowed_roots:
        return False
    cand_safe = safe_normalize_local_path(candidate)
    if not cand_safe:
        return False
    try:
        cand_real = os.path.realpath(cand_safe)
    except OSError:
        return False
    cand_norm = os.path.normcase(cand_real)
    for root in allowed_roots:
        if not root:
            continue
        root_safe = safe_normalize_local_path(root)
        if not root_safe:
            continue
        try:
            root_real = os.path.realpath(root_safe)
        except OSError:
            continue
        root_norm = os.path.normcase(root_real)
        try:
            if os.path.commonpath([cand_norm, root_norm]) == root_norm:
                return True
        except ValueError:
            continue
    return False


def _apply_user_only_acl(path: Path) -> None:
    """Restrict `path` permissions to the current user (`0o600` on POSIX, user-only DACL on Windows)."""
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        # Resolve current process token user SID string for a strict user + SYSTEM DACL.
        token_handle = wintypes.HANDLE()
        token_query = 0x0008
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token_handle)):
            return
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token_handle, 1, None, 0, ctypes.byref(needed))
            if needed.value == 0:
                return
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(token_handle, 1, buf, needed.value, ctypes.byref(needed)):
                return
            sid_ptr = ctypes.c_void_p.from_buffer(buf).value
            sid_str_ptr = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr), ctypes.byref(sid_str_ptr)):
                return
            try:
                user_sid = sid_str_ptr.value
            finally:
                kernel32.LocalFree(sid_str_ptr)
        finally:
            kernel32.CloseHandle(token_handle)

        if not user_sid:
            return
        sddl = f"D:P(A;;FA;;;{user_sid})(A;;FA;;;SY)"
        sd_ptr = ctypes.c_void_p()
        sddl_rev = 1
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, sddl_rev, ctypes.byref(sd_ptr), None
        ):
            return
        try:
            dacl_present = wintypes.BOOL()
            dacl_ptr = ctypes.c_void_p()
            dacl_defaulted = wintypes.BOOL()
            if advapi32.GetSecurityDescriptorDacl(
                sd_ptr, ctypes.byref(dacl_present), ctypes.byref(dacl_ptr), ctypes.byref(dacl_defaulted)
            ) and dacl_present.value:
                se_file_object = 1
                dacl_info = 0x00000004 | 0x80000000  # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
                advapi32.SetNamedSecurityInfoW(
                    str(path), se_file_object, dacl_info, None, None, dacl_ptr, None
                )
        finally:
            kernel32.LocalFree(sd_ptr)
    except Exception:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def write_secret_file_atomic(path: Path | str, content: str) -> Path:
    """Write secret text atomically with `0o600` / current-user DACL and `fsync` before replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(tmp), flags, 0o600)
    try:
        try:
            os.write(fd, content.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        _apply_user_only_acl(tmp)
        for attempt in range(12):
            try:
                os.replace(str(tmp), str(target))
                break
            except OSError:
                if attempt == 11:
                    raise
                time.sleep(min(0.1, 0.005 * (attempt + 1)))
        _apply_user_only_acl(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return target


# ---------------------------------------------------------------------------
# Canonical Mention, Channel, Unread & Scope Helpers
# ---------------------------------------------------------------------------


def _normalize_scope_key(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    while "//" in s:
        s = s.replace("//", "/")
    if s.startswith("./"):
        s = s[2:]
    return s


def _norm_scope_cmp(raw: str) -> str:
    return _normalize_scope_key(raw).rstrip("/").lower()


def _has_glob(s: str) -> bool:
    return any(ch in s for ch in ("*", "?", "["))


def _scopes_overlap(a: str, b: str) -> bool:
    na = _norm_scope_cmp(a)
    nb = _norm_scope_cmp(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if not _has_glob(na) and not _has_glob(nb):
        return nb.startswith(na + "/") or na.startswith(nb + "/")
    if fnmatch.fnmatchcase(na, nb) or fnmatch.fnmatchcase(nb, na):
        return True
    pa = na.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0].rstrip("/")
    pb = nb.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0].rstrip("/")
    if pa and pb:
        return pa == pb or pb.startswith(pa + "/") or pa.startswith(pb + "/")
    return True


def channel_display_name(raw: str | None) -> str:
    norm = models.normalize_channel_name(raw)
    if norm == models.DEFAULT_CHANNEL:
        return "main"
    return norm.lstrip("#") or "main"


def _strip_code_for_mentions(text: str) -> str:
    if not text:
        return ""
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    return _INLINE_CODE_RE.sub(" ", cleaned)


def extract_mentions(text: str, explicit_to: list[str] | None = None) -> list[str]:
    """Extract unique `@name` targets (excluding `@#channel` mentions) preserving order."""
    found: list[str] = []
    seen_low: set[str] = set()
    for item in explicit_to or []:
        cleaned = str(item or "").strip().lstrip("@")
        if not cleaned or cleaned.startswith("#"):
            continue
        low = cleaned.lower()
        if low not in seen_low:
            seen_low.add(low)
            found.append(cleaned)
    scan_text = _strip_code_for_mentions(text or "")
    for match in _MENTION_RE.finditer(scan_text):
        cleaned = match.group(1).strip()
        low = cleaned.lower()
        if cleaned and low not in seen_low:
            seen_low.add(low)
            found.append(cleaned)
    return found


def extract_channel_mentions(text: str, explicit_to: list[str] | None = None) -> list[str]:
    """Extract unique `@#channel` targets normalized to `#slug` (ignoring `#main`/`#general`)."""
    found: list[str] = []
    seen: set[str] = set()
    candidates: list[str] = []
    for item in explicit_to or []:
        raw = str(item or "").strip()
        if raw.startswith("@#"):
            candidates.append(raw[2:].lower())
        elif raw.startswith("#"):
            candidates.append(raw[1:].lower())
    scan_text = _strip_code_for_mentions(text or "")
    for match in _CHANNEL_MENTION_RE.finditer(scan_text):
        candidates.append(match.group(1).lower())
    for slug in candidates:
        if slug in _RESERVED_CHANNELS or not _CHANNEL_SLUG_RE.match(slug):
            continue
        norm = f"#{slug}"
        if norm not in seen:
            seen.add(norm)
            found.append(norm)
    return found


def effective_member_channels(role: str | None, stored_channels: list[str] | None, name: str = "") -> list[str]:
    if stored_channels is not None:
        raw_list = list(stored_channels)
        if "*" in raw_list:
            return ["*"]
        out: list[str] = []
        for ch in raw_list:
            norm = models.normalize_channel_name(str(ch))
            if norm not in out:
                out.append(norm)
        return out
    r = str(role or "").strip().lower()
    if r in _ALL_CHANNEL_ROLES or _OBSERVER_NAME_RE.match(str(name or "").strip()):
        return ["*"]
    return [models.DEFAULT_CHANNEL]


def _mention_matches_name(mention_tok: str, name_low: str) -> bool:
    ml = str(mention_tok or "").strip().lstrip("@").lower()
    if not ml or not name_low:
        return False
    if ml == "all" or ml == name_low:
        return True
    if "-" in name_low:
        prefix, _, suffix = name_low.rpartition("-")
        if suffix.isdigit() and ml == prefix:
            return True
    return False


def sees_in(
    name: str,
    eff_chs: list[str],
    msg: dict[str, Any],
    channels_map: dict[str, Any] | None = None,
) -> bool:
    ch = models.normalize_channel_name(msg.get("channel"))
    sender = str(msg.get("sender") or msg.get("agent") or "").strip()
    nlow = str(name or "").strip().lstrip("@").lower()
    if ch == models.DEFAULT_CHANNEL or (nlow and sender.lower() == nlow):
        return True
    if "*" in eff_chs or ch in eff_chs:
        return True
    raw_mentions = msg.get("mentions")
    if raw_mentions is None:
        raw_mentions = extract_mentions(str(msg.get("summary") or msg.get("text") or ""))
    if any(_mention_matches_name(str(x), nlow) for x in (raw_mentions or [])):
        return True
    raw_ch_mentions = msg.get("channelMentions")
    if raw_ch_mentions is None:
        raw_ch_mentions = extract_channel_mentions(str(msg.get("summary") or msg.get("text") or ""))
    cmap = channels_map or {}
    for cm in raw_ch_mentions or []:
        norm_cm = models.normalize_channel_name(str(cm))
        if norm_cm == models.DEFAULT_CHANNEL:
            continue
        crec = cmap.get(norm_cm)
        if isinstance(crec, dict) and crec.get("archived"):
            continue
        if "*" in eff_chs or norm_cm in eff_chs:
            return True
    return False


def compute_visible_unread(
    name: str,
    member_rec: dict[str, Any] | None,
    msgs: list[dict[str, Any]],
    channels_map: dict[str, Any] | None = None,
) -> tuple[int, list[int]]:
    rec = member_rec or {}
    eff_chs = effective_member_channels(rec.get("role"), rec.get("channels"), name)
    last_read = int(rec.get("lastReadSeq") or 0)
    nlow = str(name or "").strip().lstrip("@").lower()
    unseen_seqs: list[int] = []
    for m in msgs:
        if not isinstance(m, dict) or isinstance(m.get("control"), dict):
            continue
        seq = int(m.get("seq") or 0)
        if seq <= last_read:
            continue
        sender_low = str(m.get("sender") or m.get("agent") or "").strip().lower()
        if nlow and sender_low == nlow:
            continue
        read_by = [str(r).strip().lower() for r in (m.get("readBy") or []) if str(r).strip()]
        if nlow and nlow in read_by:
            continue
        if sees_in(name, eff_chs, m, channels_map):
            unseen_seqs.append(seq)
    return len(unseen_seqs), unseen_seqs


def _is_claim_expired(claim: dict[str, Any], members: dict[str, Any], now_dt: datetime) -> bool:
    exp = claim.get("expiresAt")
    if exp:
        try:
            exp_dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt <= now_dt:
                return True
        except ValueError:
            pass
    holder = str(claim.get("holder") or "").strip().lower()
    if holder:
        for mname, mrec in members.items():
            if mname.lower() == holder and isinstance(mrec, dict):
                mstate = str(mrec.get("state") or "").strip().lower()
                if bool(mrec.get("killed")) or mstate in _TERMINAL_CLAIM_STATES:
                    return True
                break
    return False


# ---------------------------------------------------------------------------
# In-Process Zero-Polling Reactive Delivery Notifier
# ---------------------------------------------------------------------------


class DeliveryNotifier:
    """Thread-safe cross-loop reactive waiter hub waking long-polls on deliveries, kill, or close."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # swarm_id -> list of (event, loop, member_low_or_None, reasons_list)
        self._waiters: dict[str, list[tuple[asyncio.Event, asyncio.AbstractEventLoop, str | None, list[str]]]] = {}

    def register(
        self,
        swarm_id: str,
        member: str | None = None,
    ) -> tuple[asyncio.Event, list[str], tuple[str, tuple[asyncio.Event, asyncio.AbstractEventLoop, str | None, list[str]]]]:
        sid = "*" if str(swarm_id).strip() == "*" else (sanitize_swarm_id(swarm_id) or "default")
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        reasons: list[str] = []
        mlow = str(member or "").strip().lower() or None
        entry = (ev, loop, mlow, reasons)
        with self._lock:
            self._waiters.setdefault(sid, []).append(entry)
        return ev, reasons, (sid, entry)

    def unregister(self, token: tuple[str, tuple[asyncio.Event, asyncio.AbstractEventLoop, str | None, list[str]]]) -> None:
        sid, entry = token
        with self._lock:
            bucket = self._waiters.get(sid)
            if not bucket:
                return
            self._waiters[sid] = [x for x in bucket if x is not entry]
            if not self._waiters[sid]:
                self._waiters.pop(sid, None)

    def notify(
        self,
        swarm_id: str,
        *,
        recipients: set[str] | list[str] | None = None,
        reason: str = "delivery",
    ) -> None:
        sid = sanitize_swarm_id(swarm_id) or "default"
        recip_low = {str(r).strip().lower() for r in recipients if str(r).strip()} if recipients is not None else None
        with self._lock:
            targets = list(self._waiters.get(sid) or [])
            if sid != "*":
                targets.extend(self._waiters.get("*") or [])
        for ev, loop, mlow, reasons in targets:
            if recip_low is not None and mlow is not None and mlow not in recip_low:
                continue
            reasons.append(reason)
            if not loop.is_closed() and loop.is_running():
                try:
                    cur = asyncio.get_running_loop()
                except RuntimeError:
                    cur = None
                if cur is loop:
                    ev.set()
                else:
                    try:
                        loop.call_soon_threadsafe(ev.set)
                    except RuntimeError:
                        pass
            else:
                try:
                    ev.set()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Unified SQLite WAL Core (`SwarmDB`)
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS swarms (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    mission TEXT NOT NULL DEFAULT '',
    workspace TEXT,
    project_id TEXT,
    primary_conversation_id TEXT,
    coordinator_conversation_id TEXT,
    plan_json TEXT NOT NULL DEFAULT '{}',
    channels_json TEXT NOT NULL DEFAULT '{}',
    frames_json TEXT NOT NULL DEFAULT '[]',
    subagents_json TEXT NOT NULL DEFAULT '{}',
    wake_seq INTEGER NOT NULL DEFAULT 0,
    next_seq INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle IN ('active', 'paused', 'closed', 'archived')),
    epoch INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    conv_id TEXT PRIMARY KEY,
    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
    member_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    bound_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_swarm ON conversations(swarm_id, active);

CREATE TABLE IF NOT EXISTS members (
    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'worker',
    tier INTEGER NOT NULL DEFAULT 2,
    runtime TEXT NOT NULL DEFAULT 'hermes',
    state TEXT NOT NULL DEFAULT 'waiting',
    killed INTEGER NOT NULL DEFAULT 0,
    assignment TEXT NOT NULL DEFAULT '',
    model TEXT,
    provider TEXT,
    session_id TEXT,
    workdir TEXT,
    worktree_path TEXT,
    worktree_branch TEXT,
    channels_json TEXT,
    last_read_seq INTEGER NOT NULL DEFAULT 0,
    last_post_seq INTEGER NOT NULL DEFAULT 0,
    capability_hmac TEXT,
    parent TEXT,
    parent_task_id TEXT,
    task_id TEXT,
    context_id TEXT,
    conversation_id TEXT,
    wait_since TEXT,
    waiter_id TEXT,
    wait_expires_at TEXT,
    subagents_json TEXT NOT NULL DEFAULT '[]',
    last_heartbeat_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (swarm_id, name)
);
CREATE INDEX IF NOT EXISTS idx_members_conv ON members(conversation_id);

CREATE TABLE IF NOT EXISTS messages (
    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    msg_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    sender_role TEXT NOT NULL DEFAULT 'worker',
    sender_tier INTEGER NOT NULL DEFAULT 2,
    channel TEXT NOT NULL DEFAULT '#general',
    kind TEXT NOT NULL DEFAULT 'post',
    msg_type TEXT NOT NULL DEFAULT 'post',
    summary TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    files_json TEXT NOT NULL DEFAULT '[]',
    refs_json TEXT NOT NULL DEFAULT '[]',
    mentions_json TEXT NOT NULL DEFAULT '[]',
    channel_mentions_json TEXT NOT NULL DEFAULT '[]',
    reply_to_seq INTEGER,
    reply_to_raw TEXT,
    thread_id TEXT,
    task_id TEXT,
    context_id TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    read_by_json TEXT NOT NULL DEFAULT '[]',
    control_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (swarm_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_messages_swarm_channel ON messages(swarm_id, channel, seq);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
    recipient TEXT NOT NULL,
    event_seq INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    cause TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'leased', 'acked', 'dropped')),
    lease_owner TEXT,
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (swarm_id, recipient, event_seq, kind)
);
CREATE INDEX IF NOT EXISTS idx_deliveries_recipient_state ON deliveries(swarm_id, recipient, state, delivery_id);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
    member_name TEXT NOT NULL DEFAULT '',
    context_id TEXT NOT NULL DEFAULT '',
    hermes_session_id TEXT,
    state TEXT NOT NULL DEFAULT 'TASK_STATE_SUBMITTED',
    model TEXT,
    provider TEXT,
    worktree_path TEXT,
    worktree_branch TEXT,
    tokens_json TEXT NOT NULL DEFAULT '{}',
    cost_usd REAL,
    error_text TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    ended_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_swarm ON tasks(swarm_id, updated_at);

CREATE TABLE IF NOT EXISTS claims (
    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    holder TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    task_id TEXT,
    worktree_path TEXT,
    claimed_at TEXT NOT NULL,
    ttl_seconds REAL,
    expires_at TEXT,
    PRIMARY KEY (swarm_id, scope)
);
CREATE INDEX IF NOT EXISTS idx_claims_holder ON claims(swarm_id, holder);
"""


def _get_db_lock(db_key: str) -> threading.RLock:
    with _DB_LOCKS_GUARD:
        lock = _DB_PATH_LOCKS.get(db_key)
        if lock is None:
            if len(_DB_PATH_LOCKS) > 256:
                _DB_PATH_LOCKS.clear()
            lock = threading.RLock()
            _DB_PATH_LOCKS[db_key] = lock
        return lock


def _jloads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if val is not None else default
    except Exception:
        return default


def _jdumps(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"))


def _default_channels_json() -> str:
    return _jdumps({models.DEFAULT_CHANNEL: models.new_channel_record(models.DEFAULT_CHANNEL, description="Primary swarm channel")})


def _default_plan_json() -> str:
    return _jdumps({"summary": "", "threads": [], "tasks": [], "updatedAt": models.now_iso()})


def _find_member_row_ci(conn: sqlite3.Connection, swarm_id: str, name: str) -> sqlite3.Row | None:
    clean = str(name or "").strip().lstrip("@")
    if not clean:
        return None
    row = conn.execute(
        "SELECT * FROM members WHERE swarm_id = ? AND name = ?",
        (swarm_id, clean),
    ).fetchone()
    if row is not None:
        return row
    return conn.execute(
        "SELECT * FROM members WHERE swarm_id = ? AND LOWER(name) = LOWER(?)",
        (swarm_id, clean),
    ).fetchone()


def _row_to_member_dict(row: sqlite3.Row) -> dict[str, Any]:
    channels_raw = _jloads(row["channels_json"], None) if row["channels_json"] is not None else None
    subagents = _jloads(row["subagents_json"], [])
    eff_rt = str(row["runtime"] or "hermes")
    eff_role = models.normalize_member_role(row["role"], runtime=eff_rt, default=models.Role.WORKER.value)
    return {
        "name": str(row["name"]),
        "role": eff_role,
        "tier": int(row["tier"] or 2),
        "runtime": eff_rt,
        "state": str(row["state"] or models.MemberState.WAITING.value),
        "assignment": str(row["assignment"] or ""),
        "channels": channels_raw,
        "parent": row["parent"],
        "parentTaskId": row["parent_task_id"],
        "taskId": row["task_id"],
        "contextId": row["context_id"],
        "sessionId": row["session_id"],
        "conversationId": row["conversation_id"],
        "model": row["model"],
        "provider": row["provider"],
        "workdir": row["workdir"],
        "worktreePath": row["worktree_path"],
        "worktreeBranch": row["worktree_branch"],
        "waitSince": row["wait_since"],
        "waiterId": row["waiter_id"],
        "waitExpiresAt": row["wait_expires_at"],
        "lastReadSeq": int(row["last_read_seq"] or 0),
        "lastPostSeq": int(row["last_post_seq"] or 0),
        "killed": bool(row["killed"]),
        "subagents": subagents if isinstance(subagents, list) else [],
        "lastHeartbeatAt": row["last_heartbeat_at"] or row["updated_at"],
        "updatedAt": str(row["updated_at"]),
    }


def _row_to_message_dict(row: sqlite3.Row) -> dict[str, Any]:
    reply_to: int | str | None = row["reply_to_seq"]
    if reply_to is None and row["reply_to_raw"]:
        reply_to = row["reply_to_raw"]
    ch = models.normalize_channel_name(row["channel"])
    msg: dict[str, Any] = {
        "id": str(row["msg_id"]),
        "seq": int(row["seq"]),
        "type": str(row["msg_type"] or models.MessageType.POST.value),
        "channel": ch,
        "channels": [ch],
        "sender": str(row["sender"]),
        "senderRole": str(row["sender_role"] or models.Role.WORKER.value),
        "senderTier": int(row["sender_tier"] or 2),
        "mentions": _jloads(row["mentions_json"], []),
        "channelMentions": _jloads(row["channel_mentions_json"], []),
        "replyTo": reply_to,
        "threadId": row["thread_id"],
        "taskId": row["task_id"],
        "contextId": row["context_id"],
        "summary": str(row["summary"] or ""),
        "details": str(row["details"] or ""),
        "body": str(row["body"] or ""),
        "files": _jloads(row["files_json"], []),
        "refs": _jloads(row["refs_json"], []),
        "status": str(row["status"] or "open"),
        "readBy": _jloads(row["read_by_json"], []),
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["created_at"]),
    }
    raw_kind = str(row["kind"] or "").strip().lower()
    if raw_kind and raw_kind != msg["type"]:
        msg["kind"] = raw_kind
    ctrl = _jloads(row["control_json"], None)
    if isinstance(ctrl, dict):
        msg["control"] = ctrl
    return msg


def _row_to_claim_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "scope": str(row["scope"]),
        "holder": str(row["holder"]),
        "taskId": row["task_id"],
        "worktreePath": row["worktree_path"],
        "notes": str(row["notes"] or ""),
        "claimedAt": str(row["claimed_at"]),
        "ttlSeconds": row["ttl_seconds"],
        "expiresAt": row["expires_at"],
    }


def _row_to_delivery_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "deliveryId": int(row["delivery_id"]),
        "swarmId": str(row["swarm_id"]),
        "recipient": str(row["recipient"]),
        "eventSeq": int(row["event_seq"]),
        "kind": str(row["kind"]),
        "cause": str(row["cause"] or ""),
        "payload": _jloads(row["payload_json"], {}),
        "state": str(row["state"]),
        "leaseOwner": row["lease_owner"],
        "leaseExpiresAt": row["lease_expires_at"],
        "createdAt": str(row["created_at"]),
    }


class SwarmDB:
    """Single-file SQLite WAL database owning all 7 canonical swarm tables and transactional outbox."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(assert_safe_local_path(state_dir))
        self.db_path = self.state_dir / "swarm.db"
        self._db_key = os.path.normcase(os.path.abspath(str(self.db_path)))
        self._lock = _get_db_lock(self._db_key)
        self.notifier = DeliveryNotifier()

    def _open_conn(self) -> sqlite3.Connection:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _ensure_initialized(self) -> None:
        try:
            st = self.db_path.stat()
            sig = (int(getattr(st, "st_ino", 0)), int(st.st_ctime_ns))
        except OSError:
            sig = None
        if sig is not None:
            with _INIT_CACHE_GUARD:
                if _INITIALIZED_DBS.get(self._db_key) == sig:
                    return
        with self._lock:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            conn = self._open_conn()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA wal_autocheckpoint=1000")
                conn.executescript(_SCHEMA_SQL)
            finally:
                conn.close()
            try:
                st2 = self.db_path.stat()
                with _INIT_CACHE_GUARD:
                    if len(_INITIALIZED_DBS) > 256:
                        _INITIALIZED_DBS.clear()
                    _INITIALIZED_DBS[self._db_key] = (int(getattr(st2, "st_ino", 0)), int(st2.st_ctime_ns))
            except OSError:
                pass

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        self._ensure_initialized()
        conn = self._open_conn()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        self._ensure_initialized()
        with self._lock:
            conn = self._open_conn()
            try:
                for attempt in range(25):
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                            if attempt == 24:
                                raise
                            time.sleep(min(0.05, 0.004 * (attempt + 1)) * random.uniform(0.6, 1.4))
                            continue
                        raise
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            finally:
                conn.close()

    def _has_db_or_legacy(self) -> bool:
        if self.db_path.is_file():
            return True
        swarms_dir = self.state_dir / "swarms"
        return swarms_dir.is_dir()

    def _ensure_swarm_row(self, conn: sqlite3.Connection, swarm_id: str, *, title: str | None = None) -> sqlite3.Row:
        sid = sanitize_swarm_id(swarm_id) or "default"
        row = conn.execute("SELECT * FROM swarms WHERE id = ?", (sid,)).fetchone()
        if row is not None:
            return row
        ts = models.now_iso()
        resolved_title = (title or "").strip() or ("Default Swarm" if sid == "default" else sid)
        conn.execute(
            """
            INSERT INTO swarms (
                id, title, goal, mission, workspace, project_id,
                primary_conversation_id, coordinator_conversation_id,
                plan_json, channels_json, frames_json, subagents_json,
                wake_seq, next_seq, revision, lifecycle, epoch, created_at, updated_at
            ) VALUES (?, ?, '', '', NULL, NULL, NULL, NULL, ?, ?, '[]', '{}', 0, 1, 1, 'active', 1, ?, ?)
            """,
            (sid, resolved_title, _default_plan_json(), _default_channels_json(), ts, ts),
        )
        out = conn.execute("SELECT * FROM swarms WHERE id = ?", (sid,)).fetchone()
        assert out is not None
        return out

    def _bump_revision(self, conn: sqlite3.Connection, swarm_id: str, ts: str | None = None) -> int:
        now_s = ts or models.now_iso()
        conn.execute(
            "UPDATE swarms SET revision = revision + 1, updated_at = ? WHERE id = ?",
            (now_s, swarm_id),
        )
        row = conn.execute("SELECT revision FROM swarms WHERE id = ?", (swarm_id,)).fetchone()
        return int(row["revision"]) if row else 1

    # -----------------------------------------------------------------------
    # Lightweight One-Shot Legacy JSON Migration (`state/swarms/<sid>/*`)
    # -----------------------------------------------------------------------

    def _read_legacy_json(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def maybe_migrate_legacy_swarm(self, swarm_id: str) -> bool:
        """One-shot import of legacy `swarms/<sid>/{meta,board,tasks}.json` into SQLite if not yet migrated."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        sdir = self.state_dir / "swarms" / sid
        meta_f = sdir / "meta.json"
        board_f = sdir / "board.json"
        tasks_f = sdir / "tasks.json"
        if not (meta_f.is_file() or board_f.is_file() or tasks_f.is_file()):
            return False

        if self.db_path.is_file():
            with self._read_conn() as conn:
                if conn.execute("SELECT 1 FROM swarms WHERE id = ?", (sid,)).fetchone() is not None:
                    return False

        raw_meta = self._read_legacy_json(meta_f) or {}
        raw_board = self._read_legacy_json(board_f) or {}
        raw_tasks = self._read_legacy_json(tasks_f) or {}
        arch_msgs: list[dict[str, Any]] = []
        arch_f = sdir / "board_archive.jsonl"
        if arch_f.is_file():
            try:
                for line in arch_f.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            arch_msgs.append(obj)
                    except ValueError:
                        continue
            except OSError:
                pass

        with self._write_tx() as conn:
            if conn.execute("SELECT 1 FROM swarms WHERE id = ?", (sid,)).fetchone() is not None:
                return False
            ts = models.now_iso()
            ws_raw = raw_meta.get("workspace") or raw_meta.get("workspacePath")
            norm_ws = safe_normalize_local_path(ws_raw) if ws_raw else None
            prim_cid = str(raw_meta.get("primaryConversationId") or raw_meta.get("conversationId") or "").strip() or None
            coord_cid = str(raw_meta.get("coordinatorConversationId") or "").strip() or None
            title = str(raw_meta.get("title") or raw_board.get("title") or "").strip()
            if not title:
                title = Path(norm_ws).name if norm_ws else ("Default Swarm" if sid == "default" else sid)
            goal = str(raw_meta.get("goal") or raw_board.get("goal") or "")
            mission = str(raw_meta.get("mission") or raw_board.get("mission") or "")
            archived = bool(raw_meta.get("archived", False))
            closed = bool(raw_board.get("closed", False))
            lifecycle = "closed" if closed else ("archived" if archived else "active")

            # Channels
            ch_map: dict[str, Any] = {
                models.DEFAULT_CHANNEL: models.new_channel_record(models.DEFAULT_CHANNEL, description="Primary swarm channel")
            }
            if isinstance(raw_board.get("channels"), dict):
                for ck, cv in raw_board["channels"].items():
                    nch = models.normalize_channel_name(str(ck))
                    if isinstance(cv, dict):
                        rec = models.new_channel_record(
                            nch,
                            description=str(cv.get("description") or ""),
                            topic=str(cv.get("topic") or cv.get("description") or ""),
                            subscribers=[str(x) for x in (cv.get("subscribers") or []) if str(x).strip()],
                            archived=bool(cv.get("archived", False)),
                        )
                        if cv.get("createdAt"):
                            rec["createdAt"] = str(cv["createdAt"])
                        if cv.get("updatedAt"):
                            rec["updatedAt"] = str(cv["updatedAt"])
                        if cv.get("createdBy"):
                            rec["createdBy"] = str(cv["createdBy"])
                        ch_map[nch] = rec

            # Plan
            plan_obj = raw_board.get("plan") if isinstance(raw_board.get("plan"), dict) else {
                "summary": "", "threads": [], "tasks": [], "updatedAt": ts,
            }
            frames_list = [dict(f) for f in (raw_board.get("frames") or []) if isinstance(f, dict)]
            subagents_obj = dict(raw_board.get("subagents") or {}) if isinstance(raw_board.get("subagents"), dict) else {}

            # Messages (archive + live deduplicated by seq)
            by_seq: dict[int, dict[str, Any]] = {}
            max_seq = 0
            for idx, item in enumerate([*arch_msgs, *(raw_board.get("messages") or [])], start=1):
                if not isinstance(item, dict):
                    continue
                sval = int(item.get("seq") or idx)
                if sval > max_seq:
                    max_seq = sval
                by_seq[sval] = item
            next_seq = max(int(raw_board.get("nextSeq") or (max_seq + 1)), max_seq + 1)

            conn.execute(
                """
                INSERT INTO swarms (
                    id, title, goal, mission, workspace, project_id,
                    primary_conversation_id, coordinator_conversation_id,
                    plan_json, channels_json, frames_json, subagents_json,
                    wake_seq, next_seq, revision, lifecycle, epoch, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 1, ?, ?)
                """,
                (
                    sid,
                    title,
                    goal,
                    mission,
                    norm_ws,
                    str(raw_meta.get("projectId")).strip() if raw_meta.get("projectId") else None,
                    prim_cid,
                    coord_cid,
                    _jdumps(plan_obj),
                    _jdumps(ch_map),
                    _jdumps(frames_list),
                    _jdumps(subagents_obj),
                    max(0, int(raw_meta.get("wakeSeq") or 0)),
                    next_seq,
                    lifecycle,
                    str(raw_meta.get("createdAt") or ts),
                    str(raw_meta.get("updatedAt") or raw_board.get("updatedAt") or ts),
                ),
            )

            conv_active = 1 if lifecycle == "active" else 0
            if prim_cid:
                conn.execute(
                    "INSERT OR REPLACE INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (prim_cid, sid, models.Role.PRIMARY.value, models.Role.PRIMARY.value, conv_active, ts),
                )
            if coord_cid:
                conn.execute(
                    "INSERT OR REPLACE INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (coord_cid, sid, models.Role.COORDINATOR.value, models.Role.COORDINATOR.value, conv_active, ts),
                )
            for extra_cid in raw_meta.get("conversationIds") or []:
                ec = str(extra_cid or "").strip()
                if ec and ec not in (prim_cid, coord_cid):
                    conn.execute(
                        "INSERT OR IGNORE INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at) VALUES (?, ?, '', '', ?, ?)",
                        (ec, sid, conv_active, ts),
                    )

            # Members (preserving IDE roles losslessly)
            if isinstance(raw_board.get("members"), dict):
                for mk, mv in raw_board["members"].items():
                    if not isinstance(mv, dict):
                        continue
                    mname = str(mv.get("name") or mk).strip()
                    if not mname:
                        continue
                    raw_role = str(mv.get("role") or (models.Role.COORDINATOR.value if mname == "coordinator" else models.Role.WORKER.value))
                    eff_rt = str(mv.get("runtime") or ("antigravity" if raw_role.strip().lower() == models.Role.COORDINATOR.value else "hermes")).strip().lower()
                    role = models.normalize_member_role(raw_role, runtime=eff_rt, default=models.Role.WORKER.value)
                    killed_int = 1 if (bool(mv.get("killed")) or str(mv.get("state") or "").lower() == "killed") else 0
                    mcid = str(mv.get("conversationId") or "").strip() or None
                    raw_chs = mv.get("channels")
                    chs_json = _jdumps(["*" if str(c).strip() == "*" else models.normalize_channel_name(str(c)) for c in raw_chs]) if isinstance(raw_chs, list) else None
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO members (
                            swarm_id, name, role, tier, runtime, state, killed, assignment,
                            model, provider, session_id, workdir, worktree_path, worktree_branch,
                            channels_json, last_read_seq, last_post_seq, capability_hmac,
                            parent, parent_task_id, task_id, context_id, conversation_id,
                            wait_since, waiter_id, wait_expires_at, subagents_json, last_heartbeat_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                        """,
                        (
                            sid, mname, role, int(mv.get("tier") or (3 if role == "subagent" else 2)),
                            eff_rt, models.MemberState.KILLED.value if killed_int else str(mv.get("state") or "waiting"),
                            killed_int, str(mv.get("assignment") or ""),
                            mv.get("model"), mv.get("provider"), mv.get("sessionId"),
                            safe_normalize_local_path(mv.get("workdir")) or None,
                            safe_normalize_local_path(mv.get("worktreePath")) or None,
                            mv.get("worktreeBranch"), chs_json,
                            int(mv.get("lastReadSeq") or 0), int(mv.get("lastPostSeq") or 0),
                            mv.get("parent"), mv.get("parentTaskId"), mv.get("taskId"), mv.get("contextId"),
                            mcid, mv.get("waitSince"), mv.get("waiterId"),
                            _jdumps(mv.get("subagents") if isinstance(mv.get("subagents"), list) else []),
                            str(mv.get("lastHeartbeatAt") or mv.get("updatedAt") or ts),
                            str(mv.get("updatedAt") or ts),
                        ),
                    )
                    if mcid:
                        conn.execute(
                            "INSERT OR REPLACE INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (mcid, sid, mname, role, 0 if (killed_int or lifecycle != "active") else 1, ts),
                        )

            # Messages
            for sval in sorted(by_seq.keys()):
                item = by_seq[sval]
                ch = models.normalize_channel_name(item.get("channel"))
                summary = str(item.get("summary") or item.get("text") or "")
                details = str(item.get("details") or "")
                body = f"{summary}\n\n{details}" if (summary and details and details != summary) else (details or summary)
                raw_kind = str(item.get("kind") or item.get("type") or "post").strip().lower()
                mtype = models.normalize_message_type(item.get("type") or raw_kind)
                rep = item.get("replyTo")
                rep_seq = int(rep) if isinstance(rep, int) or (isinstance(rep, str) and rep.isdigit()) else None
                rep_raw = None if rep_seq is not None else (str(rep) if rep is not None else None)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO messages (
                        swarm_id, seq, msg_id, sender, sender_role, sender_tier, channel,
                        kind, msg_type, summary, details, body, files_json, refs_json,
                        mentions_json, channel_mentions_json, reply_to_seq, reply_to_raw,
                        thread_id, task_id, context_id, status, read_by_json, control_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid, sval, str(item.get("id") or models.new_id("bmsg-")),
                        str(item.get("sender") or item.get("agent") or "worker"),
                        models.normalize_member_role(item.get("senderRole"), default=models.Role.WORKER.value),
                        int(item.get("senderTier") or 2), ch, raw_kind or mtype, mtype,
                        summary, details, body,
                        _jdumps([str(f) for f in (item.get("files") or []) if str(f).strip()]),
                        _jdumps([dict(r) for r in (item.get("refs") or []) if isinstance(r, dict)]),
                        _jdumps([str(m) for m in (item.get("mentions") or []) if str(m).strip()]),
                        _jdumps([str(c) for c in (item.get("channelMentions") or []) if str(c).strip()]),
                        rep_seq, rep_raw, item.get("threadId"), item.get("taskId"), item.get("contextId"),
                        str(item.get("status") or "open"),
                        _jdumps([str(r) for r in (item.get("readBy") or []) if str(r).strip()]),
                        _jdumps(item["control"]) if isinstance(item.get("control"), dict) else None,
                        str(item.get("createdAt") or ts),
                    ),
                )

            # Claims
            if isinstance(raw_board.get("claims"), dict):
                for sk, cv in raw_board["claims"].items():
                    if not isinstance(cv, dict):
                        continue
                    scope_val = _normalize_scope_key(str(cv.get("scope") or sk))
                    holder_val = str(cv.get("holder") or cv.get("member") or cv.get("taskId") or "").strip()
                    if not scope_val or not holder_val:
                        continue
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO claims (
                            swarm_id, scope, holder, notes, task_id, worktree_path, claimed_at, ttl_seconds, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid, scope_val, holder_val, str(cv.get("notes") or ""),
                            cv.get("taskId"), safe_normalize_local_path(cv.get("worktreePath")) or None,
                            str(cv.get("claimedAt") or ts), cv.get("ttlSeconds"), cv.get("expiresAt"),
                        ),
                    )

            # Pending mentions -> deliveries (only for active swarms)
            if lifecycle == "active" and isinstance(raw_board.get("pendingMentions"), dict):
                for wkey, plist in raw_board["pendingMentions"].items():
                    if not isinstance(plist, list):
                        continue
                    for pitem in plist:
                        if not isinstance(pitem, dict):
                            continue
                        pseq = int(pitem.get("seq") or 0)
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO deliveries (
                                swarm_id, recipient, event_seq, kind, cause, payload_json, state, created_at
                            ) VALUES (?, ?, ?, 'mention', 'migrated', ?, 'pending', ?)
                            """,
                            (sid, str(wkey).strip(), pseq, _jdumps(pitem), str(pitem.get("createdAt") or ts)),
                        )

            # Tasks
            if isinstance(raw_tasks.get("tasks"), dict):
                for tid, tobj in raw_tasks["tasks"].items():
                    if not isinstance(tobj, dict):
                        continue
                    tmeta = tobj.get("metadata") or {}
                    wcfg = tmeta.get("workerConfig") or {}
                    act = tmeta.get("liveActivity") or {}
                    st_obj = tobj.get("status") or {}
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO tasks (
                            id, swarm_id, member_name, context_id, hermes_session_id, state,
                            model, provider, worktree_path, worktree_branch, tokens_json,
                            cost_usd, error_text, payload_json, started_at, ended_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(tobj.get("id") or tid), sid,
                            str(wcfg.get("worker_name") or ""),
                            str(tobj.get("contextId") or ""),
                            act.get("hermesSessionId"),
                            str(st_obj.get("state") or models.TaskState.SUBMITTED.value),
                            wcfg.get("model"), wcfg.get("provider"),
                            tmeta.get("worktreePath"), tmeta.get("worktreeBranch"),
                            _jdumps(tmeta.get("tokens") or {}),
                            tmeta.get("costUsd"), str(act.get("lastError") or ""),
                            _jdumps(tobj), act.get("startedAt") or tmeta.get("createdAt"),
                            act.get("endedAt"), str(st_obj.get("timestamp") or ts),
                        ),
                    )
        return True

    def migrate_all_legacy_swarms(self) -> int:
        swarms_dir = self.state_dir / "swarms"
        if not swarms_dir.is_dir():
            return 0
        migrated = 0
        try:
            for entry in sorted(swarms_dir.iterdir()):
                if entry.is_dir():
                    sid = sanitize_swarm_id(entry.name)
                    if sid and self.maybe_migrate_legacy_swarm(sid):
                        migrated += 1
        except OSError:
            pass
        return migrated

    # -----------------------------------------------------------------------
    # Swarms & Conversations (O(1) Revision, Zero Read-Time Mutation)
    # -----------------------------------------------------------------------

    def swarm_exists(self, swarm_id: str) -> bool:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return False
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return False
        with self._read_conn() as conn:
            return conn.execute("SELECT 1 FROM swarms WHERE id = ?", (sid,)).fetchone() is not None

    def get_swarm_revision(self, swarm_id: str) -> tuple[int, str, str]:
        """O(1) lookup returning `(revision, lifecycle, updated_at)` for exact ETag computation."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return 0, "active", ""
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return 0, "active", ""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT revision, lifecycle, updated_at FROM swarms WHERE id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                return 0, "active", ""
            return int(row["revision"]), str(row["lifecycle"]), str(row["updated_at"])

    def _build_meta_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        sid = str(row["id"])
        conv_rows = conn.execute(
            "SELECT conv_id FROM conversations WHERE swarm_id = ? ORDER BY bound_at ASC, conv_id ASC",
            (sid,),
        ).fetchall()
        cids: list[str] = []
        for item in [row["primary_conversation_id"], row["coordinator_conversation_id"], *[r["conv_id"] for r in conv_rows]]:
            c = str(item or "").strip()
            if c and c not in cids:
                cids.append(c)
        lifecycle = str(row["lifecycle"] or "active")
        return {
            "schemaVersion": models.SCHEMA_VERSION,
            "swarmId": sid,
            "title": str(row["title"] or ("Default Swarm" if sid == "default" else sid)),
            "goal": str(row["goal"] or ""),
            "mission": str(row["mission"] or ""),
            "workspace": row["workspace"],
            "primaryConversationId": row["primary_conversation_id"],
            "coordinatorConversationId": row["coordinator_conversation_id"],
            "conversationIds": cids,
            "projectId": row["project_id"],
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
            "archived": lifecycle in ("archived", "closed"),
            "closed": lifecycle == "closed",
            "lifecycle": lifecycle,
            "revision": int(row["revision"] or 1),
            "epoch": int(row["epoch"] or 1),
            "wakeSeq": int(row["wake_seq"] or 0),
        }

    def read_meta(self, swarm_id: str) -> dict[str, Any] | None:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return None
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return None
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM swarms WHERE id = ?", (sid,)).fetchone()
            if row is None:
                return None
            return self._build_meta_dict(conn, row)

    def upsert_meta(
        self,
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
    ) -> dict[str, Any]:
        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()
        ws_input = workspace if workspace is not None else workspace_path
        primary_input = primary_conversation_id if primary_conversation_id is not None else conversation_id

        with self._write_tx() as conn:
            row = self._ensure_swarm_row(conn, sid, title=title)
            cur_title = str(row["title"] or "")
            cur_ws = row["workspace"]
            cur_goal = str(row["goal"] or "")
            cur_mission = str(row["mission"] or "")
            cur_proj = row["project_id"]
            cur_prim = row["primary_conversation_id"]
            cur_coord = row["coordinator_conversation_id"]
            cur_life = str(row["lifecycle"] or "active")
            cur_wseq = int(row["wake_seq"] or 0)

            if ws_input is not None and str(ws_input).strip():
                norm_ws = safe_normalize_local_path(ws_input)
                if norm_ws:
                    cur_ws = norm_ws
                    if title is None and cur_title in ("", sid, "Default Swarm"):
                        cur_title = Path(norm_ws).name or sid
            if title is not None and str(title).strip():
                cur_title = str(title).strip()
            if goal is not None:
                cur_goal = str(goal)
            if mission is not None:
                cur_mission = str(mission)
            if project_id is not None and str(project_id).strip():
                cur_proj = str(project_id).strip()
            if lifecycle is not None and lifecycle in _VALID_LIFECYCLES:
                cur_life = lifecycle
            elif archived is not None:
                cur_life = "archived" if archived else "active"
            if wake_seq is not None:
                cur_wseq = max(cur_wseq, int(wake_seq))

            conv_active = 1 if cur_life == "active" else 0

            if primary_input is not None and str(primary_input).strip():
                pcid = str(primary_input).strip()
                if cur_prim and cur_prim != pcid:
                    conn.execute(
                        "UPDATE conversations SET active = 0 WHERE conv_id = ? AND swarm_id = ? AND role = 'primary'",
                        (cur_prim, sid),
                    )
                cur_prim = pcid
                conn.execute(
                    """
                    INSERT INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at)
                    VALUES (?, ?, 'primary', 'primary', ?, ?)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        swarm_id=excluded.swarm_id, member_name=excluded.member_name,
                        role=excluded.role, active=excluded.active, bound_at=excluded.bound_at
                    """,
                    (pcid, sid, conv_active, ts),
                )

            if coordinator_conversation_id is not None and str(coordinator_conversation_id).strip():
                ccid = str(coordinator_conversation_id).strip()
                if cur_coord and cur_coord != ccid:
                    conn.execute(
                        "UPDATE conversations SET active = 0 WHERE conv_id = ? AND swarm_id = ? AND role = 'coordinator'",
                        (cur_coord, sid),
                    )
                cur_coord = ccid
                conn.execute(
                    """
                    INSERT INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at)
                    VALUES (?, ?, 'coordinator', 'coordinator', ?, ?)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        swarm_id=excluded.swarm_id, member_name=excluded.member_name,
                        role=excluded.role, active=excluded.active, bound_at=excluded.bound_at
                    """,
                    (ccid, sid, conv_active, ts),
                )

            for extra_cid in extra_conversation_ids or []:
                ec = str(extra_cid or "").strip()
                if ec:
                    conn.execute(
                        """
                        INSERT INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at)
                        VALUES (?, ?, '', '', ?, ?)
                        ON CONFLICT(conv_id) DO UPDATE SET
                            swarm_id=excluded.swarm_id, active=excluded.active, bound_at=excluded.bound_at
                        """,
                        (ec, sid, conv_active, ts),
                    )

            if archived is not None or lifecycle is not None:
                if cur_life in ("closed", "archived"):
                    conn.execute("UPDATE conversations SET active = 0 WHERE swarm_id = ?", (sid,))
                elif cur_life == "active":
                    conn.execute(
                        """
                        UPDATE conversations SET active = 1
                        WHERE swarm_id = ? AND (
                            member_name = '' OR NOT EXISTS (
                                SELECT 1 FROM members m
                                WHERE m.swarm_id = conversations.swarm_id
                                  AND LOWER(m.name) = LOWER(conversations.member_name)
                                  AND m.killed = 1
                            )
                        )
                        """,
                        (sid,),
                    )

            conn.execute(
                """
                UPDATE swarms SET
                    title = ?, goal = ?, mission = ?, workspace = ?, project_id = ?,
                    primary_conversation_id = ?, coordinator_conversation_id = ?,
                    lifecycle = ?, wake_seq = ?, revision = revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (cur_title, cur_goal, cur_mission, cur_ws, cur_proj, cur_prim, cur_coord, cur_life, cur_wseq, ts, sid),
            )
            updated = conn.execute("SELECT * FROM swarms WHERE id = ?", (sid,)).fetchone()
            assert updated is not None
            return self._build_meta_dict(conn, updated)

    def resolve_swarm_for_conversation(self, conversation_id: str | None, *, include_closed: bool = False) -> str | None:
        """O(1) SQLite lookup for swarm bound to `conversation_id` (active first, closed fallback when `include_closed`)."""
        clean_conv = str(conversation_id or "").strip()
        if not clean_conv or not self._has_db_or_legacy():
            return None
        self.migrate_all_legacy_swarms()
        if not self.db_path.is_file():
            return None
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT c.swarm_id
                FROM conversations c
                JOIN swarms s ON s.id = c.swarm_id
                WHERE c.conv_id = ? AND c.active = 1 AND s.lifecycle = 'active'
                LIMIT 1
                """,
                (clean_conv,),
            ).fetchone()
            if row is not None:
                return str(row["swarm_id"])
            # Fallback: exact primary/coordinator/swarm-id match on active swarms
            conv_sid = sanitize_swarm_id(clean_conv)
            row2 = conn.execute(
                """
                SELECT id FROM swarms
                WHERE lifecycle = 'active' AND (
                    primary_conversation_id = ?
                    OR coordinator_conversation_id = ?
                    OR (? != '' AND id = ?)
                )
                ORDER BY
                    CASE
                        WHEN primary_conversation_id = ? THEN 3
                        WHEN coordinator_conversation_id = ? THEN 2
                        ELSE 1
                    END DESC,
                    updated_at DESC
                LIMIT 1
                """,
                (clean_conv, clean_conv, conv_sid, conv_sid, clean_conv, clean_conv),
            ).fetchone()
            if row2 is not None:
                return str(row2["id"])
            if not include_closed:
                return None
            row_c1 = conn.execute(
                """
                SELECT c.swarm_id
                FROM conversations c
                JOIN swarms s ON s.id = c.swarm_id
                WHERE c.conv_id = ? AND c.active = 1
                ORDER BY s.updated_at DESC
                LIMIT 1
                """,
                (clean_conv,),
            ).fetchone()
            if row_c1 is not None:
                return str(row_c1["swarm_id"])
            row_c2 = conn.execute(
                """
                SELECT id FROM swarms
                WHERE primary_conversation_id = ?
                    OR coordinator_conversation_id = ?
                    OR (? != '' AND id = ?)
                ORDER BY
                    CASE
                        WHEN primary_conversation_id = ? THEN 3
                        WHEN coordinator_conversation_id = ? THEN 2
                        ELSE 1
                    END DESC,
                    updated_at DESC
                LIMIT 1
                """,
                (clean_conv, clean_conv, conv_sid, conv_sid, clean_conv, clean_conv),
            ).fetchone()
            return str(row_c2["id"]) if row_c2 is not None else None

    def list_swarm_metas(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        if not self._has_db_or_legacy():
            return []
        self.migrate_all_legacy_swarms()
        if not self.db_path.is_file():
            return []
        with self._read_conn() as conn:
            if include_archived:
                rows = conn.execute("SELECT * FROM swarms ORDER BY updated_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM swarms WHERE lifecycle = 'active' ORDER BY updated_at DESC"
                ).fetchall()
            return [self._build_meta_dict(conn, r) for r in rows]

    def allocate_wake_seq(self, swarm_id: str) -> int:
        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()
        with self._write_tx() as conn:
            self._ensure_swarm_row(conn, sid)
            conn.execute(
                "UPDATE swarms SET wake_seq = wake_seq + 1, updated_at = ? WHERE id = ?",
                (ts, sid),
            )
            row = conn.execute("SELECT wake_seq FROM swarms WHERE id = ?", (sid,)).fetchone()
            return int(row["wake_seq"]) if row else 1

    def persist_wake_seq(self, swarm_id: str, min_wake_seq: int) -> int:
        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        target = max(0, int(min_wake_seq or 0))
        ts = models.now_iso()
        with self._write_tx() as conn:
            row = self._ensure_swarm_row(conn, sid)
            cur = int(row["wake_seq"] or 0)
            if target <= cur:
                return cur
            conn.execute(
                "UPDATE swarms SET wake_seq = ?, updated_at = ? WHERE id = ?",
                (target, ts, sid),
            )
            return target

    # -----------------------------------------------------------------------
    # Members, Capability Tokens, Atomic Kill & Close
    # -----------------------------------------------------------------------

    def get_member(self, swarm_id: str, name: str) -> dict[str, Any] | None:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return None
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return None
        with self._read_conn() as conn:
            row = _find_member_row_ci(conn, sid, name)
            return _row_to_member_dict(row) if row is not None else None

    def is_member_killed(self, swarm_id: str, name: str) -> bool:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return False
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return False
        with self._read_conn() as conn:
            row = _find_member_row_ci(conn, sid, name)
            if row is None:
                return False
            return bool(row["killed"]) or str(row["state"] or "").lower() == models.MemberState.KILLED.value

    def upsert_member(
        self,
        swarm_id: str,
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
    ) -> dict[str, Any]:
        sid = sanitize_swarm_id(swarm_id) or "default"
        key = str(name or "").strip() or "worker"
        self.maybe_migrate_legacy_swarm(sid)

        if killed is True or (str(state or "").strip().lower() == models.MemberState.KILLED.value and killed is not False):
            # Delegate kill transition through the atomic kill invariant.
            # Keep claims rows intact here only for legacy callers (e.g. runtime._kill_single_worker) that
            # immediately call release_scope(holder=name) to collect releasedScopes; list_claims/claim_scope
            # already treat killed-holder claims as expired, and kill_member() deletes them atomically.
            res = self.kill_member(sid, key, role=role, runtime=runtime, release_claims=False)
            return res["member"]

        ts = models.now_iso()
        with self._write_tx() as conn:
            srow = self._ensure_swarm_row(conn, sid)
            lifecycle = str(srow["lifecycle"] or "active")
            prev = _find_member_row_ci(conn, sid, key)
            if prev is not None:
                key = str(prev["name"])
            prev_killed = bool(prev["killed"]) if prev is not None else False
            if prev_killed and killed is not False:
                # Killed is sticky unless explicitly overridden with killed=False
                return _row_to_member_dict(prev)  # type: ignore[arg-type]

            eff_runtime = str(runtime or (prev["runtime"] if prev else "hermes") or "hermes").strip().lower() or "hermes"
            eff_role = models.normalize_member_role(role or (prev["role"] if prev else None), runtime=eff_runtime)
            prev_chs = _jloads(prev["channels_json"], None) if (prev and prev["channels_json"] is not None) else None
            eff_channels = channels if channels is not None else prev_chs
            if eff_role in _ALL_CHANNEL_ROLES:
                eff_channels = ["*"]
            elif eff_channels is not None:
                deduped: list[str] = []
                for c in eff_channels:
                    nc = "*" if str(c).strip() == "*" else models.normalize_channel_name(str(c))
                    if nc not in deduped:
                        deduped.append(nc)
                eff_channels = deduped or None

            eff_state = state or (str(prev["state"]) if prev else models.MemberState.WAITING.value)
            eff_tier = int(tier) if (prev is None or prev["tier"] is None) else int(tier or prev["tier"])
            eff_assign = (assignment[:280] if assignment is not None else (str(prev["assignment"]) if prev else ""))
            eff_parent = parent if parent is not None else (prev["parent"] if prev else None)
            eff_ptask = parent_task_id if parent_task_id is not None else (prev["parent_task_id"] if prev else None)
            eff_tid = task_id if task_id is not None else (prev["task_id"] if prev else None)
            eff_ctx = context_id if context_id is not None else (prev["context_id"] if prev else None)
            eff_sess = session_id if session_id is not None else (prev["session_id"] if prev else None)
            eff_cid = str(conversation_id).strip() if conversation_id is not None and str(conversation_id).strip() else (prev["conversation_id"] if prev else None)
            eff_model = model if model is not None else (prev["model"] if prev else None)
            eff_prov = provider if provider is not None else (prev["provider"] if prev else None)
            eff_wd = safe_normalize_local_path(workdir) if workdir is not None else (prev["workdir"] if prev else None)
            eff_wtp = safe_normalize_local_path(worktree_path) if worktree_path is not None else (prev["worktree_path"] if prev else None)
            eff_wtb = worktree_branch if worktree_branch is not None else (prev["worktree_branch"] if prev else None)
            eff_wsince = wait_since if wait_since is not None else (prev["wait_since"] if prev else None)
            eff_wid = prev["waiter_id"] if prev else None
            eff_wexp = prev["wait_expires_at"] if prev else None
            eff_lr = int(prev["last_read_seq"]) if prev else 0
            eff_lp = int(prev["last_post_seq"]) if prev else 0
            eff_cap = prev["capability_hmac"] if prev else None
            eff_subs = prev["subagents_json"] if prev else "[]"

            conn.execute(
                """
                INSERT INTO members (
                    swarm_id, name, role, tier, runtime, state, killed, assignment,
                    model, provider, session_id, workdir, worktree_path, worktree_branch,
                    channels_json, last_read_seq, last_post_seq, capability_hmac,
                    parent, parent_task_id, task_id, context_id, conversation_id,
                    wait_since, waiter_id, wait_expires_at, subagents_json, last_heartbeat_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(swarm_id, name) DO UPDATE SET
                    role=excluded.role, tier=excluded.tier, runtime=excluded.runtime,
                    state=excluded.state, killed=0, assignment=excluded.assignment,
                    model=excluded.model, provider=excluded.provider, session_id=excluded.session_id,
                    workdir=excluded.workdir, worktree_path=excluded.worktree_path,
                    worktree_branch=excluded.worktree_branch, channels_json=excluded.channels_json,
                    parent=excluded.parent, parent_task_id=excluded.parent_task_id,
                    task_id=excluded.task_id, context_id=excluded.context_id,
                    conversation_id=excluded.conversation_id, wait_since=excluded.wait_since,
                    last_heartbeat_at=excluded.last_heartbeat_at, updated_at=excluded.updated_at
                """,
                (
                    sid, key, eff_role, eff_tier, eff_runtime, eff_state, eff_assign,
                    eff_model, eff_prov, eff_sess, eff_wd or None, eff_wtp or None, eff_wtb,
                    _jdumps(eff_channels) if eff_channels is not None else None,
                    eff_lr, eff_lp, eff_cap,
                    eff_parent, eff_ptask, eff_tid, eff_ctx, eff_cid,
                    eff_wsince, eff_wid, eff_wexp, eff_subs, ts, ts,
                ),
            )

            # Sync conversations table cleanly
            if eff_cid:
                if prev is not None and prev["conversation_id"] and prev["conversation_id"] != eff_cid:
                    conn.execute(
                        "UPDATE conversations SET active = 0 WHERE conv_id = ? AND swarm_id = ?",
                        (prev["conversation_id"], sid),
                    )
                conn.execute(
                    """
                    INSERT INTO conversations (conv_id, swarm_id, member_name, role, active, bound_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        swarm_id=excluded.swarm_id, member_name=excluded.member_name,
                        role=excluded.role, active=excluded.active, bound_at=excluded.bound_at
                    """,
                    (eff_cid, sid, key, eff_role, 1 if lifecycle == "active" else 0, ts),
                )

            # Sync channel subscriber lists for explicit member channels
            if channels is not None and eff_channels and eff_channels != ["*"]:
                ch_map = _jloads(srow["channels_json"], {})
                changed_ch = False
                for ch in eff_channels:
                    crec = ch_map.get(ch)
                    if not isinstance(crec, dict):
                        crec = models.new_channel_record(ch)
                        ch_map[ch] = crec
                        changed_ch = True
                    subs = crec.setdefault("subscribers", [])
                    if key not in subs:
                        subs.append(key)
                        changed_ch = True
                if changed_ch:
                    conn.execute("UPDATE swarms SET channels_json = ? WHERE id = ?", (_jdumps(ch_map), sid))

            self._bump_revision(conn, sid, ts)
            out_row = conn.execute("SELECT * FROM members WHERE swarm_id = ? AND name = ?", (sid, key)).fetchone()
            assert out_row is not None
            return _row_to_member_dict(out_row)

    def kill_member(
        self,
        swarm_id: str,
        name: str,
        *,
        role: str | None = None,
        runtime: str | None = None,
        release_claims: bool = True,
    ) -> dict[str, Any]:
        """Atomic irreversible kill tx: killed=1, deactivate convs, drop pending/leased deliveries, delete claims, bump rev, wake waiters."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        key = str(name or "").strip().lstrip("@") or "worker"
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()

        with self._write_tx() as conn:
            self._ensure_swarm_row(conn, sid)
            prev = _find_member_row_ci(conn, sid, key)
            if prev is not None:
                key = str(prev["name"])
                eff_rt = str(runtime or prev["runtime"] or "hermes").strip().lower()
                eff_role = models.normalize_member_role(role or prev["role"], runtime=eff_rt)
                prev_cid = prev["conversation_id"]
                conn.execute(
                    """
                    UPDATE members SET
                        role = ?, runtime = ?, state = 'killed', killed = 1,
                        wait_since = NULL, waiter_id = NULL, wait_expires_at = NULL,
                        capability_hmac = NULL, last_heartbeat_at = ?, updated_at = ?
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (eff_role, eff_rt, ts, ts, sid, key),
                )
            else:
                eff_rt = str(runtime or ("antigravity" if key.lower() == "coordinator" else "hermes")).strip().lower()
                eff_role = models.normalize_member_role(
                    role or (models.Role.COORDINATOR.value if key.lower() == "coordinator" else models.Role.WORKER.value),
                    runtime=eff_rt,
                )
                prev_cid = None
                conn.execute(
                    """
                    INSERT INTO members (
                        swarm_id, name, role, tier, runtime, state, killed, assignment,
                        channels_json, last_read_seq, last_post_seq, capability_hmac,
                        subagents_json, last_heartbeat_at, updated_at
                    ) VALUES (?, ?, ?, 2, ?, 'killed', 1, '', NULL, 0, 0, NULL, '[]', ?, ?)
                    """,
                    (sid, key, eff_role, eff_rt, ts, ts),
                )

            # Deactivate conversations owned by this member
            conn.execute(
                "UPDATE conversations SET active = 0 WHERE swarm_id = ? AND LOWER(member_name) = LOWER(?)",
                (sid, key),
            )
            if prev_cid:
                conn.execute(
                    "UPDATE conversations SET active = 0 WHERE swarm_id = ? AND conv_id = ?",
                    (sid, prev_cid),
                )
            if key.lower() == models.Role.COORDINATOR.value or eff_role == models.Role.COORDINATOR.value:
                conn.execute(
                    "UPDATE conversations SET active = 0 WHERE swarm_id = ? AND role = 'coordinator'",
                    (sid,),
                )
                conn.execute(
                    "UPDATE swarms SET coordinator_conversation_id = NULL WHERE id = ?",
                    (sid,),
                )

            # Drop all pending & leased deliveries for this killed member
            dropped = conn.execute(
                """
                UPDATE deliveries SET state = 'dropped', lease_owner = NULL, lease_expires_at = NULL
                WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND state IN ('pending', 'leased')
                """,
                (sid, key),
            ).rowcount

            # Release all claims held by this member
            claim_rows = conn.execute(
                "SELECT scope FROM claims WHERE swarm_id = ? AND LOWER(holder) = LOWER(?)",
                (sid, key),
            ).fetchall()
            released_scopes = [str(r["scope"]) for r in claim_rows]
            if release_claims:
                conn.execute(
                    "DELETE FROM claims WHERE swarm_id = ? AND LOWER(holder) = LOWER(?)",
                    (sid, key),
                )

            rev = self._bump_revision(conn, sid, ts)
            out_row = conn.execute("SELECT * FROM members WHERE swarm_id = ? AND name = ?", (sid, key)).fetchone()
            assert out_row is not None
            member_dict = _row_to_member_dict(out_row)

        self.notifier.notify(sid, recipients={key}, reason="killed")
        return {
            "swarmId": sid,
            "killed": True,
            "member": member_dict,
            "droppedDeliveries": int(dropped or 0),
            "releasedScopes": released_scopes,
            "revision": rev,
        }

    def close_swarm(self, swarm_id: str) -> dict[str, Any]:
        """Atomic irreversible close tx: lifecycle='closed', deactivate convs, drop deliveries, delete claims, mark non-killed done, wake waiters."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()

        with self._write_tx() as conn:
            srow = self._ensure_swarm_row(conn, sid)
            conn.execute(
                """
                UPDATE swarms SET lifecycle = 'closed', epoch = epoch + 1, revision = revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (ts, sid),
            )
            conn.execute("UPDATE conversations SET active = 0 WHERE swarm_id = ?", (sid,))
            dropped = conn.execute(
                """
                UPDATE deliveries SET state = 'dropped', lease_owner = NULL, lease_expires_at = NULL
                WHERE swarm_id = ? AND state IN ('pending', 'leased')
                """,
                (sid,),
            ).rowcount
            conn.execute("DELETE FROM claims WHERE swarm_id = ?", (sid,))

            # Ensure coordinator member exists as done if absent
            coord_row = _find_member_row_ci(conn, sid, models.Role.COORDINATOR.value)
            if coord_row is None:
                conn.execute(
                    """
                    INSERT INTO members (
                        swarm_id, name, role, tier, runtime, state, killed, assignment,
                        channels_json, conversation_id, subagents_json, last_heartbeat_at, updated_at
                    ) VALUES (?, 'coordinator', 'coordinator', 2, 'antigravity', 'done', 0, '', '["*"]', ?, '[]', ?, ?)
                    """,
                    (sid, srow["coordinator_conversation_id"], ts, ts),
                )
            conn.execute(
                """
                UPDATE members SET
                    wait_since = NULL, waiter_id = NULL, wait_expires_at = NULL,
                    state = CASE WHEN killed = 1 THEN 'killed' ELSE 'done' END,
                    updated_at = ?
                WHERE swarm_id = ?
                """,
                (ts, sid),
            )
            mem_rows = conn.execute("SELECT name FROM members WHERE swarm_id = ? ORDER BY name ASC", (sid,)).fetchall()
            closed_names = [str(r["name"]) for r in mem_rows]
            updated_srow = conn.execute("SELECT * FROM swarms WHERE id = ?", (sid,)).fetchone()
            assert updated_srow is not None
            meta_out = self._build_meta_dict(conn, updated_srow)

        self.notifier.notify(sid, recipients=None, reason="swarm_closed")
        return {
            "swarmId": sid,
            "closed": True,
            "archived": True,
            "droppedDeliveries": int(dropped or 0),
            "membersClosed": closed_names,
            "meta": meta_out,
        }

    # -----------------------------------------------------------------------
    # Per-Member Scoped Capability Tokens (HMAC-SHA256 + DB Revocation)
    # -----------------------------------------------------------------------

    def mint_member_capability_token(
        self,
        swarm_id: str,
        member_name: str,
        role: str,
        signing_key: str,
    ) -> str:
        """Mint a scoped capability token `(swarm_id, member_name, role)` bound to `members.capability_hmac`."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        clean_name = str(member_name or "").strip().lstrip("@")
        if not clean_name:
            raise ValueError("member_name is required to mint a capability token.")
        if not signing_key:
            raise ValueError("signing_key is required.")
        self.maybe_migrate_legacy_swarm(sid)
        clean_role = models.normalize_member_role(role, default=models.Role.WORKER.value)
        nonce = secrets.token_urlsafe(18)
        payload_bytes = _jdumps({"s": sid, "m": clean_name, "r": clean_role, "n": nonce}).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
        sig = hmac.new(signing_key.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        token = f"cap_v1.{payload_b64}.{sig}"
        tok_digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        ts = models.now_iso()

        with self._write_tx() as conn:
            self._ensure_swarm_row(conn, sid)
            row = _find_member_row_ci(conn, sid, clean_name)
            if row is not None:
                if bool(row["killed"]) or str(row["state"] or "").lower() == "killed":
                    raise PermissionError(f"Cannot mint capability token for killed member '{clean_name}'.")
                conn.execute(
                    "UPDATE members SET capability_hmac = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                    (tok_digest, ts, sid, str(row["name"])),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO members (
                        swarm_id, name, role, tier, runtime, state, killed, assignment,
                        capability_hmac, subagents_json, last_heartbeat_at, updated_at
                    ) VALUES (?, ?, ?, 2, 'hermes', 'waiting', 0, '', ?, '[]', ?, ?)
                    """,
                    (sid, clean_name, clean_role, tok_digest, ts, ts),
                )
            self._bump_revision(conn, sid, ts)
        return token

    def verify_member_capability_token(self, token: str, signing_key: str) -> dict[str, Any] | None:
        """Verify scoped capability token. Returns identity dict (including `killed=True` for 403 enforcement) or `None` if invalid."""
        raw = str(token or "").strip()
        if not raw.startswith("cap_v1.") or not signing_key:
            return None
        parts = raw.split(".")
        if len(parts) != 3:
            return None
        _, payload_b64, supplied_sig = parts
        expected_sig = hmac.new(signing_key.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied_sig, expected_sig):
            return None
        try:
            pad = "=" * ((4 - len(payload_b64) % 4) % 4)
            data = json.loads(base64.urlsafe_b64decode((payload_b64 + pad).encode("ascii")).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            sid = sanitize_swarm_id(str(data.get("s") or ""))
            member_name = str(data.get("m") or "").strip()
            role = str(data.get("r") or models.Role.WORKER.value).strip()
            if not sid or not member_name:
                return None
        except Exception:
            return None

        tok_digest = hashlib.sha256(raw.encode("ascii")).hexdigest()
        if not self.db_path.is_file():
            return None
        with self._read_conn() as conn:
            srow = conn.execute("SELECT lifecycle FROM swarms WHERE id = ?", (sid,)).fetchone()
            lifecycle = str(srow["lifecycle"]) if srow else "active"
            mrow = _find_member_row_ci(conn, sid, member_name)
            if mrow is None:
                return None
            is_killed = bool(mrow["killed"]) or str(mrow["state"] or "").lower() == models.MemberState.KILLED.value
            if is_killed:
                # Valid HMAC for a killed member -> return killed=True so HTTP enforces uniform 403!
                return {
                    "swarm_id": sid,
                    "member_name": str(mrow["name"]),
                    "role": str(mrow["role"] or role),
                    "killed": True,
                    "lifecycle": lifecycle,
                }
            stored_hmac = str(mrow["capability_hmac"] or "")
            if not stored_hmac or not hmac.compare_digest(stored_hmac, tok_digest):
                return None
            return {
                "swarm_id": sid,
                "member_name": str(mrow["name"]),
                "role": str(mrow["role"] or role),
                "killed": False,
                "lifecycle": lifecycle,
            }

    # -----------------------------------------------------------------------
    # Transactional Board Post & Outbox Deliveries
    # -----------------------------------------------------------------------

    def _insert_deliveries_for_post(
        self,
        conn: sqlite3.Connection,
        *,
        swarm_id: str,
        lifecycle: str,
        msg: dict[str, Any],
        channels_map: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Atomically insert transactional `deliveries` rows for a newly posted message inside the caller's tx."""
        if lifecycle != "active" or isinstance(msg.get("control"), dict):
            return []
        sender_role = str(msg.get("senderRole") or "").strip().lower()
        sender_tier = int(msg.get("senderTier") or 2)
        if sender_role == models.Role.SUBAGENT.value or sender_tier == 3:
            return []

        seq = int(msg.get("seq") or 0)
        sender_low = str(msg.get("sender") or "").strip().lower()
        raw_mentions = [str(x).strip().lstrip("@").lower() for x in (msg.get("mentions") or []) if str(x).strip()]
        has_all = "all" in raw_mentions
        chan_mentions = [models.normalize_channel_name(c) for c in (msg.get("channelMentions") or [])]
        active_chan_mentions = [
            ch for ch in chan_mentions
            if ch != models.DEFAULT_CHANNEL and not (isinstance(channels_map.get(ch), dict) and channels_map[ch].get("archived"))
        ]

        member_rows = conn.execute("SELECT * FROM members WHERE swarm_id = ?", (swarm_id,)).fetchall()
        members_by_low: dict[str, sqlite3.Row] = {str(r["name"]).lower(): r for r in member_rows}
        ts = str(msg.get("createdAt") or models.now_iso())
        payload_str = _jdumps({
            "seq": seq,
            "id": msg.get("id"),
            "sender": msg.get("sender"),
            "senderRole": msg.get("senderRole"),
            "channel": msg.get("channel"),
            "type": msg.get("type"),
            "kind": msg.get("kind") or msg.get("type"),
            "summary": msg.get("summary"),
            "details": msg.get("details"),
            "files": list(msg.get("files") or []),
            "createdAt": ts,
        })

        inserted: list[dict[str, Any]] = []
        notified_low: set[str] = set()

        def _insert_one(recip_name: str, kind: str, cause: str) -> None:
            rlow = recip_name.lower()
            if not rlow or rlow == sender_low or rlow in notified_low:
                return
            mrow = members_by_low.get(rlow)
            if mrow is not None and (bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed"):
                return
            notified_low.add(rlow)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO deliveries (
                    swarm_id, recipient, event_seq, kind, cause, payload_json, state, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (swarm_id, recip_name, seq, kind, cause, payload_str, ts),
            )
            if cur.rowcount and cur.lastrowid:
                inserted.append({
                    "deliveryId": int(cur.lastrowid),
                    "swarmId": swarm_id,
                    "recipient": recip_name,
                    "eventSeq": seq,
                    "kind": kind,
                    "cause": cause,
                })

        needs_ide_relay = False
        now_utc = datetime.now(timezone.utc)

        # 1) All live registered members (BOTH Hermes workers AND Antigravity IDE specialists AND coordinator/primary)
        for mrow in member_rows:
            if bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed":
                continue
            mname = str(mrow["name"])
            mlow = mname.lower()
            if mlow == sender_low:
                continue
            mrole = str(mrow["role"] or "").strip().lower()
            if mrole == models.Role.SUBAGENT.value:
                continue
            is_observer = mrole in _OBSERVER_ROLES or bool(_OBSERVER_NAME_RE.match(mname))
            is_ide_specialist = (
                str(mrow["runtime"] or "").strip().lower() == "antigravity"
                and mrole not in (models.Role.COORDINATOR.value, models.Role.PRIMARY.value)
                and mlow not in (models.Role.COORDINATOR.value, models.Role.PRIMARY.value)
                and not is_observer
            )

            # Direct @name or sharded prefix (<prefix>-<digits>)
            direct_hit = mlow in raw_mentions
            if not direct_hit and "-" in mlow:
                prefix, suffix = mlow.rsplit("-", 1)
                if suffix.isdigit() and prefix in raw_mentions:
                    direct_hit = True
            if direct_hit:
                _insert_one(mname, "mention", "direct_mention")
                if is_ide_specialist and not models.is_member_actively_waiting(mrow["waiter_id"], mrow["wait_expires_at"], now_dt=now_utc):
                    needs_ide_relay = True
                continue

            # @all wakes non-observer live members
            if has_all and not is_observer and mrole not in (models.Role.PRIMARY.value,):
                _insert_one(mname, "mention", "all_mention")
                if is_ide_specialist and not models.is_member_actively_waiting(mrow["waiter_id"], mrow["wait_expires_at"], now_dt=now_utc):
                    needs_ide_relay = True
                continue

            # @#channel wakes subscribed live members
            if active_chan_mentions:
                stored_chs = _jloads(mrow["channels_json"], None) if mrow["channels_json"] is not None else None
                eff_chs = effective_member_channels(mrole, stored_chs, mname)
                if "*" in eff_chs or any(ch in eff_chs for ch in active_chan_mentions):
                    _insert_one(mname, "channel_mention", "channel_mention")
                    if is_ide_specialist and not models.is_member_actively_waiting(mrow["waiter_id"], mrow["wait_expires_at"], now_dt=now_utc):
                        needs_ide_relay = True

        # 2) Implicit coordinator/primary lifecycle wake rules (even if coordinator/primary row wasn't created yet)
        summary_raw = str(msg.get("summary") or "").strip()
        raw_kind = str(msg.get("kind") or msg.get("type") or "").strip().lower()
        mtype = models.normalize_message_type(msg.get("type") or raw_kind)
        if sender_role == models.Role.COORDINATOR.value or sender_low == models.Role.COORDINATOR.value:
            if mtype == models.MessageType.ESCALATION.value or raw_kind == "escalation" or models.Role.PRIMARY.value in raw_mentions:
                _insert_one(models.Role.PRIMARY.value, "primary_wake", raw_kind or "escalation")
        elif sender_role == models.Role.PRIMARY.value or sender_low == models.Role.PRIMARY.value:
            if models.Role.COORDINATOR.value in raw_mentions:
                _insert_one(models.Role.COORDINATOR.value, "coordinator_wake", "primary_mention")
            elif needs_ide_relay:
                _insert_one(models.Role.COORDINATOR.value, "coordinator_wake", "ide_member_relay")
        else:
            if (
                models.Role.COORDINATOR.value in raw_mentions
                or raw_kind in _COORDINATOR_WAKE_RAW_KINDS
                or mtype in _COORDINATOR_WAKE_TYPES
                or bool(_DONE_OR_STALL_RE.match(summary_raw))
            ):
                _insert_one(models.Role.COORDINATOR.value, "coordinator_wake", raw_kind or mtype)
            elif needs_ide_relay:
                _insert_one(models.Role.COORDINATOR.value, "coordinator_wake", "ide_member_relay")

        return inserted

    def post_message(
        self,
        *,
        swarm_id: str,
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
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Atomically append a message + insert transactional deliveries inside ONE `BEGIN IMMEDIATE` tx."""
        clean_summary = str(summary or "").strip()
        if not clean_summary:
            raise ValueError("Board message `summary` must be non-empty.")

        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        clean_sender = str(sender or "worker").strip() or "worker"
        sender_low = clean_sender.lower()

        if sender_role:
            resolved_role = models.normalize_member_role(sender_role, runtime=None, default=models.Role.WORKER.value)
        elif sender_low == models.Role.PRIMARY.value:
            resolved_role = models.Role.PRIMARY.value
        elif sender_low == models.Role.COORDINATOR.value:
            resolved_role = models.Role.COORDINATOR.value
        else:
            resolved_role = models.Role.WORKER.value

        norm_ch = models.normalize_channel_name(channel)
        mentions = extract_mentions(clean_summary, explicit_to=to) if control is None else []
        chan_mentions = extract_channel_mentions(clean_summary, explicit_to=to) if control is None else []
        raw_kind = str(msg_type or "").strip().lower()
        norm_type = models.normalize_message_type(msg_type)
        if raw_kind == "approval_request" and norm_type == models.MessageType.POST.value:
            norm_type = models.MessageType.QUESTION.value
        elif raw_kind == "handoff_ready" and norm_type == models.MessageType.POST.value:
            norm_type = models.MessageType.HANDOFF.value

        clean_details = str(details or "").strip()
        body_text = f"{clean_summary}\n\n{clean_details}" if (clean_summary and clean_details and clean_details != clean_summary) else (clean_details or clean_summary)
        clean_files = [str(f).strip() for f in (files or []) if str(f).strip()]
        clean_refs = list(refs or [])
        ts = models.now_iso()

        with self._write_tx() as conn:
            srow = self._ensure_swarm_row(conn, sid)
            lifecycle = str(srow["lifecycle"] or "active")
            channels_map = _jloads(srow["channels_json"], {})
            if models.DEFAULT_CHANNEL not in channels_map:
                channels_map[models.DEFAULT_CHANNEL] = models.new_channel_record(models.DEFAULT_CHANNEL, description="Primary swarm channel")

            existing_ch = channels_map.get(norm_ch)
            if isinstance(existing_ch, dict) and existing_ch.get("archived"):
                raise ValueError(f"Channel '{channel_display_name(norm_ch)}' is archived.")
            if norm_ch != models.DEFAULT_CHANNEL and norm_ch not in channels_map:
                raise ValueError(
                    f"Channel '#{channel_display_name(norm_ch)}' does not exist. Create it first with channel_action(op='create')."
                )

            sender_row = _find_member_row_ci(conn, sid, clean_sender)
            if sender_row is not None:
                if (bool(sender_row["killed"]) or str(sender_row["state"] or "").lower() == "killed") and control is None:
                    raise PermissionError(f"Member '{clean_sender}' is killed and cannot post to the board.")
                resolved_role = models.normalize_member_role(
                    sender_role or sender_row["role"],
                    runtime=sender_row["runtime"],
                    default=resolved_role,
                )

            if resolved_role == models.Role.PRIMARY.value:
                sender_tier = 1
            elif resolved_role == models.Role.SUBAGENT.value:
                sender_tier = 3
            else:
                sender_tier = 2

            max_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS mseq FROM messages WHERE swarm_id = ?", (sid,)).fetchone()
            max_existing = int(max_row["mseq"]) if max_row else 0
            seq = max(int(srow["next_seq"] or 1), max_existing + 1)

            rep_seq: int | None = None
            rep_raw: str | None = None
            if reply_to is not None:
                if isinstance(reply_to, int) or (isinstance(reply_to, str) and reply_to.strip().isdigit()):
                    rep_seq = int(str(reply_to).strip())
                else:
                    rep_raw = str(reply_to)

            msg_id = models.new_id("bmsg-")
            kind_stored = raw_kind if raw_kind else norm_type
            conn.execute(
                """
                INSERT INTO messages (
                    swarm_id, seq, msg_id, sender, sender_role, sender_tier, channel,
                    kind, msg_type, summary, details, body, files_json, refs_json,
                    mentions_json, channel_mentions_json, reply_to_seq, reply_to_raw,
                    thread_id, task_id, context_id, status, read_by_json, control_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', '[]', ?, ?)
                """,
                (
                    sid, seq, msg_id, clean_sender, resolved_role, sender_tier, norm_ch,
                    kind_stored, norm_type, clean_summary, clean_details, body_text,
                    _jdumps(clean_files), _jdumps(clean_refs),
                    _jdumps(mentions), _jdumps(chan_mentions),
                    rep_seq, rep_raw, thread_id, task_id, context_id,
                    _jdumps(dict(control)) if control is not None else None,
                    ts,
                ),
            )

            # Update sender's last_post_seq & contiguous last_read_seq
            if sender_row is not None:
                skey = str(sender_row["name"])
                prev_lr = int(sender_row["last_read_seq"] or 0)
                stored_chs = _jloads(sender_row["channels_json"], None) if sender_row["channels_json"] is not None else None
                eff_chs = effective_member_channels(resolved_role, stored_chs, skey)
                earlier_rows = conn.execute(
                    "SELECT * FROM messages WHERE swarm_id = ? AND seq > ? AND seq < ? AND control_json IS NULL ORDER BY seq ASC",
                    (sid, prev_lr, seq),
                ).fetchall()
                skey_low = skey.lower()
                has_earlier_unread = False
                for er in earlier_rows:
                    if str(er["sender"] or "").strip().lower() == skey_low:
                        continue
                    rb = [str(x).strip().lower() for x in _jloads(er["read_by_json"], [])]
                    if skey_low in rb:
                        continue
                    if sees_in(skey, eff_chs, _row_to_message_dict(er), channels_map):
                        has_earlier_unread = True
                        break
                new_lr = prev_lr if has_earlier_unread else max(prev_lr, seq)
                new_lp = max(int(sender_row["last_post_seq"] or 0), seq)
                conn.execute(
                    """
                    UPDATE members SET last_post_seq = ?, last_read_seq = ?, last_heartbeat_at = ?, updated_at = ?
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (new_lp, new_lr, ts, ts, sid, skey),
                )

            conn.execute(
                "UPDATE swarms SET next_seq = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                (seq + 1, ts, sid),
            )
            msg_row = conn.execute("SELECT * FROM messages WHERE swarm_id = ? AND seq = ?", (sid, seq)).fetchone()
            assert msg_row is not None
            created_msg = _row_to_message_dict(msg_row)
            deliveries = self._insert_deliveries_for_post(
                conn, swarm_id=sid, lifecycle=lifecycle, msg=created_msg, channels_map=channels_map,
            )

        if deliveries:
            self.notifier.notify(sid, recipients={d["recipient"] for d in deliveries}, reason="delivery")
        else:
            # Notify general waiters (e.g. mentions_only=False)
            self.notifier.notify(sid, recipients=None, reason="post")
        return created_msg, deliveries

    def record_lifecycle_delivery(
        self,
        swarm_id: str,
        recipient: str,
        kind: str,
        *,
        cause: str = "",
        payload: dict[str, Any] | None = None,
        event_seq: int = 0,
    ) -> dict[str, Any] | None:
        """Atomically insert a lifecycle delivery (`worker_done|worker_failed|worker_input_required|all_done|swarm_closed`).

        Enforces:
        - `all_done` NEVER emitted on cancel/kill!
        - Only emitted for `killed=0` members & `lifecycle='active'` swarms (except `swarm_closed`).
        """
        clean_kind = str(kind or "").strip().lower()
        clean_cause = str(cause or "").strip().lower()
        clean_recip = str(recipient or "").strip().lstrip("@")
        if not clean_recip or not clean_kind:
            return None
        if clean_kind == "all_done" and clean_cause in _CANCEL_KILL_CAUSES:
            return None

        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()

        with self._write_tx() as conn:
            srow = conn.execute("SELECT lifecycle FROM swarms WHERE id = ?", (sid,)).fetchone()
            if srow is None:
                return None
            lifecycle = str(srow["lifecycle"] or "active")
            if lifecycle != "active" and clean_kind != "swarm_closed":
                return None
            mrow = _find_member_row_ci(conn, sid, clean_recip)
            if mrow is not None:
                if bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed":
                    return None
                clean_recip = str(mrow["name"])

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO deliveries (
                    swarm_id, recipient, event_seq, kind, cause, payload_json, state, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (sid, clean_recip, int(event_seq or 0), clean_kind, clean_cause, _jdumps(payload or {}), ts),
            )
            if not cur.rowcount or not cur.lastrowid:
                return None
            self._bump_revision(conn, sid, ts)
            drow = conn.execute("SELECT * FROM deliveries WHERE delivery_id = ?", (int(cur.lastrowid),)).fetchone()
            assert drow is not None
            delivery = _row_to_delivery_dict(drow)

        self.notifier.notify(sid, recipients={clean_recip}, reason=clean_kind)
        return delivery

    # -----------------------------------------------------------------------
    # Transactional Deliveries Outbox: Claim / Lease / Ack / Release / Wait
    # -----------------------------------------------------------------------

    def claim_deliveries(
        self,
        swarm_id: str,
        recipient: str,
        *,
        lease_owner: str = "worker",
        lease_seconds: float = 30.0,
        limit: int = 50,
        ack: bool = False,
        since_delivery_id: int = 0,
    ) -> dict[str, Any]:
        """Atomically transition pending (or expired-lease) deliveries `pending -> leased` (or `-> acked`)."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        clean_recip = str(recipient or "").strip().lstrip("@")
        if not clean_recip:
            return {"swarmId": sid, "recipient": "", "reason": "ok", "deliveries": []}
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return {"swarmId": sid, "recipient": clean_recip, "reason": "ok", "deliveries": []}

        now_dt = datetime.now(timezone.utc)
        now_iso_s = now_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        exp_iso_s = (now_dt + timedelta(seconds=max(1.0, float(lease_seconds)))).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        clamped = max(1, min(200, int(limit)))

        with self._write_tx() as conn:
            srow = conn.execute("SELECT lifecycle FROM swarms WHERE id = ?", (sid,)).fetchone()
            if srow is None:
                return {"swarmId": sid, "recipient": clean_recip, "reason": "ok", "deliveries": []}
            lifecycle = str(srow["lifecycle"] or "active")
            if lifecycle != "active":
                return {"swarmId": sid, "recipient": clean_recip, "reason": "swarm_closed", "deliveries": []}
            mrow = _find_member_row_ci(conn, sid, clean_recip)
            if mrow is not None:
                if bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed":
                    return {"swarmId": sid, "recipient": str(mrow["name"]), "reason": "killed", "deliveries": []}
                clean_recip = str(mrow["name"])

            # Expire stale leases back to pending
            conn.execute(
                """
                UPDATE deliveries SET state = 'pending', lease_owner = NULL, lease_expires_at = NULL
                WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND state = 'leased'
                  AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
                """,
                (sid, clean_recip, now_iso_s),
            )

            rows = conn.execute(
                """
                SELECT * FROM deliveries
                WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND state = 'pending' AND delivery_id > ?
                ORDER BY delivery_id ASC
                LIMIT ?
                """,
                (sid, clean_recip, max(0, int(since_delivery_id or 0)), clamped),
            ).fetchall()
            if not rows:
                return {"swarmId": sid, "recipient": clean_recip, "reason": "ok", "deliveries": []}

            ids = [int(r["delivery_id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            if ack:
                conn.execute(
                    f"UPDATE deliveries SET state = 'acked', lease_owner = ?, lease_expires_at = NULL WHERE delivery_id IN ({placeholders})",
                    [lease_owner, *ids],
                )
            else:
                conn.execute(
                    f"UPDATE deliveries SET state = 'leased', lease_owner = ?, lease_expires_at = ? WHERE delivery_id IN ({placeholders})",
                    [lease_owner, exp_iso_s, *ids],
                )
            updated_rows = conn.execute(
                f"SELECT * FROM deliveries WHERE delivery_id IN ({placeholders}) ORDER BY delivery_id ASC",
                ids,
            ).fetchall()
            return {
                "swarmId": sid,
                "recipient": clean_recip,
                "reason": "delivery",
                "deliveries": [_row_to_delivery_dict(r) for r in updated_rows],
            }

    def ack_deliveries(
        self,
        swarm_id: str,
        recipient: str,
        delivery_ids: list[int],
        *,
        lease_owner: str | None = None,
    ) -> int:
        sid = sanitize_swarm_id(swarm_id) or "default"
        ids = [int(x) for x in delivery_ids if int(x) > 0]
        if not ids or not self.db_path.is_file():
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._write_tx() as conn:
            if lease_owner:
                cur = conn.execute(
                    f"""
                    UPDATE deliveries SET state = 'acked', lease_expires_at = NULL
                    WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND delivery_id IN ({placeholders})
                      AND state IN ('pending', 'leased') AND (lease_owner IS NULL OR lease_owner = ?)
                    """,
                    [sid, recipient.strip(), *ids, lease_owner],
                )
            else:
                cur = conn.execute(
                    f"""
                    UPDATE deliveries SET state = 'acked', lease_expires_at = NULL
                    WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND delivery_id IN ({placeholders})
                      AND state IN ('pending', 'leased')
                    """,
                    [sid, recipient.strip(), *ids],
                )
            return int(cur.rowcount or 0)

    def release_delivery_leases(
        self,
        swarm_id: str,
        recipient: str,
        delivery_ids: list[int],
    ) -> int:
        """Return leased deliveries back to `pending` on transient dispatch failure (zero loss)."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        ids = [int(x) for x in delivery_ids if int(x) > 0]
        if not ids or not self.db_path.is_file():
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._write_tx() as conn:
            cur = conn.execute(
                f"""
                UPDATE deliveries SET state = 'pending', lease_owner = NULL, lease_expires_at = NULL
                WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND delivery_id IN ({placeholders})
                  AND state = 'leased'
                """,
                [sid, recipient.strip(), *ids],
            )
            return int(cur.rowcount or 0)

    def list_pending_deliveries(
        self,
        swarm_id: str,
        recipient: str | None = None,
        *,
        since_delivery_id: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return []
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return []
        now_iso_s = models.now_iso()
        with self._read_conn() as conn:
            if recipient:
                rows = conn.execute(
                    """
                    SELECT * FROM deliveries
                    WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND delivery_id > ?
                      AND (state = 'pending' OR (state = 'leased' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?))
                    ORDER BY delivery_id ASC LIMIT ?
                    """,
                    (sid, recipient.strip(), max(0, int(since_delivery_id or 0)), now_iso_s, max(1, min(500, int(limit)))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM deliveries
                    WHERE swarm_id = ? AND delivery_id > ?
                      AND (state = 'pending' OR (state = 'leased' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?))
                    ORDER BY delivery_id ASC LIMIT ?
                    """,
                    (sid, max(0, int(since_delivery_id or 0)), now_iso_s, max(1, min(500, int(limit)))),
                ).fetchall()
            return [_row_to_delivery_dict(r) for r in rows]

    def list_swarms_with_pending_deliveries(self) -> list[tuple[str, str]]:
        """Return `(swarm_id, recipient)` pairs with unclaimed pending deliveries in active swarms."""
        if not self.db_path.is_file():
            return []
        now_iso_s = models.now_iso()
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT d.swarm_id, d.recipient
                FROM deliveries d
                JOIN swarms s ON s.id = d.swarm_id
                LEFT JOIN members m ON m.swarm_id = d.swarm_id AND LOWER(m.name) = LOWER(d.recipient)
                WHERE s.lifecycle = 'active'
                  AND (m.killed IS NULL OR m.killed = 0)
                  AND (d.state = 'pending' OR (d.state = 'leased' AND d.lease_expires_at IS NOT NULL AND d.lease_expires_at <= ?))
                ORDER BY d.swarm_id ASC, d.recipient ASC
                """,
                (now_iso_s,),
            ).fetchall()
            return [(str(r["swarm_id"]), str(r["recipient"])) for r in rows]

    def enqueue_pending_mention(self, swarm_id: str, worker_name: str, entry: dict[str, Any]) -> list[dict[str, Any]]:
        """Compatibility helper inserting a pending delivery row for `worker_name`."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        wname = str(worker_name or "").strip().lstrip("@")
        if not wname:
            return []
        self.maybe_migrate_legacy_swarm(sid)
        seq_val = int(entry.get("seq") or 0)
        ts = str(entry.get("createdAt") or models.now_iso())
        with self._write_tx() as conn:
            srow = self._ensure_swarm_row(conn, sid)
            if str(srow["lifecycle"]) != "active":
                return []
            mrow = _find_member_row_ci(conn, sid, wname)
            if mrow is not None:
                if bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed":
                    return []
                wname = str(mrow["name"])
            conn.execute(
                """
                INSERT OR IGNORE INTO deliveries (
                    swarm_id, recipient, event_seq, kind, cause, payload_json, state, created_at
                ) VALUES (?, ?, ?, 'mention', 'queued', ?, 'pending', ?)
                """,
                (sid, wname, seq_val, _jdumps(dict(entry)), ts),
            )
            rows = conn.execute(
                """
                SELECT payload_json, event_seq FROM deliveries
                WHERE swarm_id = ? AND LOWER(recipient) = LOWER(?) AND state = 'pending'
                ORDER BY delivery_id ASC
                """,
                (sid, wname),
            ).fetchall()
            out = [_jloads(r["payload_json"], {"seq": int(r["event_seq"])}) for r in rows]
        self.notifier.notify(sid, recipients={wname}, reason="delivery")
        return out

    def drain_pending_mentions(self, swarm_id: str, worker_name: str) -> list[dict[str, Any]]:
        """Atomically ack and return pending delivery payloads for `worker_name` (compatibility shim)."""
        res = self.claim_deliveries(swarm_id, worker_name, lease_owner="drain", ack=True, limit=200)
        out: list[dict[str, Any]] = []
        for d in res.get("deliveries") or []:
            p = dict(d.get("payload") or {})
            p.setdefault("seq", d.get("eventSeq", 0))
            out.append(p)
        return out

    async def wait_for_deliveries(
        self,
        swarm_id: str,
        member: str,
        *,
        since_delivery_id: int = 0,
        timeout_seconds: float = 30.0,
        ack: bool = False,
    ) -> dict[str, Any]:
        """Zero-zombie reactive long-poll waiting on deliveries, kill, or swarm_closed."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        clean_member = str(member or "").strip().lstrip("@")
        since_id = max(0, int(since_delivery_id or 0))
        timeout = max(0.1, min(150.0, float(timeout_seconds)))
        deadline = time.monotonic() + timeout

        def _check_once() -> dict[str, Any] | None:
            if not self._has_db_or_legacy():
                return None
            self.maybe_migrate_legacy_swarm(sid)
            if not self.db_path.is_file():
                return None
            with self._read_conn() as conn:
                srow = conn.execute("SELECT lifecycle, next_seq FROM swarms WHERE id = ?", (sid,)).fetchone()
                if srow is None:
                    return None
                head = max(0, int(srow["next_seq"] or 1) - 1)
                if str(srow["lifecycle"]) != "active":
                    return {
                        "ok": True, "woken": True, "timedOut": False, "reason": "swarm_closed",
                        "swarmId": sid, "member": clean_member, "head": head,
                        "lastDeliveryId": since_id, "deliveries": [],
                    }
                mrow = _find_member_row_ci(conn, sid, clean_member)
                if mrow is not None and (bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed"):
                    return {
                        "ok": True, "woken": True, "timedOut": False, "reason": "killed",
                        "swarmId": sid, "member": str(mrow["name"]), "head": head,
                        "lastDeliveryId": since_id, "deliveries": [],
                    }
            if ack:
                claimed = self.claim_deliveries(sid, clean_member, lease_owner=f"wait:{clean_member}", ack=True, since_delivery_id=since_id)
                if claimed["reason"] in ("killed", "swarm_closed"):
                    return {
                        "ok": True, "woken": True, "timedOut": False, "reason": claimed["reason"],
                        "swarmId": sid, "member": claimed["recipient"], "head": self.get_head_seq(sid),
                        "lastDeliveryId": since_id, "deliveries": [],
                    }
                items = claimed["deliveries"]
            else:
                items = self.list_pending_deliveries(sid, clean_member, since_delivery_id=since_id, limit=100)
            if items:
                last_id = max(int(d["deliveryId"]) for d in items)
                return {
                    "ok": True, "woken": True, "timedOut": False, "reason": "delivery",
                    "swarmId": sid, "member": clean_member, "head": self.get_head_seq(sid),
                    "lastDeliveryId": last_id, "deliveries": items,
                }
            return None

        ev, reasons, reg_tok = self.notifier.register(sid, clean_member)
        try:
            hit = await asyncio.to_thread(_check_once)
            if hit is not None:
                return hit
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {
                        "ok": True, "woken": False, "timedOut": True, "reason": "timeout",
                        "swarmId": sid, "member": clean_member, "head": await asyncio.to_thread(self.get_head_seq, sid),
                        "lastDeliveryId": since_id, "deliveries": [],
                    }
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=min(rem, 1.0))
                except asyncio.TimeoutError:
                    pass
                hit = await asyncio.to_thread(_check_once)
                if hit is not None:
                    return hit
        finally:
            self.notifier.unregister(reg_tok)

    # -----------------------------------------------------------------------
    # Board Snapshot, Messages, Channels, Claims, Plan, Wait, Tasks
    # -----------------------------------------------------------------------

    def get_head_seq(self, swarm_id: str) -> int:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return 0
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return 0
        with self._read_conn() as conn:
            srow = conn.execute("SELECT next_seq FROM swarms WHERE id = ?", (sid,)).fetchone()
            mrow = conn.execute("SELECT COALESCE(MAX(seq), 0) AS mseq FROM messages WHERE swarm_id = ?", (sid,)).fetchone()
            max_m = int(mrow["mseq"]) if mrow else 0
            nxt = int(srow["next_seq"]) if srow else 1
            return max(max_m, max(0, nxt - 1))

    def read_board_dict(self, swarm_id: str) -> dict[str, Any]:
        """Reconstruct a canonical v2 board dictionary from SQLite in one consistent read."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self._has_db_or_legacy():
            return models.default_board_state(sid)
        self.maybe_migrate_legacy_swarm(sid)
        if not self.db_path.is_file():
            return models.default_board_state(sid)

        with self._read_conn() as conn:
            srow = conn.execute("SELECT * FROM swarms WHERE id = ?", (sid,)).fetchone()
            if srow is None:
                return models.default_board_state(sid)

            channels_map = _jloads(srow["channels_json"], {})
            if not isinstance(channels_map, dict) or models.DEFAULT_CHANNEL not in channels_map:
                channels_map = {
                    models.DEFAULT_CHANNEL: models.new_channel_record(models.DEFAULT_CHANNEL, description="Primary swarm channel"),
                    **(channels_map if isinstance(channels_map, dict) else {}),
                }
            plan_obj = _jloads(srow["plan_json"], None)
            if not isinstance(plan_obj, dict) or not plan_obj:
                plan_obj = {"summary": "", "threads": [], "tasks": [], "updatedAt": str(srow["updated_at"])}
            frames_list = _jloads(srow["frames_json"], [])
            subagents_map = _jloads(srow["subagents_json"], {})

            mem_rows = conn.execute("SELECT * FROM members WHERE swarm_id = ? ORDER BY name ASC", (sid,)).fetchall()
            members_dict = {str(r["name"]): _row_to_member_dict(r) for r in mem_rows}

            msg_rows = conn.execute("SELECT * FROM messages WHERE swarm_id = ? ORDER BY seq ASC", (sid,)).fetchall()
            messages_list = [_row_to_message_dict(r) for r in msg_rows]
            max_seq = int(messages_list[-1]["seq"]) if messages_list else 0

            claim_rows = conn.execute("SELECT * FROM claims WHERE swarm_id = ?", (sid,)).fetchall()
            now_dt = datetime.now(timezone.utc)
            claims_dict: dict[str, Any] = {}
            for cr in claim_rows:
                cd = _row_to_claim_dict(cr)
                if not _is_claim_expired(cd, members_dict, now_dt):
                    claims_dict[cd["scope"]] = cd

            now_iso_s = models.now_iso()
            deliv_rows = conn.execute(
                """
                SELECT recipient, event_seq, payload_json FROM deliveries
                WHERE swarm_id = ? AND (state = 'pending' OR (state = 'leased' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?))
                ORDER BY delivery_id ASC
                """,
                (sid, now_iso_s),
            ).fetchall()
            pending_mentions: dict[str, list[dict[str, Any]]] = {}
            for dr in deliv_rows:
                wkey = str(dr["recipient"]).lower()
                payload = _jloads(dr["payload_json"], {"seq": int(dr["event_seq"])})
                if isinstance(payload, dict):
                    payload.setdefault("seq", int(dr["event_seq"]))
                    pending_mentions.setdefault(wkey, []).append(payload)

            lifecycle = str(srow["lifecycle"] or "active")
            return {
                "schemaVersion": models.SCHEMA_VERSION,
                "swarmId": sid,
                "title": str(srow["title"] or ("Default Swarm" if sid == "default" else sid)),
                "goal": str(srow["goal"] or ""),
                "mission": str(srow["mission"] or ""),
                "closed": lifecycle == "closed",
                "lifecycle": lifecycle,
                "revision": int(srow["revision"] or 1),
                "channels": channels_map,
                "members": members_dict,
                "subagents": subagents_map if isinstance(subagents_map, dict) else {},
                "claims": claims_dict,
                "plan": plan_obj,
                "pendingMentions": pending_mentions,
                "frames": frames_list if isinstance(frames_list, list) else [],
                "messages": messages_list,
                "nextSeq": max(int(srow["next_seq"] or 1), max_seq + 1),
                "updatedAt": str(srow["updated_at"]),
            }

    def write_board_dict(self, swarm_id: str, board: dict[str, Any]) -> None:
        """Replace a swarm's board fields atomically inside SQLite (for compatibility callers like `write_board_raw`)."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        ts = models.now_iso()
        with self._write_tx() as conn:
            self._ensure_swarm_row(conn, sid, title=str(board.get("title") or "") or None)
            channels = board.get("channels") if isinstance(board.get("channels"), dict) else {}
            if models.DEFAULT_CHANNEL not in channels:
                channels[models.DEFAULT_CHANNEL] = models.new_channel_record(models.DEFAULT_CHANNEL, description="Primary swarm channel")
            msgs = [m for m in (board.get("messages") or []) if isinstance(m, dict)]
            max_seq = max((int(m.get("seq") or 0) for m in msgs), default=0)
            next_seq = max(int(board.get("nextSeq") or (max_seq + 1)), max_seq + 1)
            board_updated = str(board.get("updatedAt") or ts)
            conn.execute(
                """
                UPDATE swarms SET
                    title = ?, goal = ?, mission = ?, channels_json = ?, plan_json = ?,
                    frames_json = ?, subagents_json = ?, next_seq = ?, revision = revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    str(board.get("title") or sid),
                    str(board.get("goal") or ""),
                    str(board.get("mission") or ""),
                    _jdumps(channels),
                    _jdumps(board.get("plan") or {"summary": "", "threads": [], "tasks": [], "updatedAt": ts}),
                    _jdumps(board.get("frames") or []),
                    _jdumps(board.get("subagents") or {}),
                    next_seq, board_updated, sid,
                ),
            )
            if isinstance(board.get("members"), dict):
                for mk, mv in board["members"].items():
                    if not isinstance(mv, dict):
                        continue
                    mname = str(mv.get("name") or mk).strip()
                    if not mname:
                        continue
                    rt = str(mv.get("runtime") or "hermes")
                    role = models.normalize_member_role(mv.get("role"), runtime=rt)
                    killed_int = 1 if (bool(mv.get("killed")) or str(mv.get("state") or "").lower() == "killed") else 0
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO members (
                            swarm_id, name, role, tier, runtime, state, killed, assignment,
                            model, provider, session_id, workdir, worktree_path, worktree_branch,
                            channels_json, last_read_seq, last_post_seq, parent, parent_task_id,
                            task_id, context_id, conversation_id, wait_since, waiter_id,
                            subagents_json, last_heartbeat_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid, mname, role, int(mv.get("tier") or 2), rt,
                            "killed" if killed_int else str(mv.get("state") or "waiting"),
                            killed_int, str(mv.get("assignment") or ""),
                            mv.get("model"), mv.get("provider"), mv.get("sessionId"),
                            safe_normalize_local_path(mv.get("workdir")) or None,
                            safe_normalize_local_path(mv.get("worktreePath")) or None,
                            mv.get("worktreeBranch"),
                            _jdumps(mv["channels"]) if isinstance(mv.get("channels"), list) else None,
                            int(mv.get("lastReadSeq") or 0), int(mv.get("lastPostSeq") or 0),
                            mv.get("parent"), mv.get("parentTaskId"), mv.get("taskId"), mv.get("contextId"),
                            mv.get("conversationId"), mv.get("waitSince"), mv.get("waiterId"),
                            _jdumps(mv.get("subagents") or []),
                            str(mv.get("lastHeartbeatAt") or ts), str(mv.get("updatedAt") or ts),
                        ),
                    )
            for idx, m in enumerate(msgs, start=1):
                sval = int(m.get("seq") or idx)
                ch = models.normalize_channel_name(m.get("channel"))
                summary = str(m.get("summary") or m.get("text") or "")
                details = str(m.get("details") or "")
                body = f"{summary}\n\n{details}" if (summary and details and details != summary) else (details or summary)
                mtype = models.normalize_message_type(m.get("type") or m.get("kind"))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO messages (
                        swarm_id, seq, msg_id, sender, sender_role, sender_tier, channel,
                        kind, msg_type, summary, details, body, files_json, refs_json,
                        mentions_json, channel_mentions_json, reply_to_seq, reply_to_raw,
                        thread_id, task_id, context_id, status, read_by_json, control_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid, sval, str(m.get("id") or models.new_id("bmsg-")),
                        str(m.get("sender") or "worker"),
                        models.normalize_member_role(m.get("senderRole"), default=models.Role.WORKER.value),
                        int(m.get("senderTier") or 2), ch,
                        str(m.get("kind") or mtype), mtype, summary, details, body,
                        _jdumps(m.get("files") or []), _jdumps(m.get("refs") or []),
                        _jdumps(m.get("mentions") or []), _jdumps(m.get("channelMentions") or []),
                        int(m["replyTo"]) if isinstance(m.get("replyTo"), int) else None,
                        str(m["replyTo"]) if m.get("replyTo") is not None and not isinstance(m.get("replyTo"), int) else None,
                        m.get("threadId"), m.get("taskId"), m.get("contextId"),
                        str(m.get("status") or "open"), _jdumps(m.get("readBy") or []),
                        _jdumps(m["control"]) if isinstance(m.get("control"), dict) else None,
                        str(m.get("createdAt") or ts),
                    ),
                )
            pm = board.get("pendingMentions")
            if isinstance(pm, dict):
                for recip_k, items in pm.items():
                    recip_clean = str(recip_k or "").strip().lstrip("@")
                    if not recip_clean or not isinstance(items, list):
                        continue
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO deliveries (
                                swarm_id, recipient, event_seq, kind, cause, payload_json, state, created_at
                            ) VALUES (?, ?, ?, 'mention', 'board_write', ?, 'pending', ?)
                            """,
                            (
                                sid,
                                recip_clean,
                                int(item.get("seq") or 0),
                                _jdumps(dict(item)),
                                str(item.get("createdAt") or ts),
                            ),
                        )

    def mark_messages_read(
        self,
        swarm_id: str,
        reader: str,
        *,
        selected_seqs: set[int] | None = None,
        advance_contiguous: bool = True,
        min_last_read_seq: int | None = None,
    ) -> int:
        """Mark `selected_seqs` read by `reader` and advance `last_read_seq` contiguously in one tx."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        clean_reader = str(reader or "").strip()
        if not clean_reader or not self.swarm_exists(sid):
            return 0
        ts = models.now_iso()
        rlow = clean_reader.lower()
        with self._write_tx() as conn:
            srow = conn.execute("SELECT channels_json, next_seq FROM swarms WHERE id = ?", (sid,)).fetchone()
            if srow is None:
                return 0
            channels_map = _jloads(srow["channels_json"], {})
            if selected_seqs:
                seqs_list = sorted(s for s in selected_seqs if s > 0)
                if seqs_list:
                    ph = ",".join("?" for _ in seqs_list)
                    mrows = conn.execute(
                        f"SELECT seq, read_by_json FROM messages WHERE swarm_id = ? AND seq IN ({ph})",
                        [sid, *seqs_list],
                    ).fetchall()
                    for mr in mrows:
                        rb = _jloads(mr["read_by_json"], [])
                        if rlow not in {str(x).strip().lower() for x in rb}:
                            rb.append(clean_reader)
                            conn.execute(
                                "UPDATE messages SET read_by_json = ? WHERE swarm_id = ? AND seq = ?",
                                (_jdumps(rb), sid, int(mr["seq"])),
                            )

            mrow = _find_member_row_ci(conn, sid, clean_reader)
            if mrow is None:
                return 0
            mname = str(mrow["name"])
            cur_lr = int(mrow["last_read_seq"] or 0)
            if advance_contiguous:
                all_msgs = [
                    _row_to_message_dict(r)
                    for r in conn.execute("SELECT * FROM messages WHERE swarm_id = ? ORDER BY seq ASC", (sid,)).fetchall()
                ]
                head = max((int(m["seq"]) for m in all_msgs), default=max(0, int(srow["next_seq"] or 1) - 1))
                mrec = _row_to_member_dict(mrow)
                _, unseen = compute_visible_unread(mname, mrec, all_msgs, channels_map)
                new_lr = max(cur_lr, min(unseen) - 1) if unseen else max(cur_lr, head)
            elif min_last_read_seq is not None:
                new_lr = max(cur_lr, int(min_last_read_seq))
            else:
                new_lr = cur_lr

            if new_lr != cur_lr or selected_seqs:
                conn.execute(
                    "UPDATE members SET last_read_seq = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                    (new_lr, ts, sid, mname),
                )
                self._bump_revision(conn, sid, ts)
            return new_lr

    def set_member_wait(
        self,
        swarm_id: str,
        name: str,
        *,
        waiting: bool,
        last_read_seq: int | None = None,
        read_seqs: list[int] | None = None,
        waiter_id: str | None = None,
        advance_contiguous: bool = False,
        on_timeout: bool = False,
        lease_seconds: float = 300.0,
    ) -> dict[str, Any]:
        sid = sanitize_swarm_id(swarm_id) or "default"
        key = str(name or "").strip() or "coordinator"
        if not self.swarm_exists(sid):
            return {}
        ts = models.now_iso()
        exp_iso = (datetime.now(timezone.utc) + timedelta(seconds=max(5.0, float(lease_seconds)))).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        with self._write_tx() as conn:
            srow = conn.execute("SELECT channels_json, next_seq FROM swarms WHERE id = ?", (sid,)).fetchone()
            if srow is None:
                return {}
            channels_map = _jloads(srow["channels_json"], {})
            mrow = _find_member_row_ci(conn, sid, key)
            if mrow is None:
                is_coord = key.lower() == "coordinator"
                conn.execute(
                    """
                    INSERT INTO members (
                        swarm_id, name, role, tier, runtime, state, killed, assignment,
                        channels_json, subagents_json, last_heartbeat_at, updated_at
                    ) VALUES (?, ?, ?, 2, ?, 'waiting', 0, '', ?, '[]', ?, ?)
                    """,
                    (
                        sid, key,
                        models.Role.COORDINATOR.value if is_coord else models.Role.WORKER.value,
                        "antigravity" if is_coord else "hermes",
                        '["*"]' if is_coord else None,
                        ts, ts,
                    ),
                )
                mrow = conn.execute("SELECT * FROM members WHERE swarm_id = ? AND name = ?", (sid, key)).fetchone()
                assert mrow is not None
            else:
                key = str(mrow["name"])

            max_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS mseq FROM messages WHERE swarm_id = ?", (sid,)).fetchone()
            head = max(int(max_row["mseq"]) if max_row else 0, max(0, int(srow["next_seq"] or 1) - 1))
            is_killed = bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed"

            new_state = str(mrow["state"] or "waiting")
            new_wsince = mrow["wait_since"]
            new_wid = mrow["waiter_id"]
            new_wexp = mrow["wait_expires_at"]
            if is_killed:
                new_state = models.MemberState.KILLED.value
                new_wsince = None
                new_wid = None
                new_wexp = None
            elif waiting:
                new_state = models.MemberState.WAITING.value
                new_wsince = str(head)
                new_wid = waiter_id if waiter_id is not None else new_wid
                new_wexp = exp_iso
            else:
                cur_wid = mrow["waiter_id"]
                if waiter_id is None or not cur_wid or cur_wid == waiter_id:
                    new_state = models.MemberState.WAITING.value if on_timeout else models.MemberState.WORKING.value
                    new_wsince = None
                    new_wid = None
                    new_wexp = None

            if read_seqs:
                klow = key.lower()
                seqs_clean = sorted({int(s) for s in read_seqs if int(s) > 0})
                if seqs_clean:
                    ph = ",".join("?" for _ in seqs_clean)
                    for mr in conn.execute(
                        f"SELECT seq, read_by_json FROM messages WHERE swarm_id = ? AND seq IN ({ph})",
                        [sid, *seqs_clean],
                    ).fetchall():
                        rb = _jloads(mr["read_by_json"], [])
                        if klow not in {str(r).strip().lower() for r in rb}:
                            rb.append(key)
                            conn.execute(
                                "UPDATE messages SET read_by_json = ? WHERE swarm_id = ? AND seq = ?",
                                (_jdumps(rb), sid, int(mr["seq"])),
                            )

            cur_lr = int(mrow["last_read_seq"] or 0)
            if advance_contiguous:
                all_msgs = [
                    _row_to_message_dict(r)
                    for r in conn.execute("SELECT * FROM messages WHERE swarm_id = ? ORDER BY seq ASC", (sid,)).fetchall()
                ]
                _, unseen = compute_visible_unread(key, _row_to_member_dict(mrow), all_msgs, channels_map)
                new_lr = max(cur_lr, min(unseen) - 1) if unseen else max(cur_lr, head)
            elif last_read_seq is not None:
                new_lr = max(cur_lr, int(last_read_seq))
            else:
                new_lr = cur_lr

            conn.execute(
                """
                UPDATE members SET
                    state = ?, wait_since = ?, waiter_id = ?, wait_expires_at = ?,
                    last_read_seq = ?, last_heartbeat_at = ?, updated_at = ?
                WHERE swarm_id = ? AND name = ?
                """,
                (new_state, new_wsince, new_wid, new_wexp, new_lr, ts, ts, sid, key),
            )
            self._bump_revision(conn, sid, ts)
            out_row = conn.execute("SELECT * FROM members WHERE swarm_id = ? AND name = ?", (sid, key)).fetchone()
            assert out_row is not None
            return _row_to_member_dict(out_row)

    def upsert_subagents(self, swarm_id: str, parent_worker: str, records: list[dict[str, Any]]) -> None:
        sid = sanitize_swarm_id(swarm_id) or "default"
        p_key = str(parent_worker or "").strip()
        if not p_key or not records:
            return
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()
        with self._write_tx() as conn:
            srow = self._ensure_swarm_row(conn, sid)
            sub_map = _jloads(srow["subagents_json"], {})
            if not isinstance(sub_map, dict):
                sub_map = {}
            bucket = sub_map.get(p_key) if isinstance(sub_map.get(p_key), list) else []
            by_id = {str(x.get("id")): dict(x) for x in bucket if isinstance(x, dict) and x.get("id")}
            for rec in records:
                rid = str(rec.get("id") or "")
                if rid:
                    by_id[rid] = dict(rec)
            merged = list(by_id.values())[-40:]
            sub_map[p_key] = merged
            conn.execute("UPDATE swarms SET subagents_json = ? WHERE id = ?", (_jdumps(sub_map), sid))
            mrow = _find_member_row_ci(conn, sid, p_key)
            if mrow is not None:
                conn.execute(
                    "UPDATE members SET subagents_json = ?, last_heartbeat_at = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                    (_jdumps(merged), ts, ts, sid, str(mrow["name"])),
                )
            self._bump_revision(conn, sid, ts)

    def claim_scope(
        self,
        *,
        swarm_id: str,
        scope: str,
        holder: str,
        notes: str = "",
        task_id: str | None = None,
        worktree_path: str | None = None,
        force: bool = False,
        ttl_seconds: float | None = 3600.0,
    ) -> dict[str, Any]:
        clean_scope = _normalize_scope_key(scope)
        clean_holder = str(holder or "").strip()
        if not clean_scope:
            raise ValueError("`scope` must be non-empty.")
        if not clean_holder:
            raise ValueError("`holder` must be non-empty.")

        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()
        now_dt = datetime.now(timezone.utc)
        conflict: dict[str, Any] | None = None

        with self._write_tx() as conn:
            self._ensure_swarm_row(conn, sid)
            mrow = _find_member_row_ci(conn, sid, clean_holder)
            if mrow is not None and (bool(mrow["killed"]) or str(mrow["state"] or "").lower() == "killed"):
                raise PermissionError(f"Member '{clean_holder}' is killed and cannot claim scopes.")

            mem_rows = conn.execute("SELECT * FROM members WHERE swarm_id = ?", (sid,)).fetchall()
            members_dict = {str(r["name"]): _row_to_member_dict(r) for r in mem_rows}

            # Reap expired claims first
            existing_rows = conn.execute("SELECT * FROM claims WHERE swarm_id = ?", (sid,)).fetchall()
            holder_low = clean_holder.lower()
            for cr in existing_rows:
                cd = _row_to_claim_dict(cr)
                if _is_claim_expired(cd, members_dict, now_dt):
                    conn.execute("DELETE FROM claims WHERE swarm_id = ? AND scope = ?", (sid, cd["scope"]))
                    continue
                if cd["holder"].strip().lower() == holder_low:
                    continue
                if _scopes_overlap(clean_scope, cd["scope"]):
                    if not force:
                        raise ScopeConflictError(
                            f"Scope '{clean_scope}' conflicts with active claim '{cd['scope']}' held by '{cd['holder']}'"
                        )
                    if conflict is None:
                        conflict = cd

            entry = models.new_scope_claim(
                clean_scope,
                holder=clean_holder,
                task_id=task_id,
                worktree_path=safe_normalize_local_path(worktree_path) or None if worktree_path else None,
                notes=notes.strip(),
                ttl_seconds=ttl_seconds,
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO claims (
                    swarm_id, scope, holder, notes, task_id, worktree_path, claimed_at, ttl_seconds, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid, clean_scope, clean_holder, entry["notes"], entry["taskId"],
                    entry["worktreePath"], entry["claimedAt"], entry["ttlSeconds"], entry["expiresAt"],
                ),
            )
            self._bump_revision(conn, sid, ts)
            return {"swarmId": sid, "claimed": entry, "conflictWarning": conflict}

    def release_scope(
        self,
        *,
        swarm_id: str,
        scope: str | None = None,
        holder: str | None = None,
    ) -> dict[str, Any]:
        """Release one scope or all scopes held by `holder`. Requires non-empty `holder` (no wildcard release)."""
        clean_scope = _normalize_scope_key(scope) if scope else None
        clean_holder = str(holder or "").strip()
        if not clean_holder:
            raise ValueError("`holder` is required to release a scope claim.")
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self.swarm_exists(sid):
            return {"swarmId": sid, "released": []}

        holder_low = clean_holder.lower()
        removed: list[str] = []
        ts = models.now_iso()
        with self._write_tx() as conn:
            rows = conn.execute("SELECT scope, holder FROM claims WHERE swarm_id = ?", (sid,)).fetchall()
            for r in rows:
                sc = str(r["scope"])
                hl = str(r["holder"] or "").strip().lower()
                if hl != holder_low:
                    continue
                if clean_scope is not None:
                    if sc == clean_scope or _norm_scope_cmp(sc) == _norm_scope_cmp(clean_scope):
                        conn.execute("DELETE FROM claims WHERE swarm_id = ? AND scope = ?", (sid, sc))
                        removed.append(sc)
                else:
                    conn.execute("DELETE FROM claims WHERE swarm_id = ? AND scope = ?", (sid, sc))
                    removed.append(sc)
            if removed:
                self._bump_revision(conn, sid, ts)
        return {"swarmId": sid, "released": removed}

    def list_claims(self, swarm_id: str) -> dict[str, Any]:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self.swarm_exists(sid):
            return {"swarmId": sid, "claims": {}}
        with self._read_conn() as conn:
            mem_rows = conn.execute("SELECT * FROM members WHERE swarm_id = ?", (sid,)).fetchall()
            members_dict = {str(r["name"]): _row_to_member_dict(r) for r in mem_rows}
            claim_rows = conn.execute("SELECT * FROM claims WHERE swarm_id = ?", (sid,)).fetchall()
            now_dt = datetime.now(timezone.utc)
            active: dict[str, Any] = {}
            for cr in claim_rows:
                cd = _row_to_claim_dict(cr)
                if not _is_claim_expired(cd, members_dict, now_dt):
                    active[cd["scope"]] = cd
            return {"swarmId": sid, "claims": active}

    def set_plan(self, swarm_id: str, plan_doc: dict[str, Any], *, title: str | None = None, goal: str | None = None) -> dict[str, Any]:
        """Atomically update `plan_json` alongside `title` and `goal` in one tx (zero split-brain)."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()
        with self._write_tx() as conn:
            srow = self._ensure_swarm_row(conn, sid)
            new_title = title if (title and title.strip()) else str(srow["title"] or sid)
            new_goal = goal if (goal is not None and goal != "") else str(srow["goal"] or "")
            conn.execute(
                """
                UPDATE swarms SET plan_json = ?, title = ?, goal = ?, revision = revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (_jdumps(plan_doc), new_title, new_goal, ts, sid),
            )
        return {"swarmId": sid, "plan": plan_doc}

    def channel_action(
        self,
        swarm_id: str,
        op: str,
        *,
        channel: str | None = None,
        topic: str = "",
        description: str = "",
        members: list[str] | None = None,
        actor: str = "coordinator",
    ) -> dict[str, Any]:
        clean_op = str(op or "list").strip().lower()
        sid = sanitize_swarm_id(swarm_id) or "default"
        if clean_op == "list":
            board = self.read_board_dict(sid)
            msgs = board.get("messages") or []
            out: list[dict[str, Any]] = []
            for ch_key, rec in sorted((board.get("channels") or {}).items()):
                if not isinstance(rec, dict):
                    continue
                count = sum(1 for m in msgs if models.normalize_channel_name(m.get("channel")) == ch_key)
                out.append({**rec, "displayName": channel_display_name(ch_key), "messageCount": count})
            return {"swarmId": sid, "channels": out}

        if not channel or not str(channel).strip():
            raise ValueError(f"Channel op '{clean_op}' requires a non-empty `channel` name.")
        norm_ch = models.normalize_channel_name(channel)
        disp = channel_display_name(norm_ch)
        if clean_op in ("create", "archive") and disp == "main":
            raise ValueError("Cannot create or archive the primary channel.")

        target_members = [str(m).strip().lstrip("@") for m in (members or []) if str(m).strip()]
        ts = models.now_iso()
        self.maybe_migrate_legacy_swarm(sid)
        control_msg: dict[str, Any] | None = None
        result_payload: dict[str, Any] = {}

        with self._write_tx() as conn:
            srow = self._ensure_swarm_row(conn, sid)
            channels = _jloads(srow["channels_json"], {})
            if models.DEFAULT_CHANNEL not in channels:
                channels[models.DEFAULT_CHANNEL] = models.new_channel_record(models.DEFAULT_CHANNEL, description="Primary swarm channel")

            def _append_ctl(summary_txt: str, ctl_obj: dict[str, Any]) -> dict[str, Any]:
                max_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS mseq FROM messages WHERE swarm_id = ?", (sid,)).fetchone()
                cseq = max(int(srow["next_seq"] or 1), (int(max_row["mseq"]) if max_row else 0) + 1)
                arole = models.Role.COORDINATOR.value if actor == "coordinator" else models.Role.WORKER.value
                mid = models.new_id("bmsg-")
                conn.execute(
                    """
                    INSERT INTO messages (
                        swarm_id, seq, msg_id, sender, sender_role, sender_tier, channel,
                        kind, msg_type, summary, details, body, files_json, refs_json,
                        mentions_json, channel_mentions_json, status, read_by_json, control_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, 2, ?, 'system', 'system', ?, '', ?, '[]', '[]', '[]', '[]', 'open', '[]', ?, ?)
                    """,
                    (sid, cseq, mid, actor, arole, norm_ch, summary_txt, summary_txt, _jdumps(ctl_obj), ts),
                )
                conn.execute("UPDATE swarms SET next_seq = ? WHERE id = ?", (cseq + 1, sid))
                arow = _find_member_row_ci(conn, sid, actor)
                if arow is not None:
                    aname = str(arow["name"])
                    prev_lr = int(arow["last_read_seq"] or 0)
                    new_lp = max(int(arow["last_post_seq"] or 0), cseq)
                    all_m = [
                        _row_to_message_dict(r)
                        for r in conn.execute("SELECT * FROM messages WHERE swarm_id = ? AND seq > ? AND seq < ? ORDER BY seq ASC", (sid, prev_lr, cseq)).fetchall()
                    ]
                    _, unseen = compute_visible_unread(aname, _row_to_member_dict(arow), all_m, channels)
                    new_lr = prev_lr if unseen else max(prev_lr, cseq)
                    conn.execute(
                        "UPDATE members SET last_post_seq = ?, last_read_seq = ?, last_heartbeat_at = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                        (new_lp, new_lr, ts, ts, sid, aname),
                    )
                mr = conn.execute("SELECT * FROM messages WHERE swarm_id = ? AND seq = ?", (sid, cseq)).fetchone()
                assert mr is not None
                return _row_to_message_dict(mr)

            if clean_op == "create":
                existing = channels.get(norm_ch) if isinstance(channels.get(norm_ch), dict) else None
                rec = models.new_channel_record(
                    norm_ch,
                    description=description or topic or (existing or {}).get("description", ""),
                    topic=topic or description or (existing or {}).get("topic", ""),
                    subscribers=list((existing or {}).get("subscribers") or []),
                    archived=False,
                )
                for mname in target_members:
                    if mname not in rec["subscribers"]:
                        rec["subscribers"].append(mname)
                    mrow = _find_member_row_ci(conn, sid, mname)
                    if mrow is not None:
                        cur_chs = _jloads(mrow["channels_json"], None)
                        mchs = list(cur_chs) if isinstance(cur_chs, list) else [models.DEFAULT_CHANNEL]
                        if norm_ch not in mchs and "*" not in mchs:
                            mchs.append(norm_ch)
                        conn.execute(
                            "UPDATE members SET channels_json = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                            (_jdumps(mchs), ts, sid, str(mrow["name"])),
                        )
                rec["createdBy"] = (existing or {}).get("createdBy") or actor
                channels[norm_ch] = rec
                control_msg = _append_ctl(
                    f"Created channel #{disp}" + (f": {rec['topic']}" if rec["topic"] else ""),
                    {"op": "create", "channel": disp, "topic": rec["topic"]},
                )
                result_payload = {"channel": rec, "controlMessage": control_msg}

            elif clean_op in ("subscribe", "unsubscribe"):
                if not target_members:
                    raise ValueError(f"Channel op '{clean_op}' requires `members`.")
                rec = channels.get(norm_ch)
                if not isinstance(rec, dict):
                    if clean_op == "unsubscribe":
                        raise KeyError(f"Channel '{norm_ch}' does not exist.")
                    rec = models.new_channel_record(norm_ch, description=description, topic=topic)
                    channels[norm_ch] = rec
                if rec.get("archived") and clean_op == "subscribe":
                    raise ValueError(f"Channel '{norm_ch}' is archived.")

                prev_map: dict[str, list[str] | None] = {}
                next_map: dict[str, list[str] | None] = {}
                prev_subs = list(rec.get("subscribers") or [])
                subs = list(prev_subs)
                for mname in target_members:
                    mrow = _find_member_row_ci(conn, sid, mname)
                    prev_raw = _jloads(mrow["channels_json"], None) if (mrow and mrow["channels_json"] is not None) else None
                    prev_map[mname] = None if prev_raw is None else [channel_display_name(c) if c != "*" else "*" for c in prev_raw]
                    if clean_op == "subscribe":
                        cur_chs = list(prev_raw or [])
                        if norm_ch not in cur_chs and "*" not in cur_chs:
                            cur_chs.append(norm_ch)
                        if mname.lower() not in {str(s).strip().lower() for s in subs}:
                            subs.append(mname)
                    else:
                        cur_list = [c for c in (prev_raw or []) if models.normalize_channel_name(c) != norm_ch]
                        cur_chs = cur_list if cur_list else None
                        subs = [s for s in subs if str(s).strip().lower() != mname.lower()]
                    next_map[mname] = None if cur_chs is None else [channel_display_name(c) if c != "*" else "*" for c in cur_chs]
                    if mrow is not None:
                        conn.execute(
                            "UPDATE members SET channels_json = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                            (_jdumps(cur_chs) if cur_chs is not None else None, ts, sid, str(mrow["name"])),
                        )
                rec["subscribers"] = subs
                rec["updatedAt"] = ts
                if prev_map != next_map or subs != prev_subs:
                    verb = "Subscribed" if clean_op == "subscribe" else "Unsubscribed"
                    control_msg = _append_ctl(
                        f"{verb} {', '.join('@' + m for m in target_members)} {'to' if clean_op == 'subscribe' else 'from'} #{disp}",
                        {"op": clean_op, "channel": disp, "members": target_members, "prev": prev_map, "next": next_map},
                    )
                result_payload = {"channel": rec, "controlMessage": control_msg}

            elif clean_op == "archive":
                rec = channels.get(norm_ch)
                if not isinstance(rec, dict):
                    raise KeyError(f"Channel '{norm_ch}' does not exist.")
                rec["archived"] = True
                rec["updatedAt"] = ts
                control_msg = _append_ctl(f"Archived channel #{disp}", {"op": "archive", "channel": disp})
                result_payload = {"channel": rec, "controlMessage": control_msg}
            else:
                raise ValueError(f"Unsupported channel op: {op}")

            conn.execute(
                "UPDATE swarms SET channels_json = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                (_jdumps(channels), ts, sid),
            )

        return {"swarmId": sid, **result_payload}

    # -----------------------------------------------------------------------
    # Tasks Table CRUD (Ready for Wave 3 runtime.py)
    # -----------------------------------------------------------------------

    def upsert_task(self, swarm_id: str, task: dict[str, Any]) -> None:
        sid = sanitize_swarm_id(swarm_id) or "default"
        tid = str(task.get("id") or "").strip()
        if not tid:
            return
        self.maybe_migrate_legacy_swarm(sid)
        ts = models.now_iso()
        meta = task.get("metadata") or {}
        wcfg = meta.get("workerConfig") or {}
        act = meta.get("liveActivity") or {}
        st_obj = task.get("status") or {}
        with self._write_tx() as conn:
            self._ensure_swarm_row(conn, sid)
            conn.execute(
                """
                INSERT OR REPLACE INTO tasks (
                    id, swarm_id, member_name, context_id, hermes_session_id, state,
                    model, provider, worktree_path, worktree_branch, tokens_json,
                    cost_usd, error_text, payload_json, started_at, ended_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid, sid, str(wcfg.get("worker_name") or ""), str(task.get("contextId") or ""),
                    act.get("hermesSessionId"), str(st_obj.get("state") or models.TaskState.SUBMITTED.value),
                    wcfg.get("model"), wcfg.get("provider"), meta.get("worktreePath"), meta.get("worktreeBranch"),
                    _jdumps(meta.get("tokens") or {}), meta.get("costUsd"), str(act.get("lastError") or ""),
                    _jdumps(task), act.get("startedAt") or meta.get("createdAt"), act.get("endedAt"),
                    str(st_obj.get("timestamp") or ts),
                ),
            )
            self._bump_revision(conn, sid, ts)

    def list_tasks(self, swarm_id: str) -> list[dict[str, Any]]:
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self.swarm_exists(sid):
            return []
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM tasks WHERE swarm_id = ? ORDER BY updated_at DESC",
                (sid,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                obj = _jloads(r["payload_json"], None)
                if isinstance(obj, dict):
                    out.append(obj)
            return out

    def summarize_counts(self, swarm_id: str) -> tuple[int, int, int, str]:
        """Return `(active_tasks, total_tasks, msg_count, latest_ts)` for `list_swarms`."""
        sid = sanitize_swarm_id(swarm_id) or "default"
        if not self.swarm_exists(sid):
            return 0, 0, 0, ""
        with self._read_conn() as conn:
            trows = conn.execute("SELECT state, updated_at FROM tasks WHERE swarm_id = ?", (sid,)).fetchall()
            active = sum(
                1 for r in trows
                if str(r["state"]) in models.ACTIVE_STATES or (r["state"] and str(r["state"]) not in models.TERMINAL_STATES)
            )
            latest_ts = max((str(r["updated_at"] or "") for r in trows), default="")
            mrow = conn.execute("SELECT COUNT(*) AS cnt, MAX(created_at) AS mts FROM messages WHERE swarm_id = ?", (sid,)).fetchone()
            msg_count = int(mrow["cnt"]) if mrow else 0
            if mrow and mrow["mts"] and str(mrow["mts"]) > latest_ts:
                latest_ts = str(mrow["mts"])
            return active, len(trows), msg_count, latest_ts


def get_db(state_dir: Path | str) -> SwarmDB:
    """Return a cached `SwarmDB` handle (sharing one `DeliveryNotifier`) for `state_dir`."""
    norm = assert_safe_local_path(state_dir)
    key = os.path.normcase(os.path.abspath(norm))
    with _DB_INSTANCES_GUARD:
        inst = _DB_INSTANCES.get(key)
        if inst is None:
            if len(_DB_INSTANCES) > 128:
                _DB_INSTANCES.clear()
            inst = SwarmDB(norm)
            _DB_INSTANCES[key] = inst
        return inst
