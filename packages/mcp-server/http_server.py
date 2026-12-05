"""Read-only Swarm observer HTTP/SSE server and loopback internal board API."""

from __future__ import annotations

import asyncio
import atexit
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import socket
import sys
import threading
import time
from typing import Any, AsyncIterator
from urllib.parse import quote, urlparse

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
import uvicorn

import board as board_mod
import models
import runtime as runtime_mod
import store

_BASE_DIR = Path(__file__).resolve().parent
_BOARD_UI_DIR = _BASE_DIR / "board_ui"
_SIDECAR_UI_DIR = _BASE_DIR.parent / "antigravity-plugin" / "sidecars" / "swarm_board" / "ui"


def _resolve_board_ui_dir() -> Path:
    """Resolve static observer UI directory (bundled sidecar `ui/` first, legacy `board_ui/` fallback)."""
    for cand in (_SIDECAR_UI_DIR, _BOARD_UI_DIR):
        if cand.is_dir():
            return cand
    return _SIDECAR_UI_DIR


def _parse_include_raw(qp: Any) -> bool:
    """Parse `compact=1` / `omitRaw=1` / `include_raw=0` flags cleanly."""
    compact_q = str(qp.get("compact") or "").strip().lower() in ("1", "true", "yes")
    omit_raw_q = qp.get("omitRaw")
    if omit_raw_q is None:
        omit_raw_q = qp.get("omit_raw")
    omit_raw = str(omit_raw_q or "").strip().lower() in ("1", "true", "yes")
    inc_raw_q = qp.get("include_raw")
    if inc_raw_q is None:
        inc_raw_q = qp.get("includeRaw")
    if inc_raw_q is not None and str(inc_raw_q).strip() != "":
        return str(inc_raw_q).strip().lower() not in ("0", "false", "no", "off")
    return not (compact_q or omit_raw)


_FRAME_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_ASSET_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}
_MAX_FRAME_BYTES = 8 * 1024 * 1024
_MAX_BODY_BYTES = 2 * 1024 * 1024
_MAX_SSE_SUBSCRIBERS = 64
STUCK_MS = 600_000
STEP_ERROR_SETTLE_MS = 60_000
QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|quota|\b429\b|exhausted your capacity|rate.?limit", re.I)
_ROLE_WORKER_RE = re.compile(r"^(?:narrator|monitor)(?:$|[-_0-9])", re.I)
_LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\]|::1)(?::(\d{1,5}))?$", re.IGNORECASE)
_LOOPBACK_ORIGIN_RE = re.compile(r"^http://(127\.0\.0\.1|localhost|\[::1\])(?::(\d{1,5}))?$", re.IGNORECASE)

_URL_HOSTS_CACHE_LOCK = threading.Lock()
_URL_HOSTS_CACHE: dict[str, tuple[tuple[int, int, int], list[str]]] = {}
_TASK_SESSION_META_LOCK = threading.Lock()
_TASK_SESSION_META_CACHE: OrderedDict[tuple[str, str, str], tuple[str | None, str | None, dict[str, Any], float]] = OrderedDict()
_TASK_SESSION_META_CACHE_MAX = 512
_TASK_SESSION_META_ACTIVE_TTL_S = 15.0
_OBSERVER_ETAG_CACHE_LOCK = threading.Lock()
_OBSERVER_ETAG_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_OBSERVER_ETAG_CACHE_MAX = 128
_SSE_SUBSCRIBERS_LOCK = threading.Lock()
_ACTIVE_SSE_QUEUES: set[asyncio.Queue[Any]] = set()


@dataclass(frozen=True)
class _InternalIdentity:
    """Verified caller identity on `/internal/*` routes."""

    is_scoped: bool = False
    swarm_id: str = ""
    member_name: str = ""
    role: str = ""


def _is_test_mode() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "unittest" in sys.modules or "pytest" in sys.modules)


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _url_hosts_file_path() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / "hermes-swarm" / "sidecars" / "swarm_board" / "url_hosts.json"


def _stat_sig_triple(path: Path | None) -> tuple[int, int, int, int] | None:
    if path is None:
        return None
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ctime_ns), int(getattr(st, "st_ino", 0)))
    except OSError:
        return None


def _url_hosts_sig() -> tuple[str, tuple[int, int, int, int] | None]:
    env_raw = (os.environ.get("HERMES_SWARM_URL_HOSTS") or "").strip()
    if env_raw:
        return (env_raw, None)
    return ("", _stat_sig_triple(_url_hosts_file_path()))


def _load_url_hosts() -> list[str]:
    raw = (os.environ.get("HERMES_SWARM_URL_HOSTS") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(h).strip() for h in parsed if str(h).strip()]
        except Exception:
            return [h.strip() for h in raw.split(",") if h.strip()]
    cand = _url_hosts_file_path()
    try:
        st = cand.stat()
        sig = (int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
    except OSError:
        with _URL_HOSTS_CACHE_LOCK:
            _URL_HOSTS_CACHE.pop(str(cand), None)
        return []
    key = str(cand)
    with _URL_HOSTS_CACHE_LOCK:
        cached = _URL_HOSTS_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return list(cached[1])
    hosts: list[str] = []
    try:
        parsed = json.loads(cand.read_text(encoding="utf-8"))
        if isinstance(parsed, list):
            hosts = [str(h).strip() for h in parsed if str(h).strip()]
    except Exception:
        hosts = []
    with _URL_HOSTS_CACHE_LOCK:
        if len(_URL_HOSTS_CACHE) > 16:
            _URL_HOSTS_CACHE.clear()
        _URL_HOSTS_CACHE[key] = (sig, list(hosts))
    return hosts


def _iso_to_epoch_ms(raw: str | None) -> int:
    if not raw:
        return int(time.time() * 1000)
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except Exception:
        return int(time.time() * 1000)


def _is_valid_loopback_host_header(host_header: str) -> bool:
    """Strict RFC 3986 loopback Host check: `^(?:127\\.0\\.0\\.1|localhost|\\[::1\\]|::1)(?::\\d{1,5})?$`."""
    raw = (host_header or "").strip()
    m = _LOOPBACK_HOST_RE.match(raw)
    if not m:
        return False
    port_str = m.group(1)
    if port_str is not None:
        port_num = int(port_str)
        if port_num < 1 or port_num > 65535:
            return False
    return True


def _check_host_header(request: Request, *, error_message: str = "Forbidden host") -> Response | None:
    if not _is_valid_loopback_host_header(request.headers.get("host") or ""):
        return JSONResponse({"error": error_message}, status_code=403)
    return None


def _check_csrf_headers(request: Request) -> Response | None:
    """Enforce `Origin` and `Sec-Fetch-Site` CSRF guard against cross-origin browser requests."""
    sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return JSONResponse({"error": "Forbidden: cross-site request rejected"}, status_code=403)
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        m = _LOOPBACK_ORIGIN_RE.match(origin)
        if not m:
            return JSONResponse({"error": "Forbidden: cross-origin request rejected"}, status_code=403)
        port_str = m.group(2)
        if port_str is not None and not (1 <= int(port_str) <= 65535):
            return JSONResponse({"error": "Forbidden: invalid Origin port"}, status_code=403)
        req_host = (request.headers.get("host") or "").strip().lower()
        origin_host = origin[len("http://"):].lower()
        if req_host and origin_host != req_host:
            return JSONResponse({"error": "Forbidden: Origin host mismatch"}, status_code=403)
    return None


def _check_json_content_type(request: Request) -> Response | None:
    """Require `Content-Type: application/json` on mutating endpoints."""
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
    return None


def _allowed_loopback_clients() -> tuple[str, ...]:
    if _is_test_mode():
        return ("127.0.0.1", "::1", "localhost", "testclient")
    return ("127.0.0.1", "::1", "localhost")


def _is_loopback_request(request: Request) -> bool:
    client_host = request.client.host if request.client else ""
    if not client_host or client_host not in _allowed_loopback_clients():
        return False
    return _check_host_header(request) is None


def _extract_supplied_token(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    if request.headers.get("x-sidecar-token"):
        return str(request.headers.get("x-sidecar-token") or "").strip()
    return ""


def _read_token_file_plain(path: Path) -> str:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    return ""


def _collect_loopback_tokens(
    bearer_token: str | None,
    manager: runtime_mod.SwarmManager | None = None,
) -> list[str]:
    accepted: list[str] = []
    for cand in (
        bearer_token,
        (os.environ.get("HERMES_A2A_HTTP_TOKEN") or "").strip() or None,
        manager.get_internal_token() if manager is not None else None,
    ):
        if cand and cand not in accepted:
            accepted.append(cand)
    if manager is not None:
        file_tok = _read_token_file_plain(manager.store.state_dir / "internal_token")
        if file_tok and file_tok not in accepted:
            accepted.append(file_tok)
    return accepted


def _check_auth(
    request: Request,
    token: str,
    manager: runtime_mod.SwarmManager | None = None,
) -> Response | None:
    """Mandatory default-deny auth + RFC 3986 loopback Host + CSRF Origin/Sec-Fetch-Site guard."""
    if (denied := _check_host_header(request)) is not None:
        return denied
    if (denied := _check_csrf_headers(request)) is not None:
        return denied
    supplied = _extract_supplied_token(request)
    if not supplied:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if token and hmac.compare_digest(supplied, token):
        return None
    if manager is not None and _is_loopback_request(request):
        accepted = _collect_loopback_tokens(token, manager)
        if any(hmac.compare_digest(supplied, tok) for tok in accepted):
            return None
    return JSONResponse({"error": "Unauthorized"}, status_code=401)


def _check_internal_auth(
    request: Request,
    manager: runtime_mod.SwarmManager,
    bearer_token: str,
) -> tuple[_InternalIdentity | None, Response | None]:
    """Authenticate `/internal/*` via scoped capability token or global `internal_token`; enforce loopback, CSRF, JSON Content-Type, and 403 on killed."""
    client_host = request.client.host if request.client else ""
    if not client_host or client_host not in _allowed_loopback_clients():
        return None, JSONResponse({"error": "Forbidden: loopback required"}, status_code=403)
    if (denied := _check_host_header(request)) is not None:
        return None, denied
    if (denied := _check_csrf_headers(request)) is not None:
        return None, denied
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if (denied := _check_json_content_type(request)) is not None:
            return None, denied

    supplied = _extract_supplied_token(request)
    if not supplied:
        return None, JSONResponse({"error": "Unauthorized"}, status_code=401)

    if supplied.startswith("cap_v1."):
        keys = _collect_loopback_tokens(bearer_token, manager)
        for skey in keys:
            cap = manager.store.verify_capability_token(supplied, skey)
            if cap is not None:
                if cap.get("killed"):
                    return None, JSONResponse(
                        {"error": f"Member '{cap.get('member_name')}' is killed"},
                        status_code=403,
                    )
                return _InternalIdentity(
                    is_scoped=True,
                    swarm_id=str(cap["swarm_id"]),
                    member_name=str(cap["member_name"]),
                    role=str(cap["role"]),
                ), None
        return None, JSONResponse({"error": "Unauthorized"}, status_code=401)

    accepted = _collect_loopback_tokens(bearer_token, manager)
    if not accepted or not any(hmac.compare_digest(supplied, tok) for tok in accepted):
        return None, JSONResponse({"error": "Unauthorized"}, status_code=401)
    return _InternalIdentity(is_scoped=False), None


async def _read_bounded_body(
    request: Request,
    max_bytes: int = _MAX_BODY_BYTES,
) -> tuple[bytes | None, Response | None]:
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            if int(cl_raw) > max_bytes:
                return None, JSONResponse({"error": "Request body too large"}, status_code=413)
        except ValueError:
            return None, JSONResponse({"error": "Invalid Content-Length"}, status_code=400)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            return None, JSONResponse({"error": "Request body too large"}, status_code=413)
        chunks.append(chunk)
    return b"".join(chunks), None


async def _read_json_body(request: Request) -> tuple[dict[str, Any] | None, Response | None]:
    raw_bytes, err_resp = await _read_bounded_body(request)
    if err_resp is not None:
        return None, err_resp
    assert raw_bytes is not None
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None, JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    if not isinstance(raw, dict):
        return None, JSONResponse({"error": "JSON body must be an object"}, status_code=400)
    return raw, None


def _extract_scope_hints(
    request: Request,
    body: dict[str, Any] | None = None,
) -> tuple[str | None, str | None, str | None]:
    qp = request.query_params
    hdrs = request.headers
    b = body or {}
    swarm_hint = (
        qp.get("swarm")
        or qp.get("swarmId")
        or hdrs.get("x-swarm-id")
        or b.get("swarmId")
        or b.get("swarm_id")
        or b.get("swarm")
    )
    conv_hint = (
        qp.get("conversationId")
        or qp.get("conversation_id")
        or hdrs.get("x-conversation-id")
        or b.get("conversationId")
        or b.get("conversation_id")
    )
    ws_hint = (
        qp.get("workspace")
        or qp.get("workspacePath")
        or hdrs.get("x-workspace-path")
        or b.get("workspacePath")
        or b.get("workspace")
    )
    return (
        str(swarm_hint).strip() if swarm_hint is not None and str(swarm_hint).strip() else None,
        str(conv_hint).strip() if conv_hint is not None and str(conv_hint).strip() else None,
        str(ws_hint).strip() if ws_hint is not None and str(ws_hint).strip() else None,
    )


_VALID_PLAN_STATES = frozenset({"queued", "active", "blocked", "review", "done", "failed"})
_PLAN_STATUS_ALIASES = {
    "running": "active",
    "working": "active",
    "in_progress": "active",
    "completed": "done",
    "complete": "done",
    "canceled": "done",
    "cancelled": "done",
    "killed": "done",
    "waiting": "queued",
    "pending": "queued",
    "input_required": "blocked",
    "auth_required": "blocked",
}
_DONE_POST_RE = re.compile(r"^(?:@[A-Za-z0-9_-]+[\s,:–—-]*)*(?:\*\*|\*|`|_)?\[done\]", re.IGNORECASE)
_SLICE_HEADER_RE = re.compile(r"^\[(?:ASSIGNED SLICE|SHARD INSTANCE|SYSTEM|TASK)[^\]]*\]\s*$", re.IGNORECASE)


def _normalize_plan_status(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in _VALID_PLAN_STATES:
        return s
    return _PLAN_STATUS_ALIASES.get(s, "")


_SWARM_PREAMBLE_STRIP_RE = re.compile(
    r"^You\s+are\s+[`'\"*]?[\w-]+[`'\"*]?\s+in\s+(?:this\s+)?(?:Hermes\s+)?swarm(?:\s+[`'\"*]?[\w-]+[`'\"*]?)?(?:\s*\([^)]*(?:\)|…|$))?[.:—–\-\s]*",
    re.IGNORECASE,
)
_OWNERSHIP_HDR_RE = re.compile(r"^(?:Ownership(?:\s*&\s*Locks)?|Rules|Constraints|Completion)\s*:?\s*$", re.IGNORECASE)


def _clean_assignment_title(raw_text: str | None, fallback: str) -> str:
    text = str(raw_text or "").strip()
    if not text:
        return fallback
    cleaned_lines: list[str] = []
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or _SLICE_HEADER_RE.match(ln) or _OWNERSHIP_HDR_RE.match(ln):
            continue
        ln = re.sub(r"^\s*(?:[-*]|#+)\s+", "", ln)
        ln = re.sub(r"\*\*([^*]+)\*\*", r"\1", ln)
        ln = ln.replace("`", "").replace("__", "")
        ln = _SWARM_PREAMBLE_STRIP_RE.sub("", ln).strip()
        if ln:
            cleaned_lines.append(ln)
    cand = cleaned_lines[0] if cleaned_lines else ""
    if not cand:
        return fallback
    cand = re.sub(r"^@[A-Za-z0-9_-]+[\s,:–—-]*", "", cand)
    cand = re.sub(
        r"^(?:you\s+(?:are|own|handle|drive|run|lead|manage)|your\s+(?:role|job|task|assignment|goal|focus)\s+is(?:\s+to)?|assignment\s*:|role\s*:|task\s*:)\s*",
        "",
        cand,
        flags=re.IGNORECASE,
    )
    cand = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", cand, maxsplit=1)[0]
    cand = re.sub(r"\s+", " ", cand).strip(" .:-–—")
    if not cand:
        return fallback
    if len(cand) > 110:
        cand = cand[:107].rstrip(" ,;:-") + "…"
    return cand


def _normalize_plan_for_snapshot(
    raw_plan: dict[str, Any] | None,
    *,
    members_out: list[dict[str, Any]],
    latest_task_by_worker: dict[str, dict[str, Any]],
    last_post_by: dict[str, dict[str, Any]],
    messages_out: list[dict[str, Any]],
    is_closed: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(raw_plan, dict):
        return None

    member_by_low = {str(m.get("name") or "").lower(): m for m in members_out if isinstance(m, dict) and m.get("name")}
    done_senders: set[str] = set()
    coord_briefs: dict[str, str] = {}
    last_non_ctrl: dict[str, Any] | None = None
    for msg in messages_out:
        if not isinstance(msg, dict) or isinstance(msg.get("control"), dict):
            continue
        last_non_ctrl = msg
        sender_low = str(msg.get("sender") or "").strip().lower()
        summary = str(msg.get("summary") or msg.get("text") or "").strip()
        if sender_low and _DONE_POST_RE.match(summary):
            done_senders.add(sender_low)
        if str(msg.get("senderRole") or "").lower() == models.Role.COORDINATOR.value:
            for ment in msg.get("mentions") or []:
                mlow = str(ment or "").strip().lower()
                if mlow and mlow not in coord_briefs:
                    coord_briefs[mlow] = summary

    has_working_worker = any(
        (not m.get("killed")) and m.get("status") == "working"
        for m in members_out
        if m.get("role") != models.Role.COORDINATOR.value
    )
    swarm_closed = bool(is_closed) or (
        not has_working_worker
        and last_non_ctrl is not None
        and str(last_non_ctrl.get("senderRole") or "").lower() == models.Role.COORDINATOR.value
        and bool(_DONE_POST_RE.match(str(last_non_ctrl.get("summary") or last_non_ctrl.get("text") or "")))
    )

    def _build_task_entry(task_key: str, raw_val: Any) -> dict[str, Any]:
        explicit_title = ""
        explicit_assignee = ""
        explicit_status = ""
        explicit_note = ""
        progress_val: Any = None
        if isinstance(raw_val, str):
            explicit_title = raw_val.strip()
        elif isinstance(raw_val, dict):
            explicit_title = str(raw_val.get("title") or raw_val.get("name") or raw_val.get("label") or "").strip()
            explicit_assignee = str(raw_val.get("assignee") or raw_val.get("worker") or "").strip().lstrip("@")
            explicit_status = _normalize_plan_status(raw_val.get("status") or raw_val.get("state"))
            explicit_note = str(raw_val.get("note") or raw_val.get("now") or "").strip()
            if "progress" in raw_val:
                progress_val = raw_val.get("progress")

        mem = (
            member_by_low.get(explicit_assignee.lower())
            if explicit_assignee
            else member_by_low.get(task_key.lower())
        )
        mname = str(mem.get("name") or "") if mem else ""
        assignee = explicit_assignee or mname
        trow = latest_task_by_worker.get(mname) if mname else None
        lp = last_post_by.get(mname) if mname else None

        if mem:
            if mname.lower() in done_senders or mem.get("killed"):
                status = "done"
            elif mem.get("status") == "working":
                status = "active"
            elif trow and trow.get("state") == models.TaskState.FAILED.value:
                status = "failed"
            elif trow and trow.get("state") in (
                models.TaskState.INPUT_REQUIRED.value,
                models.TaskState.AUTH_REQUIRED.value,
            ):
                status = "blocked"
            elif lp:
                status = "done" if swarm_closed else "review"
            elif trow and trow.get("state") == models.TaskState.COMPLETED.value:
                status = "done"
            else:
                status = explicit_status or "queued"
        else:
            status = explicit_status or "queued"

        title = explicit_title if (explicit_title and explicit_title.lower() != "task") else ""
        if not title and mem:
            title = _clean_assignment_title(mem.get("assignment") or coord_briefs.get(mname.lower()), "")
        if not title:
            title = task_key

        note = explicit_note
        if not note and mem:
            if mem.get("status") == "working" and mem.get("activity"):
                note = str(mem["activity"])
            elif lp:
                note = re.sub(r"^(?:@[A-Za-z0-9_-]+[\s,:–—-]*)+", "", str(lp.get("summary") or "")).strip()
            elif trow and trow.get("state") == models.TaskState.FAILED.value and trow.get("lastError"):
                note = str(trow["lastError"])[:180]

        entry: dict[str, Any] = {
            "title": title[:120],
            "status": status,
            "note": note[:200],
        }
        if assignee:
            entry["assignee"] = assignee
        if progress_val is not None:
            entry["progress"] = progress_val
        return entry

    norm_tasks: dict[str, dict[str, Any]] = {}
    raw_tasks = raw_plan.get("tasks")
    if isinstance(raw_tasks, dict):
        for raw_k, raw_v in raw_tasks.items():
            clean_k = str(raw_k or "").strip().lstrip("@")
            if clean_k:
                norm_tasks[clean_k] = _build_task_entry(clean_k, raw_v)
    elif isinstance(raw_tasks, list):
        for idx, item in enumerate(raw_tasks):
            if isinstance(item, dict):
                clean_k = str(
                    item.get("id")
                    or item.get("taskId")
                    or item.get("name")
                    or item.get("assignee")
                    or f"task-{idx + 1}"
                ).strip().lstrip("@")
                if clean_k:
                    norm_tasks[clean_k] = _build_task_entry(clean_k, item)
            elif isinstance(item, str) and item.strip():
                clean_k = item.strip().lstrip("@")
                norm_tasks[clean_k] = _build_task_entry(clean_k, None)

    for th in raw_plan.get("threads") or []:
        if not isinstance(th, dict):
            continue
        refs = th.get("tasks") if isinstance(th.get("tasks"), list) else (th.get("workstreams") or [])
        for raw_ref in refs:
            clean_ref = str(raw_ref or "").strip().lstrip("@")
            if clean_ref and clean_ref not in norm_tasks:
                norm_tasks[clean_ref] = _build_task_entry(clean_ref, None)

    out_plan = dict(raw_plan)
    out_plan["tasks"] = norm_tasks
    return out_plan


def _normalize_recent_tools(raw: Any, *, limit: int = 12) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[-limit:]:
        if not isinstance(item, dict):
            continue
        out.append({
            "name": str(item.get("name") or "tool"),
            "preview": str(item.get("preview") or ""),
            "status": str(item.get("status") or "ok"),
            "durationMs": int(item.get("durationMs") or 0),
            "at": str(item.get("at") or ""),
        })
    return out


def _task_to_summary_row(
    task: dict[str, Any],
    members_map: dict[str, Any],
    *,
    expiry_out: list[float] | None = None,
) -> dict[str, Any]:
    st = str(((task.get("status") or {}).get("state")) or "")
    meta = task.get("metadata") or {}
    wcfg = meta.get("workerConfig") or {}
    act = meta.get("liveActivity") or {}
    wname = str(wcfg.get("worker_name") or task.get("id") or "")
    member_rec = members_map.get(wname) if isinstance(members_map.get(wname), dict) else {}
    tool_calls = int(act.get("toolCalls") or 0)
    steps = int(act.get("steps") or (1 if tool_calls > 0 else 0))
    raw_cur = act.get("currentTool")
    current_tool: dict[str, Any] | None = None
    if st in models.ACTIVE_STATES and isinstance(raw_cur, dict) and raw_cur.get("name"):
        current_tool = {
            "name": str(raw_cur.get("name") or ""),
            "preview": str(raw_cur.get("preview") or ""),
            "startedAt": str(raw_cur.get("startedAt") or ""),
        }
    recent_tools = _normalize_recent_tools(act.get("recentTools"), limit=12)
    ended_at = act.get("endedAt") or (
        (task.get("status") or {}).get("timestamp") if st in models.TERMINAL_STATES else None
    )
    elapsed_ms = int(act.get("elapsedMs") or 0)
    if elapsed_ms <= 0:
        elapsed_ms = runtime_mod._elapsed_ms(act.get("startedAt") or meta.get("createdAt"), ended_at=ended_at)
    llm_active_ms = int(act.get("llmActiveMs") or 0)
    tps_ms = llm_active_ms if llm_active_ms >= 250 else elapsed_ms

    eff_model = wcfg.get("model") or meta.get("resolvedModel") or act.get("model") or member_rec.get("model")
    eff_provider = wcfg.get("provider") or meta.get("resolvedProvider") or member_rec.get("provider")
    if not eff_model or not eff_provider:
        for art in reversed(task.get("artifacts") or []):
            if isinstance(art, dict) and str(art.get("name") or "").startswith("usage_and_session"):
                for part in art.get("parts") or []:
                    if isinstance(part, dict) and isinstance(part.get("data"), dict):
                        eff_model = eff_model or part["data"].get("model")
                        eff_provider = eff_provider or part["data"].get("provider")
    raw_stored_tokens = meta.get("tokens") if isinstance(meta.get("tokens"), dict) else {}
    need_db_tokens = (
        int(raw_stored_tokens.get("cachedInput") or raw_stored_tokens.get("cacheRead") or 0) == 0
        or int(raw_stored_tokens.get("total") or 0) == 0
    )
    hermes_sid = act.get("hermesSessionId") or member_rec.get("sessionId")
    db_tokens_hit: dict[str, Any] = {}
    if (not eff_model or not eff_provider or need_db_tokens) and hermes_sid:
        task_id_str = str(task.get("id") or "")
        sid_str = str(hermes_sid)
        memo_key = (str(store.default_hermes_home()), task_id_str, sid_str)
        now_m = time.monotonic()
        db_model_hit: str | None = None
        db_prov_hit: str | None = None
        cache_hit = False
        with _TASK_SESSION_META_LOCK:
            cached_meta = _TASK_SESSION_META_CACHE.get(memo_key)
            if cached_meta is not None and now_m < cached_meta[3]:
                _TASK_SESSION_META_CACHE.move_to_end(memo_key)
                db_model_hit, db_prov_hit, db_tokens_hit, cached_exp_m = cached_meta
                if expiry_out is not None and math.isfinite(cached_exp_m):
                    expiry_out.append(cached_exp_m)
                cache_hit = True
        if not cache_hit:
            db_toks, _, db_extra = runtime_mod._query_hermes_session_stats(
                sid_str,
                model=eff_model,
                provider=eff_provider,
                base_url=wcfg.get("base_url"),
            )
            db_model_hit = db_extra.get("model")
            db_prov_hit = db_extra.get("billingProvider")
            db_tokens_hit = dict(db_toks or {})
            is_terminal_task = st in models.TERMINAL_STATES
            if is_terminal_task or (db_model_hit and db_prov_hit and int(db_tokens_hit.get("total") or 0) > 0):
                expires_m = float("inf")
            else:
                expires_m = now_m + _TASK_SESSION_META_ACTIVE_TTL_S
                if expiry_out is not None:
                    expiry_out.append(expires_m)
            with _TASK_SESSION_META_LOCK:
                _TASK_SESSION_META_CACHE[memo_key] = (db_model_hit, db_prov_hit, dict(db_tokens_hit), expires_m)
                _TASK_SESSION_META_CACHE.move_to_end(memo_key)
                while len(_TASK_SESSION_META_CACHE) > _TASK_SESSION_META_CACHE_MAX:
                    _TASK_SESSION_META_CACHE.popitem(last=False)
        eff_model = eff_model or db_model_hit
        eff_provider = eff_provider or db_prov_hit

    ctx_limit = runtime_mod._resolve_context_limit(eff_model, eff_provider, wcfg.get("base_url"))
    stored_norm = runtime_mod._normalize_tokens_dict(raw_stored_tokens, context_limit=ctx_limit)
    if db_tokens_hit:
        db_norm = runtime_mod._normalize_tokens_dict(db_tokens_hit, context_limit=ctx_limit)
        eff_limit = max(ctx_limit, int(stored_norm.get("contextLimit") or 0), int(db_norm.get("contextLimit") or 0))
        tokens = runtime_mod._normalize_tokens_dict(
            {
                "pureInput": max(int(stored_norm.get("pureInput") or 0), int(db_norm.get("pureInput") or 0)),
                "cachedInput": max(int(stored_norm.get("cachedInput") or 0), int(db_norm.get("cachedInput") or 0)),
                "cacheWrite": max(int(stored_norm.get("cacheWrite") or 0), int(db_norm.get("cacheWrite") or 0)),
                "output": max(int(stored_norm.get("output") or 0), int(db_norm.get("output") or 0)),
                "reasoning": max(int(stored_norm.get("reasoning") or 0), int(db_norm.get("reasoning") or 0)),
                "contextUsed": max(int(stored_norm.get("contextUsed") or 0), int(db_norm.get("contextUsed") or 0)),
                "contextLimit": eff_limit,
            },
            context_limit=eff_limit,
        )
    else:
        tokens = stored_norm
    tps = float(act.get("tps") if act.get("tps") is not None else runtime_mod._compute_tps(tokens["output"], tps_ms))
    if tps <= 0.0 and tokens["output"] > 0 and tps_ms > 0:
        tps = runtime_mod._compute_tps(tokens["output"], tps_ms)
    cost_raw = meta.get("costUsd")
    cost_usd = round(float(cost_raw), 6) if cost_raw is not None else None
    return {
        "taskId": task.get("id"),
        "contextId": task.get("contextId"),
        "state": st,
        "role": wcfg.get("role") or models.Role.WORKER.value,
        "tier": 2,
        "workerName": wname,
        "name": wname,
        "model": eff_model,
        "provider": eff_provider,
        "workdir": wcfg.get("workdir"),
        "worktreePath": meta.get("worktreePath"),
        "worktreeBranch": meta.get("worktreeBranch"),
        "createdAt": meta.get("createdAt"),
        "endedAt": act.get("endedAt"),
        "lastEventAt": act.get("lastEventAt") or act.get("startedAt") or meta.get("createdAt"),
        "steps": steps,
        "toolCalls": tool_calls,
        "lastTool": act.get("lastTool"),
        "currentTool": current_tool,
        "recentTools": recent_tools,
        "lastTextPreview": act.get("lastTextPreview") or "",
        "lastError": act.get("lastError") or "",
        "hermesSessionId": hermes_sid,
        "tokens": tokens,
        "tps": tps,
        "elapsedMs": elapsed_ms,
        "llmActiveMs": llm_active_ms,
        "costUsd": cost_usd,
        "assignment": member_rec.get("assignment") or "",
    }


def _extract_token_economy(tok: dict[str, Any]) -> tuple[int, int, int, int, int, float]:
    """Return `(pure_input, cached_input, cache_write, output, total_processed, context_pct)` from a token dict."""
    raw_in = int(tok.get("input") or 0)
    pure_in = int(
        tok["pureInput"]
        if tok.get("pureInput") is not None
        else (tok["uncachedInput"] if tok.get("uncachedInput") is not None else raw_in)
    )
    cached_in = int(
        tok["cachedInput"]
        if tok.get("cachedInput") is not None
        else (tok.get("cacheRead") or 0)
    )
    cache_write = int(tok.get("cacheWrite") or 0)
    out_tok = int(tok.get("output") or 0)
    tot_proc = int(
        tok["totalProcessed"]
        if tok.get("totalProcessed") is not None
        else (tok.get("total") or (pure_in + cached_in + cache_write + out_tok))
    )
    ctx_used = int(tok.get("contextUsed") or 0)
    ctx_limit = int(tok.get("contextLimit") or 0)
    if tok.get("contextPct") is not None:
        ctx_pct = float(tok.get("contextPct") or 0.0)
    elif ctx_limit > 0 and ctx_used > 0:
        ctx_pct = (ctx_used / ctx_limit) * 100.0
    else:
        ctx_pct = 0.0
    return pure_in, cached_in, cache_write, out_tok, tot_proc, ctx_pct


def _aggregate_tasks_tokens(rows: list[dict[str, Any]], *, context_limit: int = 0) -> dict[str, Any]:
    """Aggregate monotonic cumulative tokens across a worker's task rows, deduping shared Hermes sessions by max."""
    if not rows:
        return runtime_mod._normalize_tokens_dict({}, context_limit=context_limit)
    grouped: dict[str, dict[str, int]] = {}
    eff_limit = max(0, int(context_limit or 0))
    latest_ctx_used = 0
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        tok = row.get("tokens") if isinstance(row.get("tokens"), dict) else {}
        pure_in, cached_in, cw_in, out_tok, _, _ = _extract_token_economy(tok)
        reas = int(tok.get("reasoning") or 0)
        eff_limit = max(eff_limit, int(tok.get("contextLimit") or 0))
        if idx == 0:
            latest_ctx_used = max(0, int(tok.get("contextUsed") or 0))
        hsid = str(row.get("hermesSessionId") or "").strip()
        tid = str(row.get("taskId") or idx)
        gkey = f"hsid:{hsid}" if hsid else f"task:{tid}"
        cur = grouped.setdefault(gkey, {"pure": 0, "cached": 0, "cw": 0, "out": 0, "reas": 0})
        cur["pure"] = max(cur["pure"], pure_in)
        cur["cached"] = max(cur["cached"], cached_in)
        cur["cw"] = max(cur["cw"], cw_in)
        cur["out"] = max(cur["out"], out_tok)
        cur["reas"] = max(cur["reas"], reas)
    return runtime_mod._normalize_tokens_dict(
        {
            "pureInput": sum(g["pure"] for g in grouped.values()),
            "cachedInput": sum(g["cached"] for g in grouped.values()),
            "cacheWrite": sum(g["cw"] for g in grouped.values()),
            "output": sum(g["out"] for g in grouped.values()),
            "reasoning": sum(g["reas"] for g in grouped.values()),
            "contextUsed": latest_ctx_used,
            "contextLimit": eff_limit,
        },
        context_limit=eff_limit,
    )


def compute_swarm_telemetry(
    members_out: list[dict[str, Any]],
    *,
    task_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute swarm-wide live telemetry rollup across Tier-2 workers, orphan tasks, and Tier-3 subagents."""
    active_workers = 0
    waiting_workers = 0
    killed_workers = 0
    subagent_count = 0
    total_steps = 0
    total_tool_calls = 0
    total_tokens = 0
    pure_input_tokens = 0
    cached_input_tokens = 0
    cache_write_tokens = 0
    output_tokens = 0
    total_output_for_tps = 0
    total_elapsed_ms_for_tps = 0
    live_tps = 0.0
    cost_sum = 0.0
    has_cost = False
    compaction_warning_count = 0
    seen_sub_ids: set[str] = set()
    seen_worker_names_low: set[str] = set()

    for m in members_out:
        if not isinstance(m, dict):
            continue
        m_name_low = str(m.get("name") or "").strip().lower()
        if m_name_low:
            seen_worker_names_low.add(m_name_low)
        role = str(m.get("role") or "").strip().lower()
        subs = m.get("subagents") if isinstance(m.get("subagents"), list) else []
        subagent_count += len(subs)
        total_steps += int(m.get("steps") or 0)
        total_tool_calls += int(m.get("toolCalls") or 0)
        tok = m.get("tokens") if isinstance(m.get("tokens"), dict) else {}
        m_pure, m_cached, m_cw, m_out, m_tot, m_ctx_pct = _extract_token_economy(tok)
        pure_input_tokens += m_pure
        cached_input_tokens += m_cached
        cache_write_tokens += m_cw
        output_tokens += m_out
        total_tokens += m_tot
        if m_ctx_pct >= 70.0:
            compaction_warning_count += 1
        llm_ms = int(m.get("llmActiveMs") or 0)
        el_ms = llm_ms if llm_ms >= 250 else int(m.get("elapsedMs") or 0)
        if m_out > 0 and el_ms > 0:
            total_output_for_tps += m_out
            total_elapsed_ms_for_tps += el_ms
        if m.get("costUsd") is not None:
            has_cost = True
            cost_sum += float(m["costUsd"])

        for s in subs:
            if not isinstance(s, dict):
                continue
            sid_key = str(s.get("id") or "").strip()
            if sid_key:
                if sid_key in seen_sub_ids:
                    continue
                seen_sub_ids.add(sid_key)
            if s.get("includedInParent"):
                continue
            stok = s.get("tokens") if isinstance(s.get("tokens"), dict) else {}
            s_pure, s_cached, s_cw, s_out, s_tot, s_ctx_pct = _extract_token_economy(stok)
            pure_input_tokens += s_pure
            cached_input_tokens += s_cached
            cache_write_tokens += s_cw
            output_tokens += s_out
            total_tokens += s_tot
            if s_ctx_pct >= 70.0:
                compaction_warning_count += 1
            s_llm = int(s.get("llmActiveMs") or 0)
            s_el = s_llm if s_llm >= 250 else int(s.get("elapsedMs") or 0)
            if s_out > 0 and s_el > 0:
                total_output_for_tps += s_out
                total_elapsed_ms_for_tps += s_el

        if role in (models.Role.COORDINATOR.value, models.Role.PRIMARY.value):
            continue
        if m.get("killed"):
            killed_workers += 1
        elif m.get("status") == "working":
            active_workers += 1
            live_tps += float(m.get("tps") or 0.0)
        else:
            waiting_workers += 1

    if task_rows:
        orphan_by_worker: dict[str, list[dict[str, Any]]] = {}
        for row in task_rows:
            if not isinstance(row, dict):
                continue
            wn = str(row.get("workerName") or "").strip().lower()
            if not wn or wn in seen_worker_names_low:
                continue
            orphan_by_worker.setdefault(wn, []).append(row)
        for orows in orphan_by_worker.values():
            otok = _aggregate_tasks_tokens(orows)
            o_pure, o_cached, o_cw, o_out, o_tot, _ = _extract_token_economy(otok)
            pure_input_tokens += o_pure
            cached_input_tokens += o_cached
            cache_write_tokens += o_cw
            output_tokens += o_out
            total_tokens += o_tot
            total_steps += sum(int(r.get("steps") or 0) for r in orows)
            total_tool_calls += sum(int(r.get("toolCalls") or 0) for r in orows)
            for r in orows:
                if r.get("costUsd") is not None:
                    has_cost = True
                    cost_sum += float(r["costUsd"])
                r_out = int((r.get("tokens") or {}).get("output") or 0)
                r_el = int(r.get("llmActiveMs") or 0)
                if r_el < 250:
                    r_el = int(r.get("elapsedMs") or 0)
                if r_out > 0 and r_el > 0:
                    total_output_for_tps += r_out
                    total_elapsed_ms_for_tps += r_el

    new_tokens = pure_input_tokens + output_tokens
    total_input_for_cache = pure_input_tokens + cached_input_tokens
    cache_hit_rate = round(cached_input_tokens / total_input_for_cache, 4) if total_input_for_cache > 0 else 0.0
    low_cache_hit_alert = bool(total_input_for_cache > 50_000 and cache_hit_rate < 0.25)
    avg_tps = runtime_mod._compute_tps(total_output_for_tps, total_elapsed_ms_for_tps)
    return {
        "activeWorkers": active_workers,
        "waitingWorkers": waiting_workers,
        "killedWorkers": killed_workers,
        "subagentCount": subagent_count,
        "totalSteps": total_steps,
        "totalToolCalls": total_tool_calls,
        "totalTokens": total_tokens,
        "totalProcessedTokens": total_tokens,
        "pureInputTokens": pure_input_tokens,
        "cachedInputTokens": cached_input_tokens,
        "cacheWriteTokens": cache_write_tokens,
        "outputTokens": output_tokens,
        "newTokens": new_tokens,
        "cacheHitRate": cache_hit_rate,
        "compactionWarningCount": compaction_warning_count,
        "lowCacheHitAlert": low_cache_hit_alert,
        "avgTps": avg_tps,
        "liveTps": round(live_tps, 1),
        "totalCostUsd": round(cost_sum, 6) if has_cost else None,
    }


def _member_status_for_ui(raw_state: str, *, killed: bool) -> str:
    if killed or raw_state == models.MemberState.KILLED.value:
        return "killed"
    if raw_state in (models.MemberState.WORKING.value, "running", "active"):
        return "working"
    return "waiting"


def _pick_narrator(members_out: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Select the highest-ranked live narrator, or newest killed narrator if none live."""
    candidates = [
        m for m in members_out
        if m.get("narrator") or (m.get("role") != models.Role.COORDINATOR.value and str(m.get("name") or "").lower().startswith("narrator"))
    ]
    if not candidates:
        return None
    def _rank(m: dict[str, Any]) -> tuple[int, int, str]:
        killed = bool(m.get("killed"))
        st = str(m.get("status") or "")
        if not killed:
            tier = 0 if st == "working" else 1
        else:
            tier = 2
        return (tier, -(int(m.get("lastPostSeq") or 0)), str(m.get("name") or ""))
    candidates.sort(key=_rank)
    return candidates[0]


def _compute_observer_rev_sig(
    manager: runtime_mod.SwarmManager,
    sid: str,
    runtime: runtime_mod.SwarmRuntime,
    *,
    ag_transcript_paths: tuple[Path, ...] = (),
) -> tuple[Any, ...]:
    """O(1) SQLite DB revision + runtime fingerprint signature for exact ETag short-circuiting."""
    rev, lifecycle, updated_at = manager.store.get_revision(sid)
    return (
        rev,
        lifecycle,
        updated_at,
        _url_hosts_sig(),
        (
            _env_flag("SWARM_OVERVIEW", True),
            _env_flag("SWARM_GRAPH_TAB", True),
            _env_flag("SWARM_RAW_TAB", True),
            (os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip(),
            (os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR") or "").strip(),
        ),
        runtime.get_observer_state_fingerprint(),
        tuple((str(p), _stat_sig_triple(p)) for p in ag_transcript_paths),
    )


def try_fast_unchanged_snapshot(
    manager: runtime_mod.SwarmManager,
    swarm_id: str,
    *,
    conv_id: str = "",
    known_etag: str = "",
    include_raw: bool = True,
) -> dict[str, Any] | None:
    """O(1) DB-revision ETag fast path without building full snapshot or JSON raw blobs."""
    known_clean = str(known_etag or "").strip().strip('"')
    if not known_clean or "|" not in known_clean:
        return None
    sid = store.sanitize_swarm_id(swarm_id) or "default"
    if not known_clean.startswith(f"{sid}|"):
        return None
    known_digest = known_clean.rsplit("|", 1)[-1]
    paths = manager.store.paths(sid)
    cache_key = (str(paths.swarm_dir), sid)
    with _OBSERVER_ETAG_CACHE_LOCK:
        cached = _OBSERVER_ETAG_CACHE.get(cache_key)
        if cached is not None:
            _OBSERVER_ETAG_CACHE.move_to_end(cache_key)
    if cached is None:
        return None
    expected_digest = cached.get("etagDigestR1") if include_raw else cached.get("etagDigestR0")
    if not expected_digest or expected_digest != known_digest:
        return None
    if time.monotonic() >= float(cached.get("nextExpiryMono") or 0.0):
        return None

    for lookup_cids, lookup_prim in cached.get("agMissingLookups") or ():
        _, newly_found = runtime_mod._resolve_antigravity_transcript_file(
            list(lookup_cids),
            primary_cid=lookup_prim,
        )
        if newly_found is not None:
            return None

    runtime = manager.get_runtime(sid)
    cur_sig = _compute_observer_rev_sig(
        manager,
        sid,
        runtime,
        ag_transcript_paths=tuple(cached.get("agTranscriptPaths") or ()),
    )
    if cur_sig != cached.get("sig"):
        return None

    clean_conv = str(conv_id or "").strip()
    member_map = cached.get("memberByConv") if isinstance(cached.get("memberByConv"), dict) else {}
    member_obj = member_map.get(clean_conv) if clean_conv else None
    member_name = str(member_obj or "")
    expected_etag = f"{sid}|{member_name}|{known_digest}"
    if known_clean != expected_etag:
        return None

    body: dict[str, Any] = {
        "unchanged": True,
        "swarm": sid,
        "member": member_obj,
        "etag": expected_etag,
        "primaryConversationId": cached.get("primaryConversationId") or clean_conv or None,
        "conversationIds": list(cached.get("conversationIds") or []),
    }
    if cached.get("coordinatorConversationId"):
        body["coordinatorConversationId"] = cached["coordinatorConversationId"]
    return body


def build_observer_snapshot(
    manager: runtime_mod.SwarmManager,
    swarm_id: str,
    *,
    member: str = "",
    known_etag: str = "",
    include_raw: bool = True,
) -> dict[str, Any]:
    """Build a read-only v2 observer snapshot backed by SQLite WAL with O(1) revision ETag."""
    sid = store.sanitize_swarm_id(swarm_id) or "default"
    paths = manager.store.paths(sid)
    runtime = manager.get_runtime(sid)
    rev_before, life_before, _ = manager.store.get_revision(sid)
    if str(life_before or "active") == "active":
        try:
            manager.reconcile_antigravity_subagents(sid)
        except Exception:
            pass
    rt_fp_before = runtime.get_observer_state_fingerprint()
    meta = manager.store.read_meta(sid) or models.default_swarm_meta(sid)
    board = manager.board_service.read_board(sid)
    raw_tasks = runtime.get_task_snapshots()

    members_map = board.get("members") if isinstance(board.get("members"), dict) else {}
    task_meta_expiries: list[float] = []
    task_rows = [_task_to_summary_row(t, members_map, expiry_out=task_meta_expiries) for t in raw_tasks]
    latest_task_by_worker: dict[str, dict[str, Any]] = {}
    tasks_by_worker: dict[str, list[dict[str, Any]]] = {}
    for row in task_rows:
        wn = str(row.get("workerName") or "")
        if wn:
            tasks_by_worker.setdefault(wn, []).append(row)
            if wn not in latest_task_by_worker:
                latest_task_by_worker[wn] = row

    killed_workers = {
        str(mname).strip().lower()
        for mname, mrec in members_map.items()
        if isinstance(mrec, dict) and (
            bool(mrec.get("killed")) or str(mrec.get("state") or "").strip().lower() == models.MemberState.KILLED.value
        )
    }
    killed_workers.update(getattr(runtime, "_killed_workers", ()))
    active_tasks = [
        r for r in task_rows
        if r["state"] in models.ACTIVE_STATES
        and str(r.get("workerName") or "").strip().lower() not in killed_workers
    ]
    recent_completed = [
        r for r in task_rows
        if r["state"] in models.TERMINAL_STATES
    ][:30]

    # Channels: non-main channels (plus #general when defined alongside non-main channels).
    raw_channels = board.get("channels") if isinstance(board.get("channels"), dict) else {}
    channels_out: list[dict[str, Any]] = []
    general_entry: dict[str, Any] | None = None
    for ch_key, crec in sorted(raw_channels.items()):
        if not isinstance(crec, dict):
            continue
        disp = board_mod.channel_display_name(ch_key)
        is_general = str(ch_key).strip().lstrip("#").lower() == "general"
        entry_ch = {
            "name": "general" if is_general else disp,
            "topic": str(crec.get("topic") or crec.get("description") or ""),
            "createdBy": str(crec.get("createdBy") or "coordinator"),
            "created_by": str(crec.get("createdBy") or "coordinator"),
            "archived": bool(crec.get("archived", False)),
            "subscribers": list(crec.get("subscribers") or []),
        }
        if disp == "main":
            if is_general:
                general_entry = entry_ch
            continue
        channels_out.append(entry_ch)
    if channels_out and general_entry is not None:
        channels_out.insert(0, general_entry)

    # Normalize messages oldest-first with channel mention + via_channel expansion.
    raw_msgs = [m for m in (board.get("messages") or []) if isinstance(m, dict)]
    raw_msgs.sort(key=lambda m: int(m.get("seq") or 0))
    head = manager.board_service.head_seq(board)

    posts_count: dict[str, int] = {}
    control_posts_count: dict[str, int] = {}
    last_post_by: dict[str, dict[str, Any]] = {}
    last_control_by: dict[str, dict[str, Any]] = {}
    explicit_read_seqs: dict[str, set[int]] = {}
    messages_out: list[dict[str, Any]] = []
    for m in raw_msgs:
        seq = int(m.get("seq") or 0)
        sender = str(m.get("sender") or "worker")
        disp_ch = board_mod.channel_display_name(m.get("channel"))
        summary = str(m.get("summary") or "")
        details = str(m.get("details") or "")
        full_text = f"{summary}\n\n{details}" if (summary and details and details != summary) else (details or summary)
        raw_mentions = [str(x).strip().lstrip("@") for x in (m.get("mentions") or []) if str(x).strip()]
        is_all = any(x.lower() == "all" for x in raw_mentions)
        mentions = [x for x in raw_mentions if x.lower() != "all"]
        ch_mentions_disp = [
            board_mod.channel_display_name(c)
            for c in (m.get("channelMentions") or [])
            if board_mod.channel_display_name(c) != "main"
        ]
        via_channel: list[str] = []
        if ch_mentions_disp:
            for mname, mrec in members_map.items():
                if not isinstance(mrec, dict) or mname == sender or mname in mentions:
                    continue
                eff = board_mod.effective_member_channels(mrec.get("role"), mrec.get("channels"), mname)
                if "*" in eff or any(f"#{c}" in eff for c in ch_mentions_disp):
                    via_channel.append(mname)

        ts_iso = str(m.get("createdAt") or "")
        ts_ms = _iso_to_epoch_ms(ts_iso)
        entry: dict[str, Any] = {
            "seq": seq,
            "id": m.get("id"),
            "agent": sender,
            "sender": sender,
            "senderRole": m.get("senderRole") or models.Role.WORKER.value,
            "senderTier": int(m.get("senderTier") or 2),
            "kind": m.get("kind") or m.get("type") or models.MessageType.POST.value,
            "type": m.get("type") or models.MessageType.POST.value,
            "text": full_text,
            "summary": summary,
            "details": details,
            "files": list(m.get("files") or []),
            "refs": list(m.get("refs") or []),
            "status": m.get("status") or "open",
            "mentions": mentions,
            "all": is_all,
            "replyTo": m.get("replyTo"),
            "time": ts_iso,
            "ts": ts_ms,
        }
        if disp_ch != "main":
            entry["channel"] = disp_ch
        if ch_mentions_disp:
            entry["channelMentions"] = ch_mentions_disp
            entry["channel_mentions"] = ch_mentions_disp
            entry["viaChannel"] = via_channel
            entry["via_channel"] = via_channel
        if isinstance(m.get("control"), dict):
            entry["control"] = m["control"]
            control_posts_count[sender] = control_posts_count.get(sender, 0) + 1
            last_control_by[sender] = entry
        else:
            posts_count[sender] = posts_count.get(sender, 0) + 1
            last_post_by[sender] = entry
            for rb in m.get("readBy") or []:
                rb_low = str(rb or "").strip().lower()
                if rb_low:
                    explicit_read_seqs.setdefault(rb_low, set()).add(seq)
        messages_out.append(entry)

    # Members list for hive.js & app.js
    now_ms = int(time.time() * 1000)
    now_mono = time.monotonic()
    earliest_expiry_ms: int | None = None
    ag_watch_map: dict[str, tuple[int, int, int, int] | None] = {}
    ag_missing_lookups: list[tuple[tuple[str, ...], str | None]] = []
    subagents_map = board.get("subagents") if isinstance(board.get("subagents"), dict) else {}
    members_out: list[dict[str, Any]] = []
    unseen_by: dict[str, list[int]] = {}
    system_attention: list[dict[str, Any]] = []
    stuck_keys: list[str] = []
    raw_task_by_id = {str(t.get("id") or ""): t for t in raw_tasks if isinstance(t, dict) and t.get("id")}

    effective_members_map: dict[str, dict[str, Any]] = {
        str(k): dict(v)
        for k, v in members_map.items()
        if isinstance(v, dict)
    }
    discovered_coord_cid: str | None = None
    for name, mem in effective_members_map.items():
        if not isinstance(mem, dict):
            continue
        eff_runtime = str(mem.get("runtime") or "").strip().lower()
        role = models.normalize_member_role(mem.get("role"), runtime=eff_runtime or "hermes")
        is_coord = role == models.Role.COORDINATOR.value
        if not eff_runtime:
            eff_runtime = "antigravity" if is_coord else "hermes"
        is_antigravity = is_coord or eff_runtime == "antigravity"
        killed = bool(mem.get("killed")) or str(mem.get("state") or "").lower() == models.MemberState.KILLED.value
        trow = latest_task_by_worker.get(name) if not is_antigravity else None
        ui_status = _member_status_for_ui(str(mem.get("state") or ""), killed=killed)
        if not killed and trow:
            if trow["state"] in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value):
                ui_status = "working"
            elif trow["state"] in models.TERMINAL_STATES and ui_status == "working":
                ui_status = "waiting"

        activity = ""
        activity_kind = ""
        cur_tool = (trow or {}).get("currentTool") if ui_status == "working" else None
        if ui_status == "working" and trow:
            if cur_tool and cur_tool.get("name"):
                prev_txt = str(cur_tool.get("preview") or "").strip()
                activity = f"Running {cur_tool['name']}({prev_txt})" if prev_txt else f"Running {cur_tool['name']}"
                activity_kind = "tool"
            elif trow.get("lastTool"):
                activity = f"Running {trow['lastTool']}"
                activity_kind = "tool"
            elif trow.get("lastTextPreview"):
                activity = str(trow["lastTextPreview"])[-180:]
                activity_kind = "thinking"

        is_role_worker = role in (models.Role.MONITOR.value, models.Role.NARRATOR.value) or bool(_ROLE_WORKER_RE.match(name))
        conv_id = (meta.get("coordinatorConversationId") or mem.get("conversationId") or "") if is_coord else (mem.get("conversationId") or "")
        eff_chs = board_mod.effective_member_channels(role, mem.get("channels"), name)
        disp_chs = ["*" if c == "*" else board_mod.channel_display_name(c) for c in eff_chs]
        last_read = int(mem.get("lastReadSeq") or 0)
        vis_unread, unseen_seqs = board_mod.compute_visible_unread(name, mem, raw_msgs, raw_channels)
        unseen_by[name] = unseen_seqs
        wait_since_raw = mem.get("waitSince")
        try:
            wait_since_seq = int(wait_since_raw) if wait_since_raw is not None else 0
        except (TypeError, ValueError):
            wait_since_seq = 0

        lp = last_post_by.get(name) or last_control_by.get(name)
        lp_seq = max(int(lp["seq"]) if lp else 0, int(mem.get("lastPostSeq") or 0))
        latest_mention_seq = 0
        for m_entry in messages_out:
            if isinstance(m_entry.get("control"), dict):
                continue
            if str(m_entry.get("sender") or "").lower() == name.lower():
                continue
            m_seq = int(m_entry.get("seq") or 0)
            m_ments = [str(x).lower() for x in (m_entry.get("mentions") or [])]
            if m_entry.get("all") or name.lower() in m_ments or name.lower() in [str(x).lower() for x in (m_entry.get("viaChannel") or [])]:
                if m_seq > latest_mention_seq:
                    latest_mention_seq = m_seq
        replied = bool(latest_mention_seq == 0 or lp_seq > latest_mention_seq)
        reply_ask = latest_mention_seq if not replied else None

        member_failure: dict[str, Any] | None = None
        if not killed and trow and trow.get("state") == models.TaskState.FAILED.value and ui_status != "working":
            raw_t = raw_task_by_id.get(str(trow.get("taskId") or "")) or {}
            t_meta_fail = (raw_t.get("metadata") or {}).get("failure")
            err_txt = str((t_meta_fail or {}).get("text") if isinstance(t_meta_fail, dict) else trow.get("lastError") or "")
            ended_ms = _iso_to_epoch_ms(trow.get("endedAt") or (t_meta_fail or {}).get("since") if isinstance(t_meta_fail, dict) else None)
            if (now_ms - ended_ms) >= STEP_ERROR_SETTLE_MS or isinstance(t_meta_fail, dict):
                f_kind = (
                    str(t_meta_fail.get("kind"))
                    if isinstance(t_meta_fail, dict) and t_meta_fail.get("kind")
                    else ("quota" if QUOTA_RE.search(err_txt) else "error")
                )
                member_failure = {"kind": f_kind, "text": err_txt[:300], "since": ended_ms}
                system_attention.append({
                    "id": f"fail:{name}:{trow.get('taskId') or ended_ms}",
                    "kind": f_kind,
                    "member": name,
                    "conversation_id": conv_id or "",
                    "text": f"@{name} {f_kind}: {err_txt[:140]}" if err_txt else f"@{name} {f_kind}",
                    "detail": err_txt[:300],
                    "since": ended_ms,
                })
            else:
                settle_at = ended_ms + STEP_ERROR_SETTLE_MS
                if earliest_expiry_ms is None or settle_at < earliest_expiry_ms:
                    earliest_expiry_ms = settle_at

        raw_subs = list(mem.get("subagents") or subagents_map.get(name) or [])
        if not killed and ui_status == "working" and trow:
            cand_ts = [
                (cur_tool or {}).get("startedAt"),
                trow.get("lastEventAt"),
                mem.get("lastHeartbeatAt"),
                mem.get("updatedAt"),
                trow.get("createdAt"),
            ]
            has_fresh_working_sub = False
            fresh_sub_expiry_ms: int | None = None
            for s in raw_subs:
                if not isinstance(s, dict):
                    continue
                if str(s.get("status") or s.get("state") or "") == "working":
                    sub_ts = s.get("updatedAt")
                    if sub_ts:
                        cand_ts.append(sub_ts)
                        sub_updated_ms = _iso_to_epoch_ms(sub_ts)
                        if (now_ms - sub_updated_ms) < STUCK_MS:
                            has_fresh_working_sub = True
                            sub_exp_ms = sub_updated_ms + STUCK_MS
                            if fresh_sub_expiry_ms is None or sub_exp_ms < fresh_sub_expiry_ms:
                                fresh_sub_expiry_ms = sub_exp_ms
                    else:
                        has_fresh_working_sub = True
            act_ms_list = [_iso_to_epoch_ms(ts_v) for ts_v in cand_ts if ts_v]
            act_ms = max(act_ms_list) if act_ms_list else now_ms
            if not has_fresh_working_sub and (now_ms - act_ms) >= STUCK_MS:
                stuck_keys.append(f"{name}:{act_ms}")
                system_attention.append({
                    "id": f"stuck:{name}:{act_ms}",
                    "kind": "stuck",
                    "member": name,
                    "conversation_id": conv_id or "",
                    "text": f"@{name} has been working without progress for {int((now_ms - act_ms) // 60000)}m",
                    "detail": activity or "",
                    "since": act_ms,
                })
            elif has_fresh_working_sub:
                sub_deadline = fresh_sub_expiry_ms if fresh_sub_expiry_ms is not None else (now_ms + STUCK_MS)
                if earliest_expiry_ms is None or sub_deadline < earliest_expiry_ms:
                    earliest_expiry_ms = sub_deadline
            else:
                stuck_at = act_ms + STUCK_MS
                if earliest_expiry_ms is None or stuck_at < earliest_expiry_ms:
                    earliest_expiry_ms = stuck_at
        member_subs: list[dict[str, Any]] = []
        for s in raw_subs:
            if not isinstance(s, dict):
                continue
            sub_tok_raw = s.get("tokens") if isinstance(s.get("tokens"), dict) else {}
            sub_in = int(sub_tok_raw.get("input") or sub_tok_raw.get("input_tokens") or 0)
            sub_out = int(sub_tok_raw.get("output") or sub_tok_raw.get("output_tokens") or 0)
            sub_pure = int(
                sub_tok_raw["pureInput"]
                if sub_tok_raw.get("pureInput") is not None
                else (sub_tok_raw["uncachedInput"] if sub_tok_raw.get("uncachedInput") is not None else sub_in)
            )
            sub_cached = int(
                sub_tok_raw["cachedInput"]
                if sub_tok_raw.get("cachedInput") is not None
                else (sub_tok_raw.get("cacheRead") or 0)
            )
            sub_cw = int(sub_tok_raw.get("cacheWrite") or 0)
            sub_tot = int(sub_tok_raw.get("total") or sub_tok_raw.get("total_tokens") or (sub_in + sub_out))
            sub_proc = int(
                sub_tok_raw["totalProcessed"]
                if sub_tok_raw.get("totalProcessed") is not None
                else (sub_tot or (sub_pure + sub_cached + sub_cw + sub_out))
            )
            sub_ctx_lim = int(sub_tok_raw.get("contextLimit") or 0)
            sub_el = int(s.get("elapsedMs") or 0)
            sub_tps = float(
                s.get("tps") if s.get("tps") is not None else runtime_mod._compute_tps(sub_out, sub_el)
            )
            sub_tps_est = bool(s.get("tpsEstimated")) if "tpsEstimated" in s else (s.get("tps") is None and sub_out > 0 and sub_el > 0)
            member_subs.append({
                "id": str(s.get("id") or ""),
                "sessionId": str(s.get("sessionId") or "").strip() or None,
                "name": str(s.get("name") or s.get("label") or s.get("id") or "subagent"),
                "task": str(s.get("task") or s.get("label") or s.get("summary") or ""),
                "status": str(s.get("status") or s.get("state") or "working"),
                "model": s.get("model"),
                "steps": int(s.get("steps") or 0),
                "toolCalls": int(s.get("toolCalls") or 0),
                "recentTools": _normalize_recent_tools(s.get("recentTools"), limit=5),
                "tokens": {
                    "input": sub_in,
                    "output": sub_out,
                    "total": sub_tot,
                    "pureInput": sub_pure,
                    "cachedInput": sub_cached,
                    "cacheWrite": sub_cw,
                    "totalProcessed": sub_proc,
                    "contextLimit": sub_ctx_lim,
                },
                "tps": sub_tps,
                "tpsEstimated": sub_tps_est,
                "elapsedMs": sub_el,
                "summary": str(s.get("summary") or ""),
            })
        w_rows = tasks_by_worker.get(name, []) if not is_antigravity else []
        member_tokens = _aggregate_tasks_tokens(w_rows) if w_rows else dict((trow or {}).get("tokens") or runtime_mod._normalize_tokens_dict({}))
        member_model = (trow or {}).get("model") or mem.get("model") or ""
        member_provider = (trow or {}).get("provider") or mem.get("provider") or ""
        member_steps = sum(int(r.get("steps") or 0) for r in w_rows) if len(w_rows) > 1 else int((trow or {}).get("steps") or 0)
        member_tool_calls = sum(int(r.get("toolCalls") or 0) for r in w_rows) if len(w_rows) > 1 else int((trow or {}).get("toolCalls") or 0)
        member_tps = float((trow or {}).get("tps") or 0.0)
        member_elapsed_ms = sum(int(r.get("elapsedMs") or 0) for r in w_rows) if len(w_rows) > 1 else int((trow or {}).get("elapsedMs") or 0)
        member_llm_active_ms = sum(int(r.get("llmActiveMs") or 0) for r in w_rows) if len(w_rows) > 1 else int((trow or {}).get("llmActiveMs") or 0)
        if is_antigravity:
            ag_lookup_cids = [conv_id] if conv_id else []
            ag_prim_lookup = meta.get("primaryConversationId") if is_coord else None
            _, ag_tpath = runtime_mod._resolve_antigravity_transcript_file(
                ag_lookup_cids,
                primary_cid=ag_prim_lookup,
            )
            if ag_tpath is not None:
                ag_watch_map[str(ag_tpath)] = _stat_sig_triple(ag_tpath)
            elif ag_lookup_cids or (is_coord and ag_prim_lookup):
                ag_missing_lookups.append((tuple(ag_lookup_cids), ag_prim_lookup))
            ag_stats = runtime_mod.extract_antigravity_transcript_summary(
                ag_lookup_cids,
                primary_cid=ag_prim_lookup,
            )
            if ag_stats:
                if ag_stats.get("model"):
                    member_model = str(ag_stats["model"])
                if not member_provider and ag_stats.get("provider"):
                    member_provider = str(ag_stats["provider"])
                if not member_steps and ag_stats.get("steps"):
                    member_steps = int(ag_stats["steps"])
                if not member_tool_calls and ag_stats.get("toolCalls"):
                    member_tool_calls = int(ag_stats["toolCalls"])
                if int(member_tokens.get("total") or 0) == 0 and isinstance(ag_stats.get("tokens"), dict):
                    member_tokens = dict(ag_stats["tokens"])
                if member_tps <= 0.0 and ag_stats.get("tps"):
                    member_tps = float(ag_stats["tps"])
                if member_elapsed_ms <= 0 and ag_stats.get("elapsedMs"):
                    member_elapsed_ms = int(ag_stats["elapsedMs"])
                if member_llm_active_ms <= 0 and ag_stats.get("llmActiveMs"):
                    member_llm_active_ms = int(ag_stats["llmActiveMs"])
                if not conv_id and ag_stats.get("conversationId"):
                    conv_id = str(ag_stats["conversationId"])
                if is_coord and conv_id and not meta.get("coordinatorConversationId"):
                    discovered_coord_cid = conv_id
            ag_updated_ms = runtime_mod._compute_coordinator_updated_ms(
                mem,
                meta if is_coord else {},
                last_post_ts_ms=int((lp or {}).get("ts") or 0),
                coord_name=name,
            )
            ui_status, ag_expiry_ms = runtime_mod.reconcile_coordinator_state(
                ui_status,
                killed=killed,
                coord_stats=ag_stats or None,
                active_worker_count=(len(active_tasks) if is_coord else 0),
                member_updated_ms=ag_updated_ms,
                now_ms=now_ms,
            )
            if ag_expiry_ms is not None and (earliest_expiry_ms is None or ag_expiry_ms < earliest_expiry_ms):
                earliest_expiry_ms = ag_expiry_ms
            if ui_status == "working" and not killed and isinstance(ag_stats.get("currentTool"), dict) and ag_stats["currentTool"].get("name"):
                cur_tool = dict(ag_stats["currentTool"])
                prev_txt = str(cur_tool.get("preview") or "").strip()
                activity = f"Running {cur_tool['name']}({prev_txt})" if prev_txt else f"Running {cur_tool['name']}"
                activity_kind = "tool"
        m_pure, m_cached, m_cw, m_out, m_proc, _ = _extract_token_economy(member_tokens)
        member_tokens.setdefault("pureInput", m_pure)
        member_tokens.setdefault("cachedInput", m_cached)
        member_tokens.setdefault("totalProcessed", m_proc)
        member_tokens.setdefault("contextLimit", int(member_tokens.get("contextLimit") or 0))
        post_count = posts_count.get(name, 0) or control_posts_count.get(name, 0) or (1 if lp_seq > 0 else 0)
        name_low = name.lower()
        seen_by_rb = explicit_read_seqs.get(name_low, set())
        read_count = sum(
            1
            for m_entry in messages_out
            if not isinstance(m_entry.get("control"), dict)
            and (
                (last_read > 0 and 0 < int(m_entry.get("seq") or 0) <= last_read)
                or int(m_entry.get("seq") or 0) in seen_by_rb
            )
        )
        members_out.append({
            "name": name,
            "role": role,
            "tier": int(mem.get("tier") or 2),
            "runtime": eff_runtime,
            "autoDiscovered": bool(mem.get("autoDiscovered", False)),
            "model": member_model,
            "provider": member_provider,
            "status": ui_status,
            "killed": killed,
            "assignment": mem.get("assignment") or "",
            "activity": activity,
            "activityKind": activity_kind,
            "steps": member_steps,
            "toolCalls": member_tool_calls,
            "currentTool": cur_tool,
            "recentTools": list((trow or {}).get("recentTools") or []),
            "tps": member_tps,
            "tpsEstimated": bool((trow or {}).get("tpsEstimated")),
            "elapsedMs": member_elapsed_ms,
            "llmActiveMs": member_llm_active_ms,
            "posts": post_count,
            "postCount": post_count,
            "readCount": read_count,
            "lastPostSeq": lp_seq,
            "lastPostTime": lp["time"] if lp else "",
            "lastPostTs": lp["ts"] if lp else None,
            "lastReadSeq": last_read,
            "last_read_seq": last_read,
            "unread": vis_unread,
            "visibleUnread": vis_unread,
            "waitSince": wait_since_seq,
            "wait_since": wait_since_seq,
            "channels": disp_chs,
            "roleWorker": is_role_worker,
            "narrator": role == models.Role.NARRATOR.value,
            "replied": replied,
            "replyAsk": reply_ask,
            "failure": member_failure,
            "conversationId": conv_id or "",
            "conversation_id": conv_id or "",
            "taskId": (trow or {}).get("taskId") or mem.get("taskId"),
            "contextId": (trow or {}).get("contextId") or mem.get("contextId"),
            "workspace": meta.get("workspace"),
            "workdir": (trow or {}).get("workdir") or mem.get("workdir") or meta.get("workspace"),
            "worktreePath": (trow or {}).get("worktreePath") or mem.get("worktreePath"),
            "worktreeBranch": (trow or {}).get("worktreeBranch") or mem.get("worktreeBranch"),
            "tokens": member_tokens,
            "costUsd": (trow or {}).get("costUsd"),
            "subagents": member_subs,
        })

    members_out.sort(key=lambda m: (0 if m["role"] == models.Role.COORDINATOR.value else 1, m["name"]))

    narrator_member = _pick_narrator(members_out)
    frames = board_mod.extract_screenshots(
        board,
        raw_tasks,
        workspace_path=meta.get("workspace"),
        frames_dir=paths.frames_dir,
    )
    narrator_state = "absent"
    if narrator_member:
        narrator_trow = latest_task_by_worker.get(str(narrator_member.get("name") or ""))
        if narrator_member["killed"]:
            narrator_state = "killed"
        elif (
            narrator_trow
            and narrator_trow.get("state") == models.TaskState.FAILED.value
            and narrator_member["status"] != "working"
        ):
            narrator_state = "paused"
            err_txt = str(narrator_trow.get("lastError") or "")
            narrator_member["reason"] = "quota" if QUOTA_RE.search(err_txt) else "error"
            narrator_member["detail"] = err_txt[:300]
        else:
            narrator_state = "working" if narrator_member["status"] == "working" else "waiting"
        narrator_member["state"] = narrator_state
        if narrator_trow and narrator_trow.get("endedAt"):
            narrator_member["transcriptMtime"] = _iso_to_epoch_ms(narrator_trow["endedAt"])

    # Edges graph (@mention / @all / via_channel)
    edges_out: list[dict[str, Any]] = []
    for m_entry in messages_out:
        if isinstance(m_entry.get("control"), dict):
            continue
        seq = int(m_entry.get("seq") or 0)
        sender_name = str(m_entry.get("sender") or "")
        for tgt in m_entry.get("mentions") or []:
            edges_out.append({"from": sender_name, "to": tgt, "seq": seq, "kind": "mention"})
        if m_entry.get("all"):
            edges_out.append({"from": sender_name, "to": "all", "seq": seq, "kind": "all"})
        for tgt in m_entry.get("viaChannel") or []:
            edges_out.append({"from": sender_name, "to": tgt, "seq": seq, "kind": "via_channel"})

    allowed_files: dict[str, str] = {}
    for cand_af in [
        str(paths.swarm_dir),
        str(meta.get("workspace") or ""),
        *[str(m.get("worktreePath") or "") for m in members_out if isinstance(m, dict)],
        *[str(f.get("path") or "") for f in frames if isinstance(f, dict)],
    ]:
        clean_af = str(cand_af or "").strip()
        if not clean_af:
            continue
        norm_af = store.normalize_local_path(clean_af)
        if not norm_af:
            continue
        try:
            file_uri = Path(norm_af).resolve().as_uri()
        except Exception:
            continue
        allowed_files.setdefault(norm_af, file_uri)
        slash_af = norm_af.replace("\\", "/")
        if slash_af != norm_af:
            allowed_files.setdefault(slash_af, file_uri)

    url_hosts = _load_url_hosts()
    builtin_overview = _env_flag("SWARM_OVERVIEW", True)
    graph_tab = _env_flag("SWARM_GRAPH_TAB", True)
    raw_tab = _env_flag("SWARM_RAW_TAB", True)
    is_archived = bool(meta.get("archived", False))
    is_closed = bool(is_archived or board.get("closed", False))
    resolved_coord_cid = meta.get("coordinatorConversationId") or discovered_coord_cid

    telemetry_rollup = compute_swarm_telemetry(members_out, task_rows=task_rows)
    archive_count = board_mod.count_archived_messages(paths.board_file)
    plan = _normalize_plan_for_snapshot(
        board.get("plan") if isinstance(board.get("plan"), dict) else None,
        members_out=members_out,
        latest_task_by_worker=latest_task_by_worker,
        last_post_by=last_post_by,
        messages_out=messages_out,
        is_closed=is_closed,
    )

    title = str(meta.get("title") or board.get("title") or sid)
    req_member = str(member or "").strip()
    etag_telemetry = {k: v for k, v in telemetry_rollup.items() if k not in ("avgTps", "liveTps")}
    etag_src = json.dumps(
        {
            "sid": sid,
            "member": req_member,
            "title": title,
            "head": head,
            "archived": is_archived,
            "closed": is_closed,
            "boardUpdated": board.get("updatedAt"),
            "metaUpdated": meta.get("updatedAt"),
            "planUpdated": (plan or {}).get("updatedAt"),
            "allowedFiles": sorted(allowed_files.keys()),
            "stuckKeys": stuck_keys,
            "urlHosts": url_hosts,
            "members": [
                (
                    m["name"],
                    m["role"],
                    m["runtime"],
                    m.get("conversationId") or "",
                    m["status"],
                    m["killed"],
                    m.get("model"),
                    m.get("provider"),
                    m["steps"],
                    m["toolCalls"],
                    m.get("activity") or "",
                    (m.get("currentTool") or {}).get("name"),
                    (m.get("currentTool") or {}).get("preview"),
                    (m.get("currentTool") or {}).get("startedAt"),
                    [
                        (
                            rt_item.get("name"),
                            rt_item.get("preview"),
                            rt_item.get("status"),
                            rt_item.get("at"),
                        )
                        for rt_item in (m.get("recentTools") or [])
                    ],
                    m.get("worktreePath"),
                    m.get("worktreeBranch"),
                    (m.get("tokens") or {}).get("pureInput"),
                    (m.get("tokens") or {}).get("cachedInput"),
                    (m.get("tokens") or {}).get("cacheWrite"),
                    (m.get("tokens") or {}).get("total"),
                    (m.get("tokens") or {}).get("contextUsed"),
                    len(m.get("subagents") or []),
                    [
                        (
                            s.get("id"),
                            s.get("status"),
                            s.get("steps"),
                            s.get("toolCalls"),
                            (s.get("tokens") or {}).get("total"),
                        )
                        for s in (m.get("subagents") or [])
                    ],
                )
                for m in members_out
            ],
            "tasks": [
                (
                    r["taskId"],
                    r["state"],
                    r["steps"],
                    r["toolCalls"],
                    r["lastTool"],
                    r.get("lastEventAt"),
                    r.get("hermesSessionId"),
                    r.get("lastTextPreview"),
                    r.get("worktreePath"),
                    r.get("worktreeBranch"),
                    (r.get("tokens") or {}).get("pureInput"),
                    (r.get("tokens") or {}).get("cachedInput"),
                    (r.get("tokens") or {}).get("cacheWrite"),
                    (r.get("tokens") or {}).get("total"),
                )
                for r in task_rows[:30]
            ],
            "telemetry": etag_telemetry,
            "framesCount": len(frames),
            "archiveCount": archive_count,
        },
        sort_keys=True,
    )
    etag_src_bytes = etag_src.encode("utf-8")
    rev_tag = int(board.get("revision") or meta.get("revision") or rev_before or 0)
    etag_digest_r1 = f"{rev_tag:06x}{hashlib.sha1(etag_src_bytes + b'|r1').hexdigest()[:12]}"
    etag_digest_r0 = f"{rev_tag:06x}{hashlib.sha1(etag_src_bytes + b'|r0').hexdigest()[:12]}"
    etag_digest = etag_digest_r1 if include_raw else etag_digest_r0
    etag = f"{sid}|{req_member}|{etag_digest}"
    known_clean = str(known_etag or "").strip().strip('"')
    known_digest = known_clean.rsplit("|", 1)[-1] if "|" in known_clean else ""
    if (not include_raw) or (known_clean.startswith(f"{sid}|") and known_digest == etag_digest):
        raw_blob: dict[str, Any] = {}
    else:
        archived_tail = board_mod.read_archived_messages(paths.board_file)[-200:] if archive_count else []
        raw_blob = {
            "board": json.dumps(board, indent=2, ensure_ascii=False),
            "meta": json.dumps(meta, indent=2, ensure_ascii=False),
            "members": json.dumps({m["name"]: m for m in members_out}, indent=2, ensure_ascii=False),
            "archive": json.dumps(archived_tail, indent=2, ensure_ascii=False) if archive_count else "",
        }

    conv_ids_list: list[str] = []
    for cid_item in [
        *(meta.get("conversationIds") or []),
        meta.get("primaryConversationId"),
        resolved_coord_cid,
        *[m_item.get("conversationId") for m_item in members_out if m_item.get("runtime") == "antigravity"],
    ]:
        clean_c = str(cid_item or "").strip()
        if clean_c and clean_c not in conv_ids_list:
            conv_ids_list.append(clean_c)

    # Record O(1) DB-revision ETag cache entry when revision stayed stable across snapshot build.
    if not req_member:
        member_by_conv: dict[str, str] = {}
        coord_cid_meta = str(resolved_coord_cid or "").strip()
        if coord_cid_meta:
            member_by_conv[coord_cid_meta] = models.Role.COORDINATOR.value
        for m_item in members_out:
            mcid = str(m_item.get("conversationId") or "").strip()
            mname = str(m_item.get("name") or "").strip()
            if mcid and mname and mcid not in member_by_conv:
                member_by_conv[mcid] = mname
        if earliest_expiry_ms is not None:
            delta_s = max(0.0, (earliest_expiry_ms - now_ms) / 1000.0)
            next_expiry_mono = now_mono + delta_s
        else:
            next_expiry_mono = float("inf")
        for meta_exp_m in task_meta_expiries:
            if meta_exp_m < next_expiry_mono:
                next_expiry_mono = meta_exp_m
        sorted_ag_paths = tuple(sorted((Path(p) for p in ag_watch_map), key=lambda p: str(p)))
        rev_after, life_after, _ = manager.store.get_revision(sid)
        rt_fp_after = runtime.get_observer_state_fingerprint()
        etag_cache_key = (str(paths.swarm_dir), sid)
        with _OBSERVER_ETAG_CACHE_LOCK:
            if rev_after == rev_before and life_after == life_before and rt_fp_after == rt_fp_before:
                cur_rev_sig = _compute_observer_rev_sig(
                    manager,
                    sid,
                    runtime,
                    ag_transcript_paths=sorted_ag_paths,
                )
                _OBSERVER_ETAG_CACHE[etag_cache_key] = {
                    "sig": cur_rev_sig,
                    "etagDigest": etag_digest,
                    "etagDigestR1": etag_digest_r1,
                    "etagDigestR0": etag_digest_r0,
                    "primaryConversationId": meta.get("primaryConversationId"),
                    "coordinatorConversationId": resolved_coord_cid,
                    "conversationIds": conv_ids_list,
                    "memberByConv": member_by_conv,
                    "nextExpiryMono": next_expiry_mono,
                    "agTranscriptPaths": sorted_ag_paths,
                    "agMissingLookups": tuple(ag_missing_lookups),
                }
                _OBSERVER_ETAG_CACHE.move_to_end(etag_cache_key)
                while len(_OBSERVER_ETAG_CACHE) > _OBSERVER_ETAG_CACHE_MAX:
                    _OBSERVER_ETAG_CACHE.popitem(last=False)
            else:
                _OBSERVER_ETAG_CACHE.pop(etag_cache_key, None)

    return {
        "schemaVersion": models.SCHEMA_VERSION,
        "swarm": sid,
        "id": sid,
        "swarmId": sid,
        "title": title,
        "convTitle": title,
        "goal": meta.get("goal") or board.get("goal") or "",
        "mission": meta.get("mission") or board.get("mission") or "",
        "archived": is_archived,
        "closed": is_closed,
        "meta": meta,
        "workspace": meta.get("workspace"),
        "dir": str(paths.swarm_dir),
        "primaryConversationId": meta.get("primaryConversationId"),
        "coordinatorConversationId": resolved_coord_cid,
        "conversationId": meta.get("primaryConversationId"),
        "conversationIds": conv_ids_list,
        "projectId": meta.get("projectId"),
        "head": head,
        "etag": etag,
        "telemetry": telemetry_rollup,
        "members": members_out,
        "messages": messages_out,
        "channels": channels_out,
        "claims": dict(board.get("claims") or {}),
        "unseenBy": unseen_by,
        "edges": edges_out,
        "systemAttention": system_attention,
        "allowedFiles": allowed_files,
        "urlHosts": url_hosts,
        "plan": plan,
        "frames": frames,
        "narrator": narrator_member,
        "narratorState": narrator_state,
        "builtinOverview": builtin_overview,
        "graphTab": graph_tab,
        "rawTab": raw_tab,
        "archiveCount": archive_count,
        "tasks": task_rows,
        "activeTasks": active_tasks,
        "recentCompletedTasks": recent_completed,
        "raw": raw_blob,
    }


def _has_symlink_component_under(target: Path, root: Path) -> bool:
    """Return True if `target` or any parent component up to `root` is a symlink/reparse point."""
    try:
        root_real = os.path.normcase(os.path.realpath(root))
        cur = target
        while True:
            if cur.is_symlink():
                return True
            if os.path.normcase(os.path.realpath(cur)) == root_real:
                break
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    except OSError:
        return True
    return False


def _resolve_frame_candidate_path(
    raw_path: str,
    *,
    frames_dir: Path,
) -> Path | None:
    """Resolve a frame path strictly inside `<swarm_dir>/frames` after pre-resolve safety validation."""
    raw = str(raw_path or "").strip().strip("`\"'")
    if not raw or "\x00" in raw or "%" in raw:
        return None
    norm = store.normalize_local_path(raw)
    if not norm:
        return None
    cand_path = Path(norm)
    if not cand_path.is_absolute():
        rel_parts = [p for p in raw.replace("\\", "/").split("/") if p]
        if rel_parts and rel_parts[0].lower() == "frames" and len(rel_parts) >= 2:
            stripped = frames_dir / Path(*rel_parts[1:])
            if stripped.is_file():
                return stripped
        return frames_dir / cand_path
    return cand_path


def _resolve_authorized_frame_paths(
    manager: runtime_mod.SwarmManager,
    swarm_id: str,
) -> set[str]:
    sid = store.sanitize_swarm_id(swarm_id) or "default"
    paths = manager.store.paths(sid)
    frames_dir = paths.frames_dir
    meta = manager.store.read_meta(sid) or {}
    ws_root = meta.get("workspace")
    board = manager.board_service.read_board(sid)
    tasks = manager.get_runtime(sid).get_task_snapshots()

    authorized: set[str] = set()
    for s in board_mod.extract_screenshots(board, tasks, workspace_path=ws_root, frames_dir=frames_dir, limit=200):
        raw_p = str(s.get("path") or "")
        if not raw_p:
            continue
        resolved_p = _resolve_frame_candidate_path(raw_p, frames_dir=frames_dir)
        for p_cand in (resolved_p,):
            if p_cand is None:
                continue
            if not store.is_path_within(p_cand, [frames_dir]):
                continue
            try:
                authorized.add(os.path.normcase(os.path.realpath(p_cand)))
            except OSError:
                pass
    return authorized


def _resolve_member_for_conversation(snap: dict[str, Any], conv_id: str | None) -> str | None:
    if not conv_id:
        return None
    clean = str(conv_id).strip()
    if not clean:
        return None
    if str(snap.get("coordinatorConversationId") or "").strip() == clean:
        return models.Role.COORDINATOR.value
    for m in snap.get("members") or []:
        if isinstance(m, dict) and str(m.get("conversationId") or "").strip() == clean:
            name = str(m.get("name") or "").strip()
            if name:
                return name
    return None


async def _sse_board_events_stream(
    manager: runtime_mod.SwarmManager,
    *,
    swarm_id: str | None = None,
    conversation_id: str | None = None,
    since_seq: int = 0,
    include_raw: bool = True,
) -> AsyncIterator[str]:
    sid: str | None = store.sanitize_swarm_id(swarm_id) or None if swarm_id else None
    clean_conv = str(conversation_id or "").strip() or None
    if sid is None and clean_conv:
        sid = await asyncio.to_thread(manager.store.resolve_swarm_for_conversation, clean_conv, include_closed=True)

    if sid is None:
        empty_payload = {"conversationId": clean_conv, "swarm": None, "member": None}
        yield f"id: 0\nevent: snapshot\ndata: {json.dumps(empty_payload, ensure_ascii=False)}\n\n"
        last_keepalive = time.monotonic()
        poll_delay = 0.5
        while sid is None:
            try:
                await asyncio.sleep(poll_delay)
            except asyncio.CancelledError:
                return
            poll_delay = min(5.0, poll_delay * 1.5)
            if clean_conv:
                sid = await asyncio.to_thread(manager.store.resolve_swarm_for_conversation, clean_conv, include_closed=True)
            if sid is None and (time.monotonic() - last_keepalive) >= 15.0:
                last_keepalive = time.monotonic()
                yield ": keepalive\n\n"

    q = manager.subscribe_board(sid)
    with _SSE_SUBSCRIBERS_LOCK:
        _ACTIVE_SSE_QUEUES.add(q)
    try:
        snap = await asyncio.to_thread(build_observer_snapshot, manager, sid, include_raw=include_raw)
        if clean_conv:
            member_obj = _resolve_member_for_conversation(snap, clean_conv)
            snap["member"] = member_obj
            if member_obj and "|" in str(snap.get("etag") or ""):
                digest_part = str(snap["etag"]).rsplit("|", 1)[-1]
                snap["etag"] = f"{sid}|{member_obj}|{digest_part}"
        last_etag = snap.get("etag") or ""
        yield f"id: {snap.get('head', 0)}\nevent: snapshot\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"

        if since_seq > 0:
            for missed in manager.get_wake_history(sid, since_seq=since_seq):
                wtype = str(missed.get("type") or "")
                if wtype in ("coordinator_wake", "primary_wake"):
                    yield f"id: {missed.get('seq', 0)}\nevent: {wtype}\ndata: {json.dumps(missed, ensure_ascii=False)}\n\n"

        while True:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=15.0)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            except asyncio.CancelledError:
                break

            if ev is None:
                break

            ev_type = str(ev.get("type") or "")
            if ev_type in ("coordinator_wake", "primary_wake"):
                yield f"id: {ev.get('seq', 0)}\nevent: {ev_type}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                continue

            # Coalesce rapid updates before emitting snapshot delta.
            shutting_down = False
            while not q.empty():
                try:
                    nxt = q.get_nowait()
                    if nxt is None:
                        shutting_down = True
                        break
                    nt = str(nxt.get("type") or "")
                    if nt in ("coordinator_wake", "primary_wake"):
                        yield f"id: {nxt.get('seq', 0)}\nevent: {nt}\ndata: {json.dumps(nxt, ensure_ascii=False)}\n\n"
                except asyncio.QueueEmpty:
                    break
            if shutting_down:
                break

            if last_etag:
                fast_unchanged = await asyncio.to_thread(
                    try_fast_unchanged_snapshot,
                    manager,
                    sid,
                    conv_id=clean_conv or "",
                    known_etag=last_etag,
                    include_raw=include_raw,
                )
                if fast_unchanged is not None:
                    continue

            snap = await asyncio.to_thread(
                build_observer_snapshot,
                manager,
                sid,
                known_etag=last_etag,
                include_raw=include_raw,
            )
            if clean_conv:
                member_obj = _resolve_member_for_conversation(snap, clean_conv)
                snap["member"] = member_obj
                if member_obj and "|" in str(snap.get("etag") or ""):
                    digest_part = str(snap["etag"]).rsplit("|", 1)[-1]
                    snap["etag"] = f"{sid}|{member_obj}|{digest_part}"
            cur_etag = snap.get("etag") or ""
            if cur_etag != last_etag:
                last_etag = cur_etag
                yield f"id: {snap.get('head', 0)}\nevent: update\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
    finally:
        with _SSE_SUBSCRIBERS_LOCK:
            _ACTIVE_SSE_QUEUES.discard(q)
        manager.unsubscribe_board(sid, q)


def create_a2a_app(
    manager: runtime_mod.SwarmManager,
    *,
    http_url: str = "http://127.0.0.1:9910",
    bearer_token: str | None = None,
) -> Starlette:
    """Create a Starlette ASGI app with mandatory CSPRNG bearer auth, capability-scoped `/internal/*`, and reactive deliveries."""
    effective_bearer = (
        str(bearer_token or "").strip()
        or str(os.environ.get("HERMES_A2A_HTTP_TOKEN") or "").strip()
        or secrets.token_urlsafe(32)
    )

    def _wake_all_sse_subscribers() -> None:
        with _SSE_SUBSCRIBERS_LOCK:
            qs = list(_ACTIVE_SSE_QUEUES)
        for q in qs:
            try:
                q.put_nowait(None)
            except Exception:
                pass

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            manager.set_host_loop(asyncio.get_running_loop())
        except RuntimeError:
            pass
        try:
            yield
        finally:
            _wake_all_sse_subscribers()
            await manager.shutdown()

    # --- Read-only Observer Board Routes (1:1 session-bound) ---

    async def board_get(request: Request) -> Response:
        if (denied := _check_auth(request, effective_bearer, manager)) is not None:
            return denied
        _, conv_id, _ = _extract_scope_hints(request)
        if not conv_id:
            return JSONResponse({
                "conversationId": None,
                "swarm": None,
                "member": None,
            })

        sid = await asyncio.to_thread(manager.store.resolve_swarm_for_conversation, conv_id, include_closed=True)
        if not sid:
            return JSONResponse({
                "conversationId": conv_id,
                "swarm": None,
                "member": None,
            })

        qp = request.query_params
        q_etag = (qp.get("etag") or "").strip().strip('"')
        hdr_etag = (request.headers.get("if-none-match") or "").strip().strip('"')
        include_raw = _parse_include_raw(qp)

        known_tok = q_etag or hdr_etag
        if known_tok:
            fast_unchanged = await asyncio.to_thread(
                try_fast_unchanged_snapshot,
                manager,
                sid,
                conv_id=conv_id,
                known_etag=known_tok,
                include_raw=include_raw,
            )
            if fast_unchanged is not None:
                if q_etag and q_etag == fast_unchanged.get("etag"):
                    return JSONResponse(fast_unchanged, headers={"ETag": str(fast_unchanged.get("etag") or "")})
                if hdr_etag and hdr_etag == fast_unchanged.get("etag"):
                    hdrs_304: dict[str, str] = {"ETag": str(fast_unchanged.get("etag") or "")}
                    if fast_unchanged.get("member"):
                        hdrs_304["X-Swarm-Member"] = str(fast_unchanged["member"])
                    return Response(status_code=304, headers=hdrs_304)

        snap = await asyncio.to_thread(
            build_observer_snapshot,
            manager,
            sid,
            known_etag=known_tok,
            include_raw=include_raw,
        )
        member_obj = _resolve_member_for_conversation(snap, conv_id)
        snap["member"] = member_obj
        member_name = str(member_obj or "")
        if member_name and "|" in str(snap.get("etag") or ""):
            digest_part = str(snap["etag"]).rsplit("|", 1)[-1]
            snap["etag"] = f"{sid}|{member_name}|{digest_part}"
        if q_etag and q_etag == snap.get("etag"):
            unchanged_body: dict[str, Any] = {
                "unchanged": True,
                "swarm": sid,
                "member": member_obj,
                "etag": snap["etag"],
                "primaryConversationId": snap.get("primaryConversationId") or conv_id,
                "conversationIds": list(snap.get("conversationIds") or []),
            }
            if snap.get("coordinatorConversationId"):
                unchanged_body["coordinatorConversationId"] = snap["coordinatorConversationId"]
            return JSONResponse(unchanged_body, headers={"ETag": str(snap.get("etag") or "")})
        if hdr_etag and hdr_etag == snap.get("etag"):
            hdrs_304 = {"ETag": str(snap.get("etag") or "")}
            if member_obj:
                hdrs_304["X-Swarm-Member"] = str(member_obj)
            return Response(status_code=304, headers=hdrs_304)
        return JSONResponse(snap, headers={"ETag": str(snap.get("etag") or "")})

    async def board_events(request: Request) -> Response:
        if (denied := _check_auth(request, effective_bearer, manager)) is not None:
            return denied
        with _SSE_SUBSCRIBERS_LOCK:
            if len(_ACTIVE_SSE_QUEUES) >= _MAX_SSE_SUBSCRIBERS:
                return JSONResponse({"error": "Too many active SSE subscribers"}, status_code=503)
        manager._ensure_host_loop(asyncio.get_running_loop())
        s_hint, c_hint, _ = _extract_scope_hints(request)
        if not s_hint and not c_hint:
            return JSONResponse({"error": "conversationId or swarm is required"}, status_code=400)
        qp = request.query_params
        raw_since = qp.get("since") or request.headers.get("last-event-id") or "0"
        try:
            since_seq = max(0, int(raw_since))
        except ValueError:
            since_seq = 0
        include_raw = _parse_include_raw(qp)
        return StreamingResponse(
            _sse_board_events_stream(
                manager,
                swarm_id=s_hint,
                conversation_id=c_hint,
                since_seq=since_seq,
                include_raw=include_raw,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def board_member_history(request: Request) -> Response:
        if (denied := _check_auth(request, effective_bearer, manager)) is not None:
            return denied
        qp = request.query_params
        member_name = str(qp.get("member") or "").strip()
        if not member_name:
            return JSONResponse({"error": "member is required"}, status_code=400)
        _, conv_id, _ = _extract_scope_hints(request)
        if not conv_id:
            return JSONResponse({"error": "conversationId is required", "messages": []}, status_code=404)
        sid = await asyncio.to_thread(manager.store.resolve_swarm_for_conversation, conv_id, include_closed=True)
        if not sid:
            return JSONResponse({"error": "Swarm not found for conversation", "messages": []}, status_code=404)
        raw_after = qp.get("after_id")
        try:
            after_val = max(0, int(raw_after)) if raw_after is not None and str(raw_after).strip() != "" else 0
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid after_id"}, status_code=400)
        raw_before = qp.get("before_id")
        try:
            before_val = max(0, int(raw_before)) if raw_before is not None and str(raw_before).strip() != "" else 0
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid before_id"}, status_code=400)
        raw_sub = str(qp.get("subagent_session_id") or "").strip() or None
        raw_limit = qp.get("limit")
        try:
            limit_val = max(1, min(500, int(raw_limit) if raw_limit is not None and str(raw_limit).strip() != "" else 100))
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid limit"}, status_code=400)
        try:
            rt = await asyncio.to_thread(manager.get_runtime, sid)
            res = await asyncio.to_thread(
                runtime_mod.query_member_session_history,
                manager.store.state_dir,
                sid,
                member_name,
                after_id=after_val,
                before_id=before_val,
                limit=limit_val,
                subagent_session_id=raw_sub,
                runtime=rt,
            )
            meta = await asyncio.to_thread(manager.store.read_meta, sid) or models.default_swarm_meta(sid)
            board_doc = await asyncio.to_thread(manager.board_service.read_board, sid)
            if isinstance(res, dict):
                res.setdefault("ok", True)
                res.setdefault("swarm", sid)
                res.setdefault("swarmId", sid)
                if not res.get("workspace") and meta.get("workspace"):
                    res["workspace"] = meta.get("workspace")
                if not res.get("workdir") and meta.get("workspace"):
                    res["workdir"] = meta.get("workspace")
                if not res.get("primaryConversationId"):
                    res["primaryConversationId"] = meta.get("primaryConversationId")
                if not res.get("coordinatorConversationId") and meta.get("coordinatorConversationId"):
                    res["coordinatorConversationId"] = meta.get("coordinatorConversationId")
                if not res.get("conversationId"):
                    res["conversationId"] = meta.get("primaryConversationId") or meta.get("coordinatorConversationId")
                existing_cids = [str(c).strip() for c in (res.get("conversationIds") or []) if str(c).strip()]
                member_cids = [
                    str(m.get("conversationId") or "").strip()
                    for m in (board_doc.get("members") or {}).values()
                    if isinstance(m, dict) and str(m.get("conversationId") or "").strip()
                ]
                merged_cids: list[str] = []
                for item in [
                    *existing_cids,
                    *(meta.get("conversationIds") or []),
                    *member_cids,
                    meta.get("primaryConversationId"),
                    meta.get("coordinatorConversationId"),
                ]:
                    if isinstance(item, str) and item.strip() and item.strip() not in merged_cids:
                        merged_cids.append(item.strip())
                res["conversationIds"] = merged_cids
            return JSONResponse(res)
        except Exception as exc:
            store.append_swarm_log(
                sid,
                "http",
                {"event": "member_history_error", "member": member_name, "error": str(exc)},
                state_dir=manager.store.state_dir,
            )
            return JSONResponse({"error": str(exc)}, status_code=500)

    async def board_raw(request: Request) -> Response:
        if (denied := _check_auth(request, effective_bearer, manager)) is not None:
            return denied
        qp = request.query_params
        kind = str(qp.get("kind") or "archive").strip().lower()
        _, conv_id, _ = _extract_scope_hints(request)
        if not conv_id:
            return JSONResponse({"error": "conversationId is required"}, status_code=404)
        sid = await asyncio.to_thread(manager.store.resolve_swarm_for_conversation, conv_id, include_closed=True)
        if not sid:
            return JSONResponse({"error": "Swarm not found for conversation"}, status_code=404)
        if kind == "archive":
            paths = manager.store.paths(sid)
            raw_limit = qp.get("limit")
            try:
                limit_val = max(1, min(2000, int(raw_limit) if raw_limit is not None and str(raw_limit).strip() != "" else 500))
            except (TypeError, ValueError):
                return JSONResponse({"error": "Invalid limit"}, status_code=400)
            raw_since = qp.get("since")
            raw_before = qp.get("before_seq")
            try:
                since_val = int(raw_since) if raw_since is not None and str(raw_since).strip() != "" else None
                before_val = int(raw_before) if raw_before is not None and str(raw_before).strip() != "" else None
            except (TypeError, ValueError):
                return JSONResponse({"error": "Invalid seq filter"}, status_code=400)
            archived = await asyncio.to_thread(board_mod.read_archived_messages, paths.board_file)
            filtered = archived
            if since_val is not None:
                filtered = [m for m in filtered if int(m.get("seq") or 0) > since_val]
            if before_val is not None:
                filtered = [m for m in filtered if int(m.get("seq") or 0) < before_val]
            selected = filtered[-limit_val:] if since_val is None else filtered[:limit_val]
            return JSONResponse({
                "swarm": sid,
                "kind": "archive",
                "archiveCount": len(archived),
                "count": len(selected),
                "messages": selected,
            })
        snap = await asyncio.to_thread(build_observer_snapshot, manager, sid)
        raw_map = snap.get("raw") if isinstance(snap.get("raw"), dict) else {}
        if kind not in raw_map:
            return JSONResponse({"error": f"Unknown raw kind: {kind!r}"}, status_code=400)
        return JSONResponse({"swarm": sid, "kind": kind, "content": raw_map.get(kind, "")})

    async def board_frame(request: Request) -> Response:
        if (denied := _check_auth(request, effective_bearer, manager)) is not None:
            return denied
        raw_path = str(request.query_params.get("path") or "").strip()
        if not raw_path or "\x00" in raw_path or "%" in raw_path:
            return JSONResponse({"error": "Invalid path"}, status_code=400)

        cleaned = raw_path.strip().strip("`\"'")
        raw_parts = cleaned.replace("\\", "/").split("/")
        if ".." in raw_parts:
            return JSONResponse({"error": "Forbidden path traversal"}, status_code=403)
        if not store.is_safe_local_path(cleaned):
            return JSONResponse({"error": "Forbidden unsafe path"}, status_code=403)

        ext = Path(cleaned).suffix.lower()
        if ext not in _FRAME_CONTENT_TYPES:
            return JSONResponse({"error": f"Unsupported extension '{ext}'"}, status_code=403)

        s_hint, c_hint, _ = _extract_scope_hints(request)
        if c_hint:
            sid = await asyncio.to_thread(manager.store.resolve_swarm_for_conversation, c_hint, include_closed=True)
            if not sid:
                return JSONResponse({"error": "Swarm not found for conversation"}, status_code=404)
        elif s_hint:
            sid = store.sanitize_swarm_id(s_hint)
            if not sid:
                return JSONResponse({"error": "Invalid swarm"}, status_code=400)
        else:
            return JSONResponse({"error": "conversationId or swarm is required"}, status_code=400)

        frames_dir = manager.store.paths(sid).frames_dir

        def _load_frame_sync() -> tuple[bytes | None, int, str]:
            cand_path = _resolve_frame_candidate_path(cleaned, frames_dir=frames_dir)
            if cand_path is None:
                return None, 400, "Invalid path"
            # Strict containment inside `<swarm_dir>/frames` ONLY (zero brain-dir or workspace traversal!)
            if not store.is_path_within(cand_path, [frames_dir]):
                return None, 403, "Forbidden frame root"
            if _has_symlink_component_under(cand_path, frames_dir):
                return None, 403, "Forbidden symlink frame"
            try:
                real_cand = Path(os.path.realpath(cand_path))
            except OSError:
                return None, 404, "Frame not found"

            authorized = _resolve_authorized_frame_paths(manager, sid)
            if os.path.normcase(str(real_cand)) not in authorized:
                return None, 403, "Frame not referenced on board"

            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            try:
                fd = os.open(str(real_cand), flags)
            except OSError:
                return None, 404, "Frame not found"
            try:
                st = os.fstat(fd)
                if st.st_size > _MAX_FRAME_BYTES:
                    return None, 413, "Frame exceeds 8 MB limit"
                with os.fdopen(fd, "rb") as fh:
                    fd = -1
                    data = fh.read(_MAX_FRAME_BYTES + 1)
                if len(data) > _MAX_FRAME_BYTES:
                    return None, 413, "Frame exceeds 8 MB limit"
                return data, 200, ""
            except OSError:
                return None, 404, "Unable to read frame"
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        data, status_code, err_msg = await asyncio.to_thread(_load_frame_sync)
        if status_code != 200 or data is None:
            return JSONResponse({"error": err_msg}, status_code=status_code)

        return Response(
            content=data,
            media_type=_FRAME_CONTENT_TYPES[ext],
            headers={"Cache-Control": "private, max-age=3600"},
        )

    async def board_ui(request: Request) -> Response:
        if (denied := _check_host_header(request)) is not None:
            return denied
        if (denied := _check_csrf_headers(request)) is not None:
            return denied
        q_tok = str(request.query_params.get("token") or "").strip()
        if not (q_tok and hmac.compare_digest(q_tok, effective_bearer)):
            if (denied := _check_auth(request, effective_bearer, manager)) is not None:
                return denied
        ui_dir = _resolve_board_ui_dir()
        idx = ui_dir / "index.html"
        if not await asyncio.to_thread(idx.is_file):
            return JSONResponse({"error": "Board UI not found"}, status_code=404)
        html_text = await asyncio.to_thread(idx.read_text, encoding="utf-8", errors="replace")
        return Response(
            content=html_text,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def board_preload_js(request: Request) -> Response:
        if (denied := _check_host_header(request)) is not None:
            return denied
        if (denied := _check_csrf_headers(request)) is not None:
            return denied
        shim = (
            "(function(){\n"
            "  var params = new URLSearchParams(location.search || '');\n"
            "  var conv = params.get('conversationId') || '';\n"
            "  var token = params.get('token') || '';\n"
            "  if (token && window.history && window.history.replaceState) {\n"
            "    params.delete('token');\n"
            "    var cleanQs = params.toString();\n"
            "    var cleanUrl = location.pathname + (cleanQs ? '?' + cleanQs : '') + (location.hash || '');\n"
            "    try { window.history.replaceState(null, '', cleanUrl); } catch (e) {}\n"
            "  }\n"
            "  var origFetch = window.fetch.bind(window);\n"
            "  window.sidecar = window.sidecar || {\n"
            "    conversationId: conv,\n"
            "    fetch: function(url, init) {\n"
            "      var opts = Object.assign({}, init || {});\n"
            "      if (token) {\n"
            "        var sameOrigin = false;\n"
            "        try { sameOrigin = new URL(String(url), location.href).origin === location.origin; } catch (e) { sameOrigin = false; }\n"
            "        if (sameOrigin) {\n"
            "          var hdrs = new Headers(opts.headers || {});\n"
            "          if (!hdrs.has('Authorization')) hdrs.set('Authorization', 'Bearer ' + token);\n"
            "          opts.headers = hdrs;\n"
            "        }\n"
            "      }\n"
            "      return origFetch(url, opts);\n"
            "    }\n"
            "  };\n"
            "})();\n"
        )
        return Response(
            content=shim,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def board_ui_asset(request: Request) -> Response:
        if (denied := _check_host_header(request)) is not None:
            return denied
        if (denied := _check_csrf_headers(request)) is not None:
            return denied
        rel = str(request.path_params.get("asset_name") or "").strip().lstrip("/")
        if not rel or "/" in rel or "\\" in rel or ".." in rel:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ui_dir = _resolve_board_ui_dir()
        target = ui_dir / rel
        if target.suffix.lower() not in _ASSET_CONTENT_TYPES:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if not store.is_path_within(target, [ui_dir]) or not await asyncio.to_thread(target.is_file):
            return JSONResponse({"error": "Not found"}, status_code=404)
        ctype = _ASSET_CONTENT_TYPES[target.suffix.lower()]
        raw_bytes = await asyncio.to_thread(target.read_bytes)
        return Response(content=raw_bytes, media_type=ctype, headers={"Cache-Control": "no-cache"})

    # --- Internal Loopback Board & Reactive Delivery APIs ---

    async def _resolve_internal_scope(
        identity: _InternalIdentity,
        body: dict[str, Any],
    ) -> tuple[str, Path | None]:
        raw_sid = body.get("swarmId") or body.get("swarm_id") or body.get("swarm")
        raw_conv = body.get("conversationId") or body.get("conversation_id")
        raw_bdir = body.get("swarm_dir") or body.get("board_dir")

        if identity.is_scoped:
            if raw_bdir and str(raw_bdir).strip():
                raise PermissionError("Scoped capability tokens cannot override board_dir")
            if raw_sid and str(raw_sid).strip():
                req_sid = store.sanitize_swarm_id(str(raw_sid))
                if req_sid and req_sid != identity.swarm_id:
                    raise PermissionError("Scoped capability token cannot access another swarm")
            return identity.swarm_id, None

        bdir_path: Path | None = None
        if raw_bdir and str(raw_bdir).strip():
            safe_bdir = store.normalize_local_path(str(raw_bdir))
            if not safe_bdir:
                raise PermissionError("Unsafe board_dir rejected")
            bdir_path = Path(safe_bdir)
            if not store.is_path_within(bdir_path, [manager.store.state_dir]):
                raise PermissionError("board_dir must be within state_dir")

        if raw_sid and str(raw_sid).strip():
            sid = store.sanitize_swarm_id(str(raw_sid)) or "default"
        elif raw_conv and str(raw_conv).strip():
            conv_str = str(raw_conv).strip()
            sid = (
                await asyncio.to_thread(manager.store.resolve_swarm_for_conversation, conv_str)
                or store.derive_swarm_id(conversation_id=conv_str)
            )
        else:
            sid = store.sanitize_swarm_id(os.environ.get("HERMES_A2A_SWARM_ID")) or "default"
        return sid, bdir_path

    async def _reject_if_member_killed(sid: str, member_name: str | None) -> Response | None:
        clean = str(member_name or "").strip().lstrip("@")
        if not clean:
            return None
        killed = await asyncio.to_thread(manager.store.db.is_member_killed, sid, clean)
        if killed:
            return JSONResponse({"error": f"Member '{clean}' is killed"}, status_code=403)
        return None

    async def internal_board_post(request: Request) -> Response:
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        manager._ensure_host_loop(asyncio.get_running_loop())
        body, err_resp = await _read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None

        summary = str(body.get("summary") or "").strip()
        if not summary:
            return JSONResponse({"error": "summary is required"}, status_code=400)

        try:
            sid, bdir_path = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        if identity.is_scoped:
            eff_sender = identity.member_name
            eff_role: str | None = identity.role
        else:
            eff_sender = str(body.get("sender") or body.get("agent") or "worker")
            eff_role = body.get("senderRole") or body.get("sender_role")

        if (k_resp := await _reject_if_member_killed(sid, eff_sender)) is not None:
            return k_resp

        raw_kind = str(body.get("kind") or body.get("type") or models.MessageType.POST.value).strip().lower() or models.MessageType.POST.value
        raw_control = body.get("control") if isinstance(body.get("control"), dict) else None
        if identity.is_scoped and raw_control is not None:
            return JSONResponse({"error": "Scoped workers cannot emit control messages"}, status_code=403)
        try:
            msg = await asyncio.to_thread(
                manager.board_service.post_message,
                sender=eff_sender,
                summary=summary,
                msg_type=raw_kind,
                channel=str(body.get("channel") or "main"),
                to=body.get("to") if isinstance(body.get("to"), list) else None,
                details=str(body.get("details") or ""),
                files=body.get("files") if isinstance(body.get("files"), list) else None,
                reply_to=body.get("replyTo") or body.get("reply_to"),
                thread_id=body.get("threadId") or body.get("thread_id"),
                task_id=body.get("taskId") or body.get("task_id"),
                context_id=body.get("contextId") or body.get("context_id"),
                sender_role=eff_role,
                control=raw_control,
                swarm_id=sid,
                board_dir=bdir_path,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        return JSONResponse(msg)

    async def internal_board_claim(request: Request) -> Response:
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        manager._ensure_host_loop(asyncio.get_running_loop())
        body, err_resp = await _read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None
        try:
            sid, bdir_path = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        eff_holder = identity.member_name if identity.is_scoped else str(body.get("agent") or body.get("holder") or "worker")
        if (k_resp := await _reject_if_member_killed(sid, eff_holder)) is not None:
            return k_resp
        force_req = bool(body.get("force", False))
        if identity.is_scoped and force_req:
            return JSONResponse({"error": "Scoped workers cannot force-takeover active claims"}, status_code=403)

        try:
            res = await asyncio.to_thread(
                manager.board_service.claim_scope,
                scope=str(body.get("scope") or ""),
                holder=eff_holder,
                notes=str(body.get("notes") or ""),
                task_id=body.get("task_id") or body.get("taskId"),
                worktree_path=body.get("worktree_path") or body.get("worktreePath"),
                force=force_req,
                swarm_id=sid,
                board_dir=bdir_path,
            )
            claims = await asyncio.to_thread(manager.board_service.list_claims, swarm_id=sid, board_dir=bdir_path)
            return JSONResponse({"ok": True, "claim": res.get("claimed"), "claims": claims, **res})
        except board_mod.ScopeConflictError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def internal_board_release(request: Request) -> Response:
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        manager._ensure_host_loop(asyncio.get_running_loop())
        body, err_resp = await _read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None
        try:
            sid, bdir_path = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        eff_holder = identity.member_name if identity.is_scoped else str(body.get("agent") or body.get("holder") or "").strip()
        if not eff_holder:
            return JSONResponse({"error": "holder (or agent) is required to release a scope"}, status_code=400)
        if (k_resp := await _reject_if_member_killed(sid, eff_holder)) is not None:
            return k_resp
        try:
            res = await asyncio.to_thread(
                manager.board_service.release_scope,
                scope=body.get("scope"),
                holder=eff_holder,
                swarm_id=sid,
                board_dir=bdir_path,
            )
            claims = await asyncio.to_thread(manager.board_service.list_claims, swarm_id=sid, board_dir=bdir_path)
            return JSONResponse({"ok": True, "claims": claims, **res})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def internal_board_channel(request: Request) -> Response:
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        manager._ensure_host_loop(asyncio.get_running_loop())
        body, err_resp = await _read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None
        try:
            sid, bdir_path = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        eff_actor = identity.member_name if identity.is_scoped else str(body.get("agent") or body.get("actor") or "coordinator")
        if (k_resp := await _reject_if_member_killed(sid, eff_actor)) is not None:
            return k_resp
        try:
            res = await asyncio.to_thread(
                manager.board_service.channel_action,
                str(body.get("action") or body.get("op") or "list"),
                channel=body.get("channel"),
                topic=str(body.get("topic") or ""),
                description=str(body.get("description") or ""),
                members=body.get("members") if isinstance(body.get("members"), list) else None,
                actor=eff_actor,
                swarm_id=sid,
                board_dir=bdir_path,
            )
            ctl = res.get("controlMessage") if isinstance(res.get("controlMessage"), dict) else None
            return JSONResponse({"ok": True, "control_seq": ctl.get("seq") if ctl else None, **res})
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def internal_board_read(request: Request) -> Response:
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        manager._ensure_host_loop(asyncio.get_running_loop())
        if request.method == "POST":
            body, err_resp = await _read_json_body(request)
            if err_resp is not None:
                return err_resp
            assert body is not None
        else:
            qp = request.query_params
            body = dict(qp)
            if qp.get("seqs"):
                try:
                    body["seqs"] = [int(x.strip()) for x in str(qp.get("seqs")).split(",") if x.strip()]
                except ValueError:
                    return JSONResponse({"error": "Invalid seqs"}, status_code=400)
        try:
            sid, bdir_path = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        eff_agent = identity.member_name if identity.is_scoped else (body.get("agent") or body.get("mark_read_by"))
        eff_mark_read = identity.member_name if (identity.is_scoped and body.get("mark_read_by")) else body.get("mark_read_by")
        if (k_resp := await _reject_if_member_killed(sid, eff_agent)) is not None:
            return k_resp

        raw_status = body.get("status")
        is_status = raw_status is True or str(raw_status or "").strip().lower() in ("1", "true", "yes")
        raw_since = body.get("since")
        try:
            since_val = int(raw_since) if raw_since is not None and str(raw_since).strip() != "" else None
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid since"}, status_code=400)
        raw_before = body.get("before_seq") if "before_seq" in body else body.get("beforeSeq")
        try:
            before_val = int(raw_before) if raw_before is not None and str(raw_before).strip() != "" else None
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid before_seq"}, status_code=400)
        raw_inc_arch = body.get("include_archive") if "include_archive" in body else body.get("includeArchive")
        is_inc_arch = raw_inc_arch is True or str(raw_inc_arch or "").strip().lower() in ("1", "true", "yes")
        raw_full = body.get("full")
        is_full = raw_full is True or str(raw_full or "").strip().lower() in ("1", "true", "yes")
        max_lim = 2000 if is_full else 500
        raw_limit = body.get("limit")
        try:
            limit_val = max(1, min(max_lim, int(raw_limit) if raw_limit is not None and str(raw_limit).strip() != "" else 100))
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid limit"}, status_code=400)
        raw_seqs = body.get("seqs")
        try:
            seqs_val = [int(x) for x in raw_seqs] if isinstance(raw_seqs, list) else None
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid seqs"}, status_code=400)

        if bdir_path is None:
            exists = await asyncio.to_thread(manager.store.swarm_exists, sid)
            if not exists:
                if is_status:
                    return JSONResponse({
                        "ok": True,
                        "swarmId": sid,
                        "head": 0,
                        "members": {},
                        "channels": {},
                        "claims": {},
                    })
                return JSONResponse({
                    "ok": True,
                    "swarmId": sid,
                    "head": 0,
                    "count": 0,
                    "messages": [],
                    "members": [],
                })
        raw_search = body.get("search")
        search_val = str(raw_search) if raw_search is not None and str(raw_search).strip() else None
        res = await asyncio.to_thread(
            manager.board_service.read_messages,
            swarm_id=sid,
            since=since_val,
            seqs=seqs_val,
            status=is_status,
            agent=eff_agent,
            channel=body.get("channel"),
            mention=body.get("mention"),
            sender=body.get("sender"),
            msg_type=body.get("kind") or body.get("type"),
            limit=limit_val,
            mark_read_by=eff_mark_read,
            include_archive=is_inc_arch,
            before_seq=before_val,
            search=search_val,
            full=is_full,
            board_dir=bdir_path,
        )
        return JSONResponse({"ok": True, **res})

    async def internal_deliveries_wait(request: Request) -> Response:
        """Zero-zombie reactive wakeup long-poll (`GET /internal/deliveries/wait?swarm=&member=&since=&timeout=`)."""
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        manager._ensure_host_loop(asyncio.get_running_loop())
        qp = request.query_params
        body = dict(qp)
        try:
            sid, _ = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        member_name = identity.member_name if identity.is_scoped else str(qp.get("member") or qp.get("agent") or "").strip()
        if not member_name:
            return JSONResponse({"error": "member is required"}, status_code=400)
        if (k_resp := await _reject_if_member_killed(sid, member_name)) is not None:
            return k_resp

        try:
            since_id = max(0, int(qp.get("since") or "0"))
        except ValueError:
            return JSONResponse({"error": "Invalid since"}, status_code=400)
        try:
            timeout_s = float(qp.get("timeout") or "30.0")
            if not math.isfinite(timeout_s):
                timeout_s = 30.0
        except ValueError:
            return JSONResponse({"error": "Invalid timeout"}, status_code=400)
        ack_flag = str(qp.get("ack") or "").strip().lower() in ("1", "true", "yes")

        res = await manager.store.db.wait_for_deliveries(
            sid,
            member_name,
            since_delivery_id=since_id,
            timeout_seconds=timeout_s,
            ack=ack_flag,
        )
        return JSONResponse(res)

    async def internal_deliveries_claim(request: Request) -> Response:
        """Atomic delivery outbox claim (`pending -> leased` or `pending -> acked` when `ack=true` / `mode='steer'`)."""
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        manager._ensure_host_loop(asyncio.get_running_loop())
        body, err_resp = await _read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None
        try:
            sid, _ = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        member_name = identity.member_name if identity.is_scoped else str(
            body.get("member") or body.get("recipient") or body.get("agent") or ""
        ).strip()
        if not member_name:
            return JSONResponse({"error": "member (or recipient) is required"}, status_code=400)
        if (k_resp := await _reject_if_member_killed(sid, member_name)) is not None:
            return k_resp

        # Optional inline ack of previously leased delivery IDs
        raw_ack_ids = body.get("ackIds") or body.get("ack_ids")
        acked_count = 0
        if isinstance(raw_ack_ids, list) and raw_ack_ids:
            try:
                ack_ids = [int(x) for x in raw_ack_ids]
            except (TypeError, ValueError):
                return JSONResponse({"error": "Invalid ackIds"}, status_code=400)
            acked_count = await asyncio.to_thread(
                manager.store.db.ack_deliveries,
                sid,
                member_name,
                ack_ids,
                lease_owner=str(body.get("leaseOwner") or body.get("lease_owner") or "") or None,
            )
            if bool(body.get("ackOnly") or body.get("ack_only")):
                return JSONResponse({"ok": True, "swarmId": sid, "recipient": member_name, "acked": acked_count, "deliveries": []})

        mode = str(body.get("mode") or "").strip().lower()
        ack_immediate = bool(body.get("ack", False)) or mode == "steer"
        lease_owner = str(body.get("leaseOwner") or body.get("lease_owner") or f"http:{member_name}").strip()
        try:
            lease_s = float(body.get("leaseSeconds") or body.get("lease_seconds") or 30.0)
            limit_val = max(1, min(200, int(body.get("limit") or 50)))
            since_id = max(0, int(body.get("since") or 0))
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid claim parameters"}, status_code=400)

        claimed = await asyncio.to_thread(
            manager.store.db.claim_deliveries,
            sid,
            member_name,
            lease_owner=lease_owner,
            lease_seconds=lease_s,
            limit=limit_val,
            ack=ack_immediate,
            since_delivery_id=since_id,
        )
        if claimed.get("reason") == "killed":
            return JSONResponse({"error": f"Member '{member_name}' is killed"}, status_code=403)
        if ack_immediate and claimed.get("deliveries"):
            acked_seqs = {int(d.get("eventSeq") or 0) for d in claimed["deliveries"] if int(d.get("eventSeq") or 0) > 0}
            if acked_seqs:
                await asyncio.to_thread(
                    manager.store.db.mark_messages_read,
                    sid,
                    member_name,
                    selected_seqs=acked_seqs,
                    advance_contiguous=False,
                    min_last_read_seq=max(acked_seqs),
                )
        return JSONResponse({"ok": True, "acked": acked_count, **claimed})

    async def internal_deliveries_ack(request: Request) -> Response:
        identity, denied = _check_internal_auth(request, manager, effective_bearer)
        if denied is not None:
            return denied
        assert identity is not None
        body, err_resp = await _read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None
        try:
            sid, _ = await _resolve_internal_scope(identity, body)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        member_name = identity.member_name if identity.is_scoped else str(
            body.get("member") or body.get("recipient") or body.get("agent") or ""
        ).strip()
        if not member_name:
            return JSONResponse({"error": "member (or recipient) is required"}, status_code=400)
        if (k_resp := await _reject_if_member_killed(sid, member_name)) is not None:
            return k_resp
        raw_ids = body.get("deliveryIds") or body.get("delivery_ids") or body.get("ackIds") or []
        if not isinstance(raw_ids, list):
            return JSONResponse({"error": "deliveryIds must be a list"}, status_code=400)
        try:
            ids = [int(x) for x in raw_ids]
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid deliveryIds"}, status_code=400)
        acked = await asyncio.to_thread(
            manager.store.db.ack_deliveries,
            sid,
            member_name,
            ids,
            lease_owner=str(body.get("leaseOwner") or body.get("lease_owner") or "") or None,
        )
        return JSONResponse({"ok": True, "swarmId": sid, "recipient": member_name, "acked": acked})

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/board", board_get, methods=["GET"]),
            Route("/board/events", board_events, methods=["GET"]),
            Route("/board/frame", board_frame, methods=["GET"]),
            Route("/board/raw", board_raw, methods=["GET"]),
            Route("/board/member/history", board_member_history, methods=["GET"]),
            Route("/board/preload.js", board_preload_js, methods=["GET"]),
            Route("/board/api/swarm", board_get, methods=["GET"]),
            Route("/board/api/swarm/raw", board_raw, methods=["GET"]),
            Route("/board/api/frame", board_frame, methods=["GET"]),
            Route("/board/api/raw", board_raw, methods=["GET"]),
            Route("/board/api/member/history", board_member_history, methods=["GET"]),
            Route("/board/api/events", board_events, methods=["GET"]),
            Route("/board/ui", board_ui, methods=["GET"]),
            Route("/board/{asset_name}", board_ui_asset, methods=["GET"]),
            Route("/internal/board/post", internal_board_post, methods=["POST"]),
            Route("/internal/board/claim", internal_board_claim, methods=["POST"]),
            Route("/internal/board/release", internal_board_release, methods=["POST"]),
            Route("/internal/board/channel", internal_board_channel, methods=["POST"]),
            Route("/internal/board/read", internal_board_read, methods=["GET", "POST"]),
            Route("/internal/deliveries/wait", internal_deliveries_wait, methods=["GET"]),
            Route("/internal/deliveries/claim", internal_deliveries_claim, methods=["POST"]),
            Route("/internal/deliveries/ack", internal_deliveries_ack, methods=["POST"]),
        ],
    )
    app.state.bearer_token = effective_bearer
    return app


def _bind_available_socket(host: str, port: int) -> tuple[socket.socket, int]:
    """Bind `host:port` exclusively and verify loopback handshake so Windows blackholed ports are skipped."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    bind_host = "127.0.0.1" if host == "localhost" else host
    if port == 0:
        candidates = [
            *random.sample(range(52000, 53000), 12),
            *random.sample(range(18000, 20000), 12),
            *random.sample(range(9920, 10999), 12),
            0,
        ]
    else:
        candidates = [port, *[p for p in range(max(port + 1, 9911), 10000)], 0]

    last_err: Exception | None = None
    for cand in candidates:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            elif os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_host, cand))
            sock.listen(2048)
            bound_port = int(sock.getsockname()[1])
            if bind_host in ("127.0.0.1", "::1"):
                probe = socket.socket(family, socket.SOCK_STREAM)
                conn = None
                try:
                    probe.settimeout(0.25)
                    probe.connect((bind_host, bound_port))
                    sock.settimeout(0.25)
                    conn, _ = sock.accept()
                finally:
                    sock.settimeout(None)
                    if conn is not None:
                        try:
                            conn.close()
                        except OSError:
                            pass
                    try:
                        probe.close()
                    except OSError:
                        pass
            sock.setblocking(False)
            return sock, bound_port
        except OSError as exc:
            last_err = exc
            try:
                sock.close()
            except OSError:
                pass
    raise RuntimeError(f"Failed to bind A2A HTTP server socket on {host}: {last_err}")


class EmbeddedA2AHttpController:
    """Runs the hardened Observer + Internal Delivery HTTP server with mandatory CSPRNG bearer auth."""

    def __init__(self, manager: runtime_mod.SwarmManager) -> None:
        self._manager = manager
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None
        self._sock: socket.socket | None = None
        self.url: str | None = None
        self.bearer_token: str | None = None
        self.token_file: Path | None = None
        self._atexit_registered = False

    def is_running(self) -> bool:
        return (
            self._thread is not None
            and self._thread.is_alive()
            and self._server is not None
            and not self._server.should_exit
        )

    def start(self, host: str = "127.0.0.1", port: int = 9910) -> str:
        if self.is_running() and self.url:
            os.environ["HERMES_A2A_HTTP_URL"] = self.url
            self._manager.set_http_url(self.url)
            self._register_self()
            return self.url

        env_tok = (os.environ.get("HERMES_A2A_HTTP_TOKEN") or "").strip()
        if host not in ("127.0.0.1", "localhost", "::1") and not env_tok:
            raise ValueError("Refusing non-loopback bind without HERMES_A2A_HTTP_TOKEN set.")

        # Always generate/resolve a non-empty per-boot CSPRNG bearer token and secure internal_token file (0o600 / user-only ACL)
        tok_file = self._manager.store.state_dir / "internal_token"
        if env_tok:
            token = env_tok
            if not tok_file.is_file():
                store.write_secret_file_atomic(tok_file, self._manager.get_internal_token())
        else:
            existing_tok = _read_token_file_plain(tok_file)
            token = existing_tok or secrets.token_urlsafe(32)
            store.write_secret_file_atomic(tok_file, token)
            with self._manager._lock:
                self._manager._internal_token = token
                self._manager._internal_token_file = tok_file

        self.bearer_token = token
        self.token_file = tok_file

        sock, bound_port = _bind_available_socket(host, int(port))
        client_host = "127.0.0.1" if host in ("0.0.0.0", "") else ("::1" if host in ("::", "[::]") else host)
        host_fmt = f"[{client_host}]" if ":" in client_host and not client_host.startswith("[") else client_host
        self.url = f"http://{host_fmt}:{bound_port}"
        os.environ["HERMES_A2A_HTTP_URL"] = self.url
        self._manager.set_http_url(self.url)
        self._sock = sock

        app = create_a2a_app(self._manager, http_url=self.url, bearer_token=token)
        config = uvicorn.Config(app, host=host, port=bound_port, log_level="warning")
        self._server = uvicorn.Server(config)

        def _run() -> None:
            assert self._server is not None
            try:
                asyncio.run(self._server.serve(sockets=[sock]))
            finally:
                try:
                    sock.close()
                except OSError:
                    pass

        self._thread = threading.Thread(target=_run, name="hermes-a2a-http", daemon=True)
        self._thread.start()
        self._register_self()
        if not self._atexit_registered:
            atexit.register(self.stop)
            self._atexit_registered = True
        return self.url

    def _register_self(self, swarm_id: str | None = None) -> None:
        if not self.url:
            return
        sid = store.sanitize_swarm_id(swarm_id or os.environ.get("HERMES_A2A_SWARM_ID")) or "default"
        meta = self._manager.store.read_meta(sid) or {}
        ws = self._manager.get_default_workdir(sid) or meta.get("workspace")
        try:
            store.register_server_instance(
                http_url=self.url,
                swarm_id=sid,
                workspace=ws,
                conversation_id=meta.get("primaryConversationId") or meta.get("coordinatorConversationId"),
                conversation_ids=list(meta.get("conversationIds") or []),
                token_file=self.token_file,
                state_dir=self._manager._state_dir,
            )
        except Exception:
            pass

    def stop(self) -> bool:
        old_url = self.url
        had_server = self._server is not None
        with _SSE_SUBSCRIBERS_LOCK:
            qs = list(_ACTIVE_SSE_QUEUES)
        for q in qs:
            try:
                q.put_nowait(None)
            except Exception:
                pass
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._server = None
        self._thread = None
        self.url = None
        self._manager.set_http_url(None)
        if old_url:
            try:
                store.unregister_server_instance(http_url=old_url, state_dir=self._manager._state_dir)
            except Exception:
                pass
        return had_server
