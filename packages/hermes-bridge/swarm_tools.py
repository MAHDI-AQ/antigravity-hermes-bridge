"""Thin loopback-HTTP-only client and session-binding state for antigravity-hermes-bridge.

Pure Python standard library only. Zero disk board fallbacks, zero Win32 ctypes
locking, zero hardcoded personal paths, and zero LLM-supplied transport args.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_STATE_KEY = "session_bindings"
_MAX_BINDINGS = 256
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_DEFAULT_HTTP_TIMEOUT_S = 15.0
_HOOK_HTTP_TIMEOUT_S = 2.5
PROMPT_SECTION_MAX_CHARS = 700


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all 3xx HTTP redirects so Bearer tokens never leave loopback."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"HTTP redirect ({code}) disabled for loopback swarm bridge", headers, fp
        )


_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def validate_loopback_url(raw_url: str | None) -> str:
    """Validate and normalize a strict loopback `http://` base URL."""
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("Swarm HTTP URL is required.")
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "http" or host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Non-loopback or non-http URL rejected: {raw_url!r}")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Swarm HTTP URL must not contain credentials, query, or fragment.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in swarm HTTP URL: {raw_url!r}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Port out of range in swarm HTTP URL: {raw_url!r}")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"http://{netloc}{parts.path.rstrip('/')}"


class _BindingStore:
    """Thread-safe map of Hermes `session_id` -> swarm binding persisted in `ctx.state`."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state: Any = None
        self._bindings: dict[str, dict[str, Any]] = {}

    def attach_state(self, state: Any) -> None:
        with self._lock:
            self._state = state
            self._bindings.clear()
            if state is None or not callable(getattr(state, "get", None)):
                return
            try:
                stored = state.get(_STATE_KEY, {})
            except Exception:
                return
            if isinstance(stored, dict):
                self._bindings.update({k.strip(): dict(v) for k, v in stored.items() if isinstance(k, str) and k.strip() and isinstance(v, dict)})

    def reset_memory(self) -> None:
        with self._lock:
            self._bindings.clear()
            self._state = None

    def _persist_locked(self) -> None:
        if len(self._bindings) > _MAX_BINDINGS:
            ordered = sorted(self._bindings.items(), key=lambda kv: float(kv[1].get("updated_at") or 0.0))
            for old_sid, _ in ordered[: len(self._bindings) - _MAX_BINDINGS]:
                self._bindings.pop(old_sid, None)
        state = self._state
        if state is not None and callable(getattr(state, "set", None)):
            try:
                state.set(_STATE_KEY, {k: dict(v) for k, v in self._bindings.items()})
            except Exception:
                pass

    def get(self, session_id: str | None) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            rec = self._bindings.get(sid)
            return dict(rec) if rec is not None else None

    def bind(
        self, *, session_id: str, swarm_id: str, agent: str, role: str,
        http_url: str, cap_token: str, conversation_id: str = "", task_id: str = "",
    ) -> dict[str, Any]:
        sid, clean_swarm = str(session_id or "").strip(), str(swarm_id or "").strip()
        clean_agent, clean_tok = str(agent or "").strip().lstrip("@"), str(cap_token or "").strip()
        if not sid or not clean_swarm or not clean_agent or not clean_tok:
            raise ValueError("session_id, swarm_id, agent, and cap_token are required")
        clean_url, now = validate_loopback_url(http_url), time.time()
        with self._lock:
            prev = self._bindings.get(sid) or {}
            record: dict[str, Any] = {
                "session_id": sid, "swarm_id": clean_swarm, "agent": clean_agent,
                "role": str(role or "worker").strip() or "worker", "http_url": clean_url,
                "cap_token": clean_tok, "conversation_id": str(conversation_id or "").strip(),
                "task_id": str(task_id or "").strip(), "revoked": False, "revoke_reason": "",
                "compacted": False, "compaction_note": "",
                "last_read_seq": int(prev.get("last_read_seq") or 0),
                "last_delivery_id": int(prev.get("last_delivery_id") or 0),
                "claims": list(prev.get("claims") or []) if prev.get("swarm_id") == clean_swarm else [],
                "bound_at": now, "updated_at": now,
            }
            self._bindings[sid] = record
            self._persist_locked()
            return dict(record)

    def unbind(self, *, session_id: str, reason: str = "", revoke: bool = True) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id is required")
        clean_reason = str(reason or "").strip() or "Worker session terminated by swarm"
        with self._lock:
            existing = self._bindings.get(sid)
            if not revoke:
                removed = self._bindings.pop(sid, None) is not None
                if removed:
                    self._persist_locked()
                return {"ok": True, "unbound": removed, "revoked": False, "session_id": sid}
            tombstone = dict(existing) if existing else {"session_id": sid, "swarm_id": "", "agent": "", "role": "worker", "http_url": ""}
            tombstone.update({"cap_token": "", "revoked": True, "revoke_reason": clean_reason, "claims": [], "updated_at": time.time()})
            self._bindings[sid] = tombstone
            self._persist_locked()
            return {"ok": True, "unbound": True, "revoked": True, "session_id": sid, "reason": clean_reason}

    def update(self, session_id: str | None, **fields: Any) -> None:
        sid = str(session_id or "").strip()
        if not sid:
            return
        with self._lock:
            rec = self._bindings.get(sid)
            if rec is not None and any(rec.get(k) != v for k, v in fields.items()):
                rec.update(fields)
                rec["updated_at"] = time.time()
                self._persist_locked()

    def mark_revoked(self, session_id: str | None, reason: str) -> None:
        self.update(session_id, cap_token="", revoked=True, revoke_reason=str(reason or "Member killed").strip(), claims=[])

    def migrate_compaction(self, *, session_id: str, old_session_id: str = "", note: str = "") -> bool:
        new_sid, old_sid = str(session_id or "").strip(), str(old_session_id or "").strip()
        with self._lock:
            src = self._bindings.get(old_sid if (old_sid and old_sid in self._bindings) else new_sid)
            if src is None:
                return False
            migrated = dict(src)
            if new_sid:
                migrated["session_id"] = new_sid
            migrated.update({"compacted": True, "compaction_note": note, "updated_at": time.time()})
            if old_sid and new_sid and old_sid != new_sid:
                self._bindings.pop(old_sid, None)
            if new_sid:
                self._bindings[new_sid] = migrated
            self._persist_locked()
            return True

    def consume_compaction(self, session_id: str | None) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            rec = self._bindings.get(sid)
            if rec is None or not rec.get("compacted"):
                return None
            snap = dict(rec)
            rec.update({"compacted": False, "compaction_note": "", "updated_at": time.time()})
            self._persist_locked()
            return snap


_STORE = _BindingStore()
_ENV_COMPACTION_LOCK = threading.Lock()
_ENV_COMPACTION_NOTE: str | None = None


def attach_state(state: Any) -> None:
    _STORE.attach_state(state)


def reset_state_for_tests() -> None:
    global _ENV_COMPACTION_NOTE
    _STORE.reset_memory()
    with _ENV_COMPACTION_LOCK:
        _ENV_COMPACTION_NOTE = None


def bind_session_rpc(params: Mapping[str, Any] | None = None, *, session_id: str | None = None) -> dict[str, Any]:
    p = dict(params or {})
    rec = _STORE.bind(
        session_id=str(session_id or p.get("session_id") or p.get("sessionId") or "").strip(),
        swarm_id=str(p.get("swarm_id") or p.get("swarmId") or p.get("swarm") or "").strip(),
        agent=str(p.get("agent") or p.get("member") or p.get("member_name") or p.get("worker_name") or "").strip(),
        role=str(p.get("role") or "worker").strip() or "worker",
        http_url=str(p.get("http_url") or p.get("httpUrl") or p.get("url") or "").strip(),
        cap_token=str(p.get("cap_token") or p.get("capToken") or p.get("token") or p.get("http_token") or "").strip(),
        conversation_id=str(p.get("conversation_id") or p.get("conversationId") or ""),
        task_id=str(p.get("task_id") or p.get("taskId") or ""),
    )
    return {k: rec[k] for k in ("session_id", "swarm_id", "agent", "role", "http_url")} | {"ok": True, "bound": True}


def unbind_session_rpc(params: Mapping[str, Any] | None = None, *, session_id: str | None = None) -> dict[str, Any]:
    p = dict(params or {})
    sid = str(session_id or p.get("session_id") or p.get("sessionId") or "").strip()
    reason = str(p.get("reason") or p.get("end_reason") or "").strip()
    return _STORE.unbind(session_id=sid, reason=reason, revoke=False if bool(p.get("remove")) else bool(p.get("revoke", True)))


def _read_env_fallback() -> dict[str, Any] | None:
    swarm_id = (os.environ.get("HERMES_SWARM_ID") or "").strip()
    if not swarm_id:
        return None
    token = (os.environ.get("HERMES_SWARM_CAP_TOKEN") or "").strip() or (os.environ.get("HERMES_SWARM_HTTP_TOKEN") or "").strip()
    if not token:
        token_file = (os.environ.get("HERMES_SWARM_TOKEN_FILE") or "").strip()
        if token_file:
            try:
                p = Path(token_file)
                token = p.read_text(encoding="utf-8", errors="replace").strip() if p.is_file() else ""
            except OSError:
                token = ""
    return {
        "session_id": "", "swarm_id": swarm_id,
        "agent": (os.environ.get("HERMES_SWARM_AGENT") or "").strip().lstrip("@") or "worker",
        "role": (os.environ.get("HERMES_SWARM_ROLE") or "worker").strip() or "worker",
        "http_url": (os.environ.get("HERMES_SWARM_HTTP_URL") or "").strip(),
        "cap_token": token, "revoked": False, "revoke_reason": "", "claims": [],
        "last_read_seq": 0, "last_delivery_id": 0, "source": "env",
    }


def _resolve_active_binding(session_id: str | None) -> tuple[dict[str, Any] | None, bool]:
    rec = _STORE.get(session_id)
    if rec is not None:
        return rec, bool(rec.get("revoked"))
    return _read_env_fallback(), False


def resolve_session_context(session_id: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    rec, revoked = _resolve_active_binding(session_id)
    if rec is None:
        return None, {"ok": False, "error": "swarm_not_bound", "retryable": False, "detail": "No active swarm binding for this session."}
    if revoked:
        return None, {"ok": False, "error": "swarm_session_revoked", "revoked": True, "retryable": False, "detail": rec.get("revoke_reason") or "Worker terminated by swarm"}
    return rec, None


def _http_json(
    method: str, http_url: str, path: str, *, cap_token: str,
    payload: dict[str, Any] | None = None, query: Mapping[str, Any] | None = None,
    timeout: float = _DEFAULT_HTTP_TIMEOUT_S, session_id: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Single authenticated loopback HTTP JSON request; rejects 3xx redirects and never retries 401/403."""
    try:
        base_url = validate_loopback_url(http_url)
    except ValueError as exc:
        return None, {"ok": False, "error": "invalid_loopback_url", "detail": str(exc), "retryable": False}

    full_url = f"{base_url}{path if path.startswith('/') else '/' + path}"
    if query:
        qs = urllib.parse.urlencode([(k, str(v)) for k, v in query.items() if v is not None and str(v) != ""])
        if qs:
            full_url = f"{full_url}?{qs}"
    final_parts = urllib.parse.urlsplit(full_url)
    if final_parts.scheme != "http" or (final_parts.hostname or "").lower() not in _LOOPBACK_HOSTS:
        return None, {"ok": False, "error": "invalid_loopback_url", "detail": "Refused non-loopback target", "retryable": False}

    headers: dict[str, str] = {"Accept": "application/json"}
    if cap_token:
        headers["Authorization"] = f"Bearer {cap_token}"
    data: bytes | None = None
    if method.upper() == "POST":
        headers["Content-Type"] = "application/json"
        data = json.dumps({k: v for k, v in (payload or {}).items() if v is not None}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(full_url, data=data, headers=headers, method=method.upper())
    try:
        with _HTTP_OPENER.open(req, timeout=max(0.5, float(timeout))) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                return None, {"ok": False, "error": "response_too_large", "retryable": False}
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            return (parsed if isinstance(parsed, dict) else {"data": parsed}), None
    except urllib.error.HTTPError as exc:
        err_msg = str(exc.reason or f"HTTP {exc.code}")
        try:
            body_raw = exc.read(65536)
            err_obj = json.loads(body_raw.decode("utf-8", errors="replace")) if body_raw else None
            if isinstance(err_obj, dict) and err_obj.get("error"):
                err_msg = str(err_obj["error"])
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if exc.code == 403 and "killed" in err_msg.lower():
            _STORE.mark_revoked(session_id, err_msg)
            return None, {"ok": False, "error": err_msg, "status": 403, "revoked": True, "retryable": False}
        out: dict[str, Any] = {"ok": False, "error": err_msg, "status": int(exc.code), "retryable": int(exc.code) >= 500}
        if exc.code == 409:
            out["conflict"] = True
        return None, out
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, {"ok": False, "error": "swarm_server_unreachable", "retryable": True, "detail": str(exc)[:300]}
    except ValueError as exc:
        return None, {"ok": False, "error": f"invalid_json_response: {exc}", "retryable": False}


def _extract_agent_claims(claims_map: Any, agent: str) -> list[str]:
    if not isinstance(claims_map, dict) or not agent:
        return []
    alow = agent.strip().lower()
    return sorted({str(c.get("scope") or s) for s, c in claims_map.items() if isinstance(c, dict) and str(c.get("holder") or "").strip().lower() == alow})


def _post_bound(
    session_id: str | None, path: str, build_payload: Callable[[dict[str, Any]], dict[str, Any]],
    *, timeout: float = _DEFAULT_HTTP_TIMEOUT_S,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    ctx, err = resolve_session_context(session_id)
    if err is not None:
        return None, None, err
    assert ctx is not None
    resp, http_err = _http_json("POST", ctx["http_url"], path, cap_token=ctx["cap_token"], payload=build_payload(ctx), timeout=timeout, session_id=session_id)
    return ctx, resp, http_err


def swarm_post(
    summary: str, *, details: str = "", kind: str = "post", channel: str = "",
    files: list[str] | None = None, reply_to: int | None = None,
    to: list[str] | None = None, thread_id: str | None = None, session_id: str | None = None,
) -> dict[str, Any]:
    clean_summary = str(summary or "").strip()
    if not clean_summary:
        return {"ok": False, "error": "summary is required", "retryable": False}
    ctx, resp, err = _post_bound(
        session_id, "/internal/board/post",
        lambda c: {
            "swarmId": c["swarm_id"], "sender": c["agent"], "agent": c["agent"], "senderRole": c["role"],
            "summary": clean_summary, "details": str(details or ""),
            "kind": str(kind or "post").strip() or "post", "channel": str(channel or "main").strip() or "main",
            "files": [str(f) for f in files if str(f).strip()] if isinstance(files, list) else None,
            "reply_to": int(reply_to) if reply_to is not None else None,
            "to": [str(t) for t in to if str(t).strip()] if isinstance(to, list) else None,
            "thread_id": str(thread_id) if thread_id else None, "task_id": c.get("task_id") or None,
        },
    )
    if err is not None:
        return err
    assert ctx is not None and resp is not None
    seq = resp.get("seq")
    if isinstance(seq, int) and seq > int(ctx.get("last_read_seq") or 0):
        _STORE.update(session_id, last_read_seq=seq)
    return {"ok": True, "source": "http", "swarmId": ctx["swarm_id"], "seq": seq, "message": resp, **resp}


def swarm_read(
    *, since: int = 0, seqs: list[int] | None = None, status: bool = False, channel: str = "",
    mention: str = "", sender: str = "", kind: str = "", mark_read_by: str = "",
    limit: int = 100, include_archive: bool = False, before_seq: int | None = None,
    search: str = "", full: bool = False, session_id: str | None = None,
) -> dict[str, Any]:
    ctx, resp, err = _post_bound(
        session_id, "/internal/board/read",
        lambda c: {
            "swarmId": c["swarm_id"], "agent": c["agent"], "since": max(0, int(since or 0)),
            "status": bool(status), "limit": max(1, min(500, int(limit or 100))),
            "include_archive": bool(include_archive), "full": bool(full),
            "seqs": [int(x) for x in seqs] if isinstance(seqs, list) and seqs else None,
            "channel": str(channel) or None, "mention": str(mention) or None, "sender": str(sender) or None,
            "kind": str(kind) or None, "mark_read_by": str(mark_read_by) or None,
            "before_seq": int(before_seq) if before_seq is not None else None, "search": str(search) or None,
        },
    )
    if err is not None:
        return err
    assert ctx is not None and resp is not None
    msgs = resp.get("messages")
    if isinstance(msgs, list) and msgs:
        max_seen = max((int(m.get("seq") or 0) for m in msgs if isinstance(m, dict)), default=0)
        if max_seen > int(ctx.get("last_read_seq") or 0):
            _STORE.update(session_id, last_read_seq=max_seen)
    if isinstance(resp.get("claims"), dict):
        _STORE.update(session_id, claims=_extract_agent_claims(resp["claims"], ctx["agent"]))
    return {"ok": True, "source": "http", **resp}


def swarm_claim(scope: str, *, notes: str = "", session_id: str | None = None) -> dict[str, Any]:
    clean_scope = str(scope or "").strip()
    if not clean_scope:
        return {"ok": False, "error": "scope is required", "retryable": False}
    ctx, resp, err = _post_bound(
        session_id, "/internal/board/claim",
        lambda c: {"swarmId": c["swarm_id"], "agent": c["agent"], "holder": c["agent"], "scope": clean_scope, "notes": str(notes or ""), "task_id": c.get("task_id") or None},
    )
    if err is not None:
        return err
    assert ctx is not None and resp is not None
    _STORE.update(session_id, claims=_extract_agent_claims(resp.get("claims"), ctx["agent"]) or sorted({*(ctx.get("claims") or []), clean_scope}))
    return {"ok": True, "source": "http", **resp}


def swarm_release(*, scope: str = "", session_id: str | None = None) -> dict[str, Any]:
    ctx, resp, err = _post_bound(
        session_id, "/internal/board/release",
        lambda c: {"swarmId": c["swarm_id"], "agent": c["agent"], "holder": c["agent"], "scope": str(scope or "").strip() or None},
    )
    if err is not None:
        return err
    assert ctx is not None and resp is not None
    _STORE.update(session_id, claims=_extract_agent_claims(resp.get("claims"), ctx["agent"]))
    return {"ok": True, "source": "http", **resp}


def swarm_status(*, session_id: str | None = None) -> dict[str, Any]:
    return swarm_read(status=True, session_id=session_id)


def swarm_wait(*, since: int = 0, mentions_only: bool = True, timeout_seconds: float = 120.0, session_id: str | None = None) -> dict[str, Any]:
    ctx, err = resolve_session_context(session_id)
    if err is not None:
        return err
    assert ctx is not None
    try:
        raw_t = float(timeout_seconds)
    except (TypeError, ValueError):
        raw_t = 120.0
    deadline = time.monotonic() + max(0.05, min(600.0, raw_t if math.isfinite(raw_t) else 120.0))
    since_seq = max(0, int(since or 0))

    if not mentions_only:
        stop_ev, sleep_s = threading.Event(), 0.25
        while True:
            res = swarm_read(since=since_seq, limit=50, session_id=session_id)
            if not res.get("ok"):
                return res
            alow = ctx["agent"].lower()
            matched = [m for m in (res.get("messages") or []) if isinstance(m, dict) and not isinstance(m.get("control"), dict) and int(m.get("seq") or 0) > since_seq and str(m.get("sender") or "").strip().lower() != alow]
            if matched:
                return {"ok": True, "source": "http", "woken": True, "timedOut": False, "reason": "message", "swarmId": ctx["swarm_id"], "head": res.get("head", 0), "messages": matched}
            rem = deadline - time.monotonic()
            if rem <= 0:
                return {"ok": True, "source": "http", "woken": False, "timedOut": True, "reason": "timeout", "swarmId": ctx["swarm_id"], "head": res.get("head", 0), "messages": []}
            stop_ev.wait(min(sleep_s, rem))
            sleep_s = min(1.0, sleep_s * 1.5)

    last_did, last_head = int(ctx.get("last_delivery_id") or 0), 0
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return {"ok": True, "source": "http", "woken": False, "timedOut": True, "reason": "timeout", "swarmId": ctx["swarm_id"], "head": last_head, "deliveries": [], "messages": []}
        chunk = min(rem, 120.0)
        resp, http_err = _http_json(
            "GET", ctx["http_url"], "/internal/deliveries/wait", cap_token=ctx["cap_token"],
            query={"swarm": ctx["swarm_id"], "member": ctx["agent"], "since": last_did, "timeout": f"{chunk:.3f}", "ack": "true"},
            timeout=chunk + 10.0, session_id=session_id,
        )
        if http_err is not None:
            return http_err
        assert resp is not None
        last_head = int(resp.get("head") or last_head)
        new_did = int(resp.get("lastDeliveryId") or last_did)
        if new_did > last_did:
            last_did = new_did
            _STORE.update(session_id, last_delivery_id=last_did)
        reason = str(resp.get("reason") or "")
        if reason in ("killed", "swarm_closed"):
            if reason == "killed":
                _STORE.mark_revoked(session_id, "Member killed")
            return {"ok": True, "source": "http", "messages": [], **resp}
        relevant = [d for d in (resp.get("deliveries") or []) if isinstance(d, dict) and (since_seq == 0 or int(d.get("eventSeq") or 0) > since_seq or int(d.get("eventSeq") or 0) == 0)]
        if relevant:
            msgs = [{**(d.get("payload") if isinstance(d.get("payload"), Mapping) else {}), "seq": int((d.get("payload") or {}).get("seq") or d.get("eventSeq") or 0), "kind": (d.get("payload") or {}).get("kind") or d.get("kind") or "post", "cause": d.get("cause") or "", "deliveryId": d.get("deliveryId")} for d in relevant]
            max_seq = max((int(m.get("seq") or 0) for m in msgs), default=0)
            if max_seq > int(ctx.get("last_read_seq") or 0):
                _STORE.update(session_id, last_read_seq=max_seq)
            return {"ok": True, "source": "http", **resp, "deliveries": relevant, "messages": msgs}
        if resp.get("timedOut") and (deadline - time.monotonic()) <= 0.05:
            return {"ok": True, "source": "http", "messages": [], **resp}


def swarm_channel(*, action: str = "list", channel: str = "", topic: str = "", members: list[str] | None = None, session_id: str | None = None) -> dict[str, Any]:
    _, resp, err = _post_bound(
        session_id, "/internal/board/channel",
        lambda c: {"swarmId": c["swarm_id"], "agent": c["agent"], "action": str(action or "list").strip().lower() or "list", "channel": str(channel) or None, "topic": str(topic) or None, "members": [str(m) for m in members if str(m).strip()] if isinstance(members, list) else None},
    )
    return err if err is not None else {"ok": True, "source": "http", **(resp or {})}


def ack_deliveries(delivery_ids: list[int], *, session_id: str | None = None) -> dict[str, Any]:
    _, resp, err = _post_bound(
        session_id, "/internal/deliveries/ack",
        lambda c: {"swarmId": c["swarm_id"], "member": c["agent"], "deliveryIds": [int(x) for x in delivery_ids if int(x) > 0]},
        timeout=_HOOK_HTTP_TIMEOUT_S,
    )
    return err if err is not None else {"ok": True, "source": "http", **(resp or {})}


def render_prompt_brief(session_id: str | None) -> str:
    """Return O(1) empty string for non-swarm sessions, or concise P2P brief when bound."""
    rec, revoked = _resolve_active_binding(session_id)
    if rec is None or revoked:
        return ""
    claims = rec.get("claims") or []
    claims_note = f" Active claims: {', '.join(claims)}." if claims else ""
    seq_note = f" lastReadSeq={rec['last_read_seq']}." if rec.get("last_read_seq") else ""
    return (
        f"Swarm Bridge active — agent: {rec['agent']}, role: {rec['role']}, swarm: {rec['swarm_id']}.{seq_note}{claims_note} "
        "Coordinate peer-to-peer with native swarm_* tools (swarm_post, swarm_read, swarm_claim, swarm_release, "
        "swarm_status, swarm_wait, swarm_channel). Address peers directly with @peer, channels with @#channel, or @all; "
        "start final completion posts with [done] after @mention, and release claims with swarm_release when finished."
    )[:PROMPT_SECTION_MAX_CHARS]


def migrate_compaction_binding(*, session_id: str, old_session_id: str = "", kind: Any = None, reason: Any = None) -> bool:
    global _ENV_COMPACTION_NOTE
    note = f"kind={kind or 'compaction'}, reason={reason or 'context_limit'}"
    if _STORE.migrate_compaction(session_id=session_id, old_session_id=old_session_id, note=note):
        return True
    env_rec = _read_env_fallback()
    if env_rec is not None:
        with _ENV_COMPACTION_LOCK:
            _ENV_COMPACTION_NOTE = f"[Swarm Bridge Post-Compaction Reminder] You are {env_rec['agent']} ({env_rec['role']}) in swarm {env_rec['swarm_id']} ({note}). Call swarm_read to refresh recent peer messages."
        return True
    return False


def pre_llm_call_check(session_id: str | None) -> dict[str, str] | None:
    """Block revoked workers fail-closed, emit post-compaction note, or claim pending deliveries."""
    global _ENV_COMPACTION_NOTE
    rec, revoked = _resolve_active_binding(session_id)
    if rec is None:
        return None
    if revoked:
        return {"action": "block", "message": f"Swarm worker terminated: {rec.get('revoke_reason') or 'Worker terminated by swarm'}"}

    parts: list[str] = []
    compacted = _STORE.consume_compaction(session_id)
    if compacted is not None:
        claims = compacted.get("claims") or []
        parts.append(
            f"[Swarm Bridge Post-Compaction Reminder] You are {compacted['agent']} ({compacted['role']}) in swarm {compacted['swarm_id']} "
            f"(lastReadSeq={compacted.get('last_read_seq', 0)}).{f' Active claims: {chr(44).join(claims)}.' if claims else ''} Call swarm_read if you need recent peer messages."
        )
    elif rec.get("source") == "env":
        with _ENV_COMPACTION_LOCK:
            if _ENV_COMPACTION_NOTE:
                parts.append(_ENV_COMPACTION_NOTE)
                _ENV_COMPACTION_NOTE = None

    if rec.get("http_url") and rec.get("cap_token"):
        resp, http_err = _http_json(
            "POST", rec["http_url"], "/internal/deliveries/claim", cap_token=rec["cap_token"],
            payload={"swarmId": rec["swarm_id"], "member": rec["agent"], "mode": "steer", "ack": True, "leaseOwner": f"hook:{session_id or rec['agent']}", "limit": 20},
            timeout=_HOOK_HTTP_TIMEOUT_S, session_id=session_id,
        )
        if http_err is not None and http_err.get("revoked"):
            return {"action": "block", "message": f"Swarm worker terminated: {http_err.get('error', 'killed')}"}
        deliveries = [d for d in ((resp or {}).get("deliveries") or []) if isinstance(d, dict)]
        if deliveries:
            max_did = max((int(d.get("deliveryId") or 0) for d in deliveries), default=0)
            if max_did > int(rec.get("last_delivery_id") or 0):
                _STORE.update(session_id, last_delivery_id=max_did)
            lines = ["[Swarm Board Update — Pending Deliveries]"]
            for d in deliveries[:10]:
                p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                seq = int(d.get("eventSeq") or p.get("seq") or 0)
                lines.append(f"- {'#' + str(seq) + ' ' if seq > 0 else ''}[{p.get('channel') or 'main'}] @{p.get('sender') or d.get('cause') or 'peer'}: {str(p.get('summary') or p.get('details') or d.get('kind') or '').strip()[:280]}")
            lines.append("Review and respond on the board with swarm_post / swarm_read if needed.")
            parts.append("\n".join(lines))
    return {"context": "\n\n".join(parts)} if parts else None


def get_unreleased_claims(session_id: str | None) -> list[str]:
    rec, revoked = _resolve_active_binding(session_id)
    if rec is None or revoked:
        return []
    if rec.get("http_url") and rec.get("cap_token"):
        resp, http_err = _http_json(
            "POST", rec["http_url"], "/internal/board/read", cap_token=rec["cap_token"],
            payload={"swarmId": rec["swarm_id"], "agent": rec["agent"], "status": True},
            timeout=_HOOK_HTTP_TIMEOUT_S, session_id=session_id,
        )
        if http_err is None and isinstance(resp, dict) and isinstance(resp.get("claims"), dict):
            held = _extract_agent_claims(resp["claims"], rec["agent"])
            _STORE.update(session_id, claims=held)
            return held
    return list(rec.get("claims") or [])


def _p(kind: str, description: str, **extra: Any) -> dict[str, Any]:
    return {"type": kind, "description": description, **extra}


SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "swarm_post": (
        "Post a message to the Swarm Board over loopback HTTP. Support peer-to-peer mentions (@peer, @#channel, @all, @coordinator); start final completion posts with [done] after the @mention.",
        {
            "summary": _p("string", "Concise summary line (non-empty). Include @peer, @#channel, or @all targets here.", minLength=1),
            "details": _p("string", "Optional extended markdown details or findings.", default=""),
            "kind": _p("string", "Message kind.", enum=["post", "question", "decision", "handoff", "escalation", "digest", "ack", "system", "blocker", "approval_request", "handoff_ready"], default="post"),
            "channel": _p("string", "Board channel (defaults to main).", default=""),
            "files": _p("array", "Optional referenced file paths.", items={"type": "string"}),
            "reply_to": _p("integer", "Optional sequence number replied to."),
            "to": _p("array", "Optional explicit @peer, @#channel, or @all targets.", items={"type": "string"}),
            "thread_id": _p("string", "Optional thread identifier."),
        },
        ["summary"],
    ),
    "swarm_read": (
        "Read Swarm Board messages oldest-first with sequence, channel, mention, sender, kind, search, status, and mark_read_by filters.",
        {
            "since": _p("integer", "Return messages with seq > since.", minimum=0, default=0),
            "seqs": _p("array", "Optional exact sequence numbers.", items={"type": "integer"}),
            "status": _p("boolean", "If true, return roster status instead of messages.", default=False),
            "channel": _p("string", "Optional channel filter ('*' for all channels, or topic slug).", default=""),
            "mention": _p("string", "Optional @mention filter.", default=""),
            "sender": _p("string", "Optional sender filter.", default=""),
            "kind": _p("string", "Optional message kind filter.", default=""),
            "mark_read_by": _p("string", "Optional agent name whose read cursor should update.", default=""),
            "limit": _p("integer", "Maximum messages to return (1-500).", minimum=1, maximum=500, default=100),
            "include_archive": _p("boolean", "Include archived history.", default=False),
            "before_seq": _p("integer", "Return messages with seq < before_seq.", minimum=1),
            "search": _p("string", "Case-insensitive substring search.", default=""),
            "full": _p("boolean", "Return full untruncated payloads.", default=False),
        },
        [],
    ),
    "swarm_claim": ("Atomically claim an editing scope on the Swarm Board.", {"scope": _p("string", "File path or scope to claim.", minLength=1), "notes": _p("string", "Optional edit note.", default="")}, ["scope"]),
    "swarm_release": ("Release a claimed editing scope (or all scopes held when omitted).", {"scope": _p("string", "Scope to release; omit to release all.", default="")}, []),
    "swarm_status": ("Inspect Swarm Board roster, head sequence, active claims, and channels.", {}, []),
    "swarm_wait": (
        "Wait over loopback HTTP long-poll for new Swarm Board deliveries or messages after since.",
        {"since": _p("integer", "Sequence to wait after.", minimum=0, default=0), "mentions_only": _p("boolean", "Wake only on @mentions, @all, or subscribed @#channel deliveries.", default=True), "timeout_seconds": _p("number", "Max wait seconds.", minimum=0.05, maximum=600, default=120)},
        [],
    ),
    "swarm_channel": (
        "Manage Swarm Board channels (`list`, `create`, `subscribe`, `unsubscribe`, `archive`).",
        {"action": _p("string", "Channel operation.", enum=["list", "create", "subscribe", "unsubscribe", "archive"], default="list"), "channel": _p("string", "Channel name/slug.", default=""), "topic": _p("string", "Optional topic.", default=""), "members": _p("array", "Optional member list.", items={"type": "string"})},
        [],
    ),
}

_DISPATCH = {
    "swarm_post": lambda p, sid: swarm_post(summary=p.get("summary", ""), details=p.get("details", ""), kind=p.get("kind", "post"), channel=p.get("channel", ""), files=p.get("files"), reply_to=p.get("reply_to"), to=p.get("to"), thread_id=p.get("thread_id"), session_id=sid),
    "swarm_read": lambda p, sid: swarm_read(since=p.get("since", 0), seqs=p.get("seqs"), status=bool(p.get("status", False)), channel=p.get("channel", ""), mention=p.get("mention", ""), sender=p.get("sender", ""), kind=p.get("kind", ""), mark_read_by=p.get("mark_read_by", ""), limit=p.get("limit", 100), include_archive=bool(p.get("include_archive", False)), before_seq=p.get("before_seq"), search=p.get("search", ""), full=bool(p.get("full", False)), session_id=sid),
    "swarm_claim": lambda p, sid: swarm_claim(scope=p.get("scope", ""), notes=p.get("notes", ""), session_id=sid),
    "swarm_release": lambda p, sid: swarm_release(scope=p.get("scope", ""), session_id=sid),
    "swarm_status": lambda p, sid: swarm_status(session_id=sid),
    "swarm_wait": lambda p, sid: swarm_wait(since=p.get("since", 0), mentions_only=bool(p.get("mentions_only", True)), timeout_seconds=p.get("timeout_seconds", 120.0), session_id=sid),
    "swarm_channel": lambda p, sid: swarm_channel(action=p.get("action", "list"), channel=p.get("channel", ""), topic=p.get("topic", ""), members=p.get("members"), session_id=sid),
}


def schema(name: str) -> dict[str, Any]:
    description, properties, required = SPECS[name]
    return {"name": name, "description": description, "parameters": {"type": "object", "properties": properties, "required": required}}


def handler(name: str):
    fn = _DISPATCH.get(name)

    def _handle(args: dict[str, Any] | None = None, session_id: str | None = None) -> str:
        params = dict(args) if isinstance(args, dict) else {}
        try:
            result = fn(params, session_id) if fn is not None else {"ok": False, "error": f"Unknown tool: {name}", "retryable": False}
            return json.dumps(result, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)[:1000], "retryable": False}, ensure_ascii=False)

    return _handle
