"""Persistent multiplexed `hermes-gateway-v1` WebSocket client and session lifecycle controller."""

from __future__ import annotations

import asyncio, base64, hashlib, ipaddress, json, os, re, secrets, ssl, struct, threading, uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import store, win_launcher

GATEWAY_WS_PROTOCOL, GATEWAY_WS_TICKET_PREFIX = "hermes-gateway-v1", "hermes-gateway-ticket."
DEFAULT_RPC_TIMEOUT, MAX_WS_FRAME_BYTES = 30.0, 8 * 1024 * 1024
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_SAFE_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
EventCallback = Callable[[str, str, dict[str, Any], dict[str, Any]], Any]


class GatewayClientError(RuntimeError): pass
class GatewayUnavailableError(GatewayClientError): pass


class GatewayRPCError(GatewayClientError):
    def __init__(self, reason: str, code: int | None = None, data: dict[str, Any] | None = None) -> None:
        super().__init__(reason); self.reason, self.code = str(reason or "request_failed"), code
        self.data = dict(data) if isinstance(data, dict) else {}

    @property
    def unknown_method(self) -> bool: return self.code == -32601 or self.reason == "unknown_method"


def _parse_rpc_error(err: Any) -> GatewayRPCError:
    o = err if isinstance(err, dict) else {}; d = o.get("data") if isinstance(o.get("data"), dict) else {}
    c = o.get("code") if isinstance(o.get("code"), int) and not isinstance(o.get("code"), bool) else None
    return GatewayRPCError(str(o.get("message") or d.get("reason") or "request_failed").strip()[:120] or "request_failed", code=c, data=d)


@dataclass
class GatewaySessionHandle:
    session_id: str
    stored_session_id: str
    subscription_id: str = ""
    execution_generation: int = 0
    revision: int = 0
    authority_epoch: int = 0
    replay_epoch: str = ""
    last_sequence: int = 0
    active_admission_id: str | None = None
    bound_plugin: bool = False


class _StdlibWebSocket:
    """Minimal stdlib RFC 6455 asyncio WebSocket client for loopback `hermes-gateway-v1`."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, subprotocol: str | None) -> None:
        self._reader, self._writer, self.subprotocol, self._send_lock, self.closed = reader, writer, subprotocol, asyncio.Lock(), False

    @classmethod
    async def connect(cls, url: str, *, subprotocols: list[str] | None = None, timeout: float = 10.0) -> "_StdlibWebSocket":
        p = urlsplit(url)
        if p.scheme not in ("ws", "wss") or not p.hostname: raise GatewayClientError(f"Invalid WebSocket URL: {url!r}")
        host, port = p.hostname, p.port or (443 if p.scheme == "wss" else 80)
        path = (p.path or "/") + (f"?{p.query}" if p.query else "")
        r, w = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ssl.create_default_context() if p.scheme == "wss" else None, limit=MAX_WS_FRAME_BYTES), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        hdrs = [f"GET {path} HTTP/1.1", f"Host: {f'[{host}]:{port}' if ':' in host else f'{host}:{port}'}", "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"] + ([f"Sec-WebSocket-Protocol: {', '.join(subprotocols)}"] if subprotocols else [])
        try:
            w.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii")); await asyncio.wait_for(w.drain(), timeout=timeout)
            raw = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=timeout)
        except Exception as exc:
            w.close()
            with suppress(Exception): await w.wait_closed()
            raise GatewayClientError(f"WebSocket handshake failed: {exc}") from exc
        lines = raw.decode("latin-1").split("\r\n")
        rh = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, v in [ln.split(":", 1)]}
        if not lines or " 101 " not in lines[0] or rh.get("sec-websocket-accept") != base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii"):
            w.close()
            with suppress(Exception): await w.wait_closed()
            raise GatewayClientError(f"WebSocket upgrade rejected: {lines[0] if lines else ''}")
        return cls(r, w, rh.get("sec-websocket-protocol"))

    async def _write_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed: raise GatewayClientError("WebSocket closed")
        mask, n, head = secrets.token_bytes(4), len(payload), bytearray([0x80 | (opcode & 0x0F)])
        if n < 126: head.append(0x80 | n)
        elif n < 65536: head.append(0x80 | 126); head.extend(struct.pack("!H", n))
        else: head.append(0x80 | 127); head.extend(struct.pack("!Q", n))
        head.extend(mask)
        async with self._send_lock:
            self._writer.write(bytes(head) + bytes(b ^ mask[i & 3] for i, b in enumerate(payload))); await self._writer.drain()

    async def send_text(self, text: str) -> None: await self._write_frame(0x1, text.encode("utf-8"))

    async def recv_text(self) -> str:
        frags: list[bytes] = []
        while True:
            hdr = await self._reader.readexactly(2)
            fin, op, masked, ln = bool(hdr[0] & 0x80), hdr[0] & 0x0F, bool(hdr[1] & 0x80), hdr[1] & 0x7F
            if ln == 126: ln = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif ln == 127: ln = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            if ln > MAX_WS_FRAME_BYTES: raise GatewayClientError("Gateway frame exceeds max size")
            mk = await self._reader.readexactly(4) if masked else b""
            pl = await self._reader.readexactly(ln) if ln else b""
            if masked: pl = bytes(b ^ mk[i & 3] for i, b in enumerate(pl))
            if op == 0x8:
                self.closed = True
                with suppress(Exception): await self._write_frame(0x8, b"")
                raise EOFError("WebSocket closed by peer")
            if op == 0x9:
                with suppress(Exception): await self._write_frame(0xA, pl)
                continue
            if op in (0x0, 0x1, 0x2):
                frags.append(pl)
                if fin: return b"".join(frags).decode("utf-8", errors="replace")

    async def close(self) -> None:
        if self.closed: return
        self.closed = True
        with suppress(Exception): await self._write_frame(0x8, b"")
        with suppress(Exception): self._writer.close(); await asyncio.wait_for(self._writer.wait_closed(), timeout=1.5)


def _validate_loopback_ws_url(url: str) -> str:
    p = urlsplit(str(url or "").strip())
    if p.scheme not in ("ws", "wss") or not p.hostname: raise GatewayUnavailableError(f"Invalid gateway WS URL: {url!r}")
    h = p.hostname.strip().lower()
    if h != "localhost":
        try:
            if not ipaddress.ip_address(h).is_loopback: raise ValueError("non-loopback")
        except ValueError as exc: raise GatewayUnavailableError(f"Refusing non-loopback gateway WS host: {h!r}") from exc
    return url.strip()


async def bootstrap_gateway_attach(*, hermes_home: Path | None = None, hermes_exe: Path | None = None, profile: str = "default", start: bool = True, timeout: float = 15.0) -> tuple[str, list[str] | None]:
    if ex := (os.environ.get("HERMES_TUI_GATEWAY_URL") or "").strip(): return _validate_loopback_ws_url(ex), None
    if (os.environ.get("HERMES_SWARM_GATEWAY_DISABLE") or "").strip() == "1": raise GatewayUnavailableError("Gateway disabled")
    args = (["-p", profile] if profile and profile != "default" else []) + ["gateway", "attach", "--json", "--timeout", str(max(2, int(timeout)))] + (["--start"] if start else [])
    cmd = win_launcher.build_hermes_worker_argv(args, hermes_home=hermes_home or store.default_hermes_home(), hermes_exe=hermes_exe or store.default_hermes_exe())
    env = win_launcher.build_worker_subprocess_env(extra={"HERMES_HOME": str(hermes_home)} if hermes_home else None)
    proc = None
    try:
        proc = await win_launcher.spawn_hermes_subprocess(cmd, env=env, hidden=True, new_process_group=True)
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout + 3.0)
    except Exception as exc:
        if proc is not None and proc.returncode is None: await win_launcher.kill_process_tree(proc, timeout=2.0)
        raise GatewayUnavailableError(f"hermes gateway attach failed: {exc}") from exc
    raw = out_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not raw: raise GatewayUnavailableError(f"gateway attach exited {proc.returncode}: {err_b.decode('utf-8', errors='replace').strip()[:200] or raw[:200]}")
    try: data = json.loads(next((ln for ln in reversed(raw.splitlines()) if ln.strip().startswith("{")), raw))
    except ValueError as exc: raise GatewayUnavailableError(f"Invalid gateway attach JSON: {raw[:200]}") from exc
    ws_url = str(data.get("url") or "").strip()
    if not ws_url: raise GatewayUnavailableError(f"Gateway attach returned no WS URL: {data.get('message') or data.get('state')}")
    protos = data.get("protocols") if isinstance(data.get("protocols"), list) else ([GATEWAY_WS_PROTOCOL, f"{GATEWAY_WS_TICKET_PREFIX}{data['ticket']}"] if data.get("ticket") else None)
    return _validate_loopback_ws_url(ws_url), protos


class GatewayClient:
    """Single multiplexed persistent JSON-RPC client for `hermes-gateway-v1`."""

    def __init__(self, ws: _StdlibWebSocket, *, ws_url: str = "") -> None:
        self._ws, self.ws_url, self._seq, self.closed = ws, ws_url, 0, False
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._sessions: dict[str, GatewaySessionHandle] = {}
        self._listeners: dict[str, list[EventCallback]] = {}
        self.capabilities: set[str] = set()

    @classmethod
    async def connect(cls, ws_url: str, *, protocols: list[str] | None = None, timeout: float = 10.0) -> "GatewayClient":
        ws = await _StdlibWebSocket.connect(ws_url, subprotocols=protocols, timeout=timeout)
        if protocols and ws.subprotocol and ws.subprotocol != GATEWAY_WS_PROTOCOL:
            await ws.close(); raise GatewayClientError(f"Gateway protocol mismatch: {ws.subprotocol!r}")
        c = cls(ws, ws_url=ws_url); c._reader_task = asyncio.create_task(c._reader_loop()); return c

    @property
    def is_open(self) -> bool: return (not self.closed) and (not self._ws.closed) and (self._reader_task is None or not self._reader_task.done())
    def get_handle(self, session_id: str) -> GatewaySessionHandle | None: return self._sessions.get(session_id)
    def register_listener(self, session_id: str, cb: EventCallback) -> None: self._listeners.setdefault(session_id, []).append(cb)

    def unregister_listener(self, session_id: str, cb: EventCallback) -> None:
        if lst := self._listeners.get(session_id):
            self._listeners[session_id] = [f for f in lst if f is not cb]
            if not self._listeners[session_id]: self._listeners.pop(session_id, None)

    async def _reader_loop(self) -> None:
        try:
            while True:
                try: frame = json.loads(await self._ws.recv_text())
                except ValueError: continue
                if not isinstance(frame, dict): continue
                fid = frame.get("id")
                if fid is not None and fid in self._pending:
                    if (fut := self._pending.get(fid)) is not None and not fut.done():
                        if "error" in frame: fut.set_exception(_parse_rpc_error(frame["error"]))
                        else: fut.set_result(frame["result"] if isinstance(frame.get("result"), dict) else {"value": frame.get("result")})
                    continue
                if "method" in frame: await self._dispatch_notification(frame)
        except (EOFError, OSError, GatewayClientError, asyncio.CancelledError): pass
        finally:
            self.closed = True; err = GatewayClientError("Gateway WebSocket disconnected")
            for fut in list(self._pending.values()):
                if not fut.done(): fut.set_exception(err)
            for sid, cbs in list(self._listeners.items()):
                for cb in list(cbs):
                    with suppress(Exception):
                        r = cb(sid, "gateway.disconnected", {"error": str(err)}, {})
                        if asyncio.iscoroutine(r): await r

    async def _dispatch_notification(self, frame: dict[str, Any]) -> None:
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        ev_type = str(params.get("type") or frame.get("method") or "")
        pl = params.get("payload") if isinstance(params.get("payload"), dict) else params
        sid = str(params.get("session_id") or pl.get("session_id") or "")
        if sid and (h := self._sessions.get(sid)):
            if isinstance(params.get("seq"), int) and params["seq"] > h.last_sequence: h.last_sequence = params["seq"]
            if isinstance(params.get("execution_generation"), int): h.execution_generation = params["execution_generation"]
            if isinstance(params.get("authority_epoch"), int): h.authority_epoch = params["authority_epoch"]
            if ev_type == "message.complete": h.active_admission_id = None
        for cb in (*(self._listeners.get(sid) or () if sid else ()), *(self._listeners.get("*") or ())):
            with suppress(Exception):
                r = cb(sid, ev_type, pl, params)
                if asyncio.iscoroutine(r): await r

    async def rpc(self, method: str, *, timeout: float = DEFAULT_RPC_TIMEOUT, **params: Any) -> dict[str, Any]:
        if not self.is_open: raise GatewayClientError("Gateway WebSocket is not open")
        self._seq += 1; rid = self._seq
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._ws.send_text(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": {k: v for k, v in params.items() if v is not None}}))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(rid, None)
            if fut.done() and not fut.cancelled(): fut.exception()

    async def describe(self) -> dict[str, Any]:
        res = await self.rpc("runtime.describe", timeout=10.0)
        if isinstance(res.get("capabilities"), list): self.capabilities = {str(c) for c in res["capabilities"]}
        return res

    def _update_handle(self, snap: dict[str, Any]) -> GatewaySessionHandle:
        sid, stored = str(snap.get("session_id") or snap.get("stored_session_id") or ""), str(snap.get("stored_session_id") or snap.get("session_id") or "")
        h = self._sessions.get(sid) or GatewaySessionHandle(session_id=sid, stored_session_id=stored)
        h.stored_session_id = stored or h.stored_session_id
        if snap.get("subscription_id"): h.subscription_id = str(snap["subscription_id"])
        for a in ("execution_generation", "revision", "authority_epoch", "last_sequence"):
            if isinstance(snap.get(a), int): setattr(h, a, snap[a])
        if snap.get("replay_epoch"): h.replay_epoch = str(snap["replay_epoch"])
        self._sessions[sid] = h
        if stored and stored != sid: self._sessions[stored] = h
        return h

    async def create_session(self, *, request_id: str | None = None, source: str = "cli", safe_mode: bool = False, ignore_user_config: bool = False, cwd: str | None = None, model: str | None = None, provider: str | None = None, base_url: str | None = None, reasoning: str | None = None, toolsets: list[str] | None = None, skills: list[str] | None = None, max_turns: int | None = None, run_budget: float | None = None, yolo: bool = True, client_env: dict[str, str] | None = None) -> tuple[GatewaySessionHandle, dict[str, Any]]:
        snap = await self.rpc("session.create", request_id=request_id or uuid.uuid4().hex, source=source, safe_mode=bool(safe_mode), ignore_user_config=bool(ignore_user_config), yolo=bool(yolo), cwd_explicit=bool(cwd), client={"name": "hermes-swarm", "version": "2.0"}, cwd=cwd, model=model, provider=provider, base_url=base_url, reasoning=reasoning, toolsets=toolsets, skills=skills, max_turns=max_turns, run_budget=run_budget, client_env=client_env)
        return self._update_handle(snap), snap

    async def resume_session(self, session_id: str, *, omit_messages: bool = True) -> tuple[GatewaySessionHandle, dict[str, Any]]:
        snap = await self.rpc("session.resume", session_id=session_id, omit_messages=omit_messages)
        h = self._update_handle(snap)
        for adm in snap.get("pending") or []:
            if isinstance(adm, dict) and adm.get("status") == "unknown" and adm.get("admission_id"):
                await self.resolve_unknown_prompt(h.session_id, str(adm["admission_id"]), int(adm.get("execution_generation") or h.execution_generation))
        return h, snap

    async def resolve_unknown_prompt(self, session_id: str, admission_id: str, execution_generation: int) -> dict[str, Any]:
        return await self.rpc("prompt.resolve_unknown", session_id=session_id, admission_id=admission_id, execution_generation=int(execution_generation))

    async def bind_session(self, session_id: str, *, swarm_id: str, agent: str, role: str, http_url: str, cap_token: str, conversation_id: str | None = None, task_id: str | None = None) -> dict[str, Any]:
        res = await self.rpc("plugin.antigravity-hermes-bridge.bind_session", session_id=session_id, swarm_id=swarm_id, agent=agent, role=role, http_url=http_url, cap_token=cap_token, conversation_id=conversation_id, task_id=task_id)
        if session_id in self._sessions: self._sessions[session_id].bound_plugin = True
        return res

    async def unbind_session(self, session_id: str, *, reason: str = "worker_killed") -> dict[str, Any]:
        res = await self.rpc("plugin.antigravity-hermes-bridge.unbind_session", session_id=session_id, reason=reason)
        if session_id in self._sessions: self._sessions[session_id].bound_plugin = False
        return res

    async def submit_prompt(self, session_id: str, text: str, *, submission_id: str | None = None, model_override: dict[str, Any] | None = None) -> dict[str, Any]:
        rec = await self.rpc("prompt.submit", session_id=session_id, submission_id=submission_id or uuid.uuid4().hex, text=text, model_override=model_override)
        if (h := self._sessions.get(session_id)) and isinstance(rec, dict):
            if rec.get("admission_id"): h.active_admission_id = str(rec["admission_id"])
            if isinstance(rec.get("execution_generation"), int): h.execution_generation = rec["execution_generation"]
        return rec

    async def _refresh_gen_rev(self, session_id: str) -> tuple[int, int]:
        info, h = await self.rpc("session.info", session_id=session_id, timeout=10.0), self._sessions.get(session_id)
        gen, rev = int(info.get("execution_generation") or (h.execution_generation if h else 0)), int(info.get("revision") or (h.revision if h else 0))
        if h is not None: h.execution_generation, h.revision = gen, rev
        return gen, rev

    async def steer_or_redirect(self, session_id: str, text: str, *, urgent: bool = False, execution_generation: int | None = None) -> dict[str, Any]:
        method, h = ("session.redirect" if urgent else "session.steer"), self._sessions.get(session_id)
        gen = int(execution_generation if execution_generation is not None else (h.execution_generation if h else 0))
        try: ack = await self.rpc(method, session_id=session_id, text=text, execution_generation=gen)
        except GatewayRPCError as exc:
            if exc.reason != "stale_generation": raise
            fg = exc.data.get("execution_generation")
            fg = fg if isinstance(fg, int) else (await self._refresh_gen_rev(session_id))[0]
            if h is not None: h.execution_generation = fg
            ack = await self.rpc(method, session_id=session_id, text=text, execution_generation=int(fg))
        status = str(ack.get("status") or "")
        if status == "rejected" and ack.get("delivered") is False:
            rec = await self.submit_prompt(session_id, text)
            return {"delivered": True, "mode": "submit", "status": str(rec.get("status") or "queued"), "result": rec}
        return {"delivered": status in ("queued", "redirected"), "mode": "redirect" if urgent else "steer", "status": status, "result": ack}

    async def mutate_session(self, session_id: str, *, operation: str, payload: dict[str, Any], request_id: str | None = None, expected_revision: int | None = None, expected_generation: int | None = None) -> dict[str, Any]:
        h = self._sessions.get(session_id)
        rev = int(expected_revision if expected_revision is not None else (h.revision if h else 0))
        gen = int(expected_generation if expected_generation is not None else (h.execution_generation if h else 0))
        rid = request_id or uuid.uuid4().hex
        for attempt in range(2):
            try:
                res = await self.rpc("session.mutate", session_id=session_id, request_id=rid, expected_revision=rev, expected_generation=gen, operation=operation, payload=payload)
                if h is not None and isinstance(res.get("revision"), int): h.revision = res["revision"]
                return res
            except GatewayRPCError as exc:
                if attempt == 0 and exc.reason in ("stale_revision", "stale_generation", "conflict"):
                    fr, fg = exc.data.get("revision"), exc.data.get("execution_generation")
                    if not isinstance(fr, int) or not isinstance(fg, int): fg, fr = await self._refresh_gen_rev(session_id)
                    rev, gen = int(fr), int(fg)
                    if h is not None: h.revision, h.execution_generation = rev, gen
                    continue
                raise
        raise GatewayClientError("session.mutate retry exhausted")

    async def abort_and_kill_session(self, session_id: str, *, reason: str = "worker_killed", detach: bool = True, remote_ssh: dict[str, Any] | None = None) -> dict[str, Any]:
        h, errors, verified = self._sessions.get(session_id), [], True
        try: await self.unbind_session(session_id, reason=reason)
        except GatewayRPCError as e:
            if not e.unknown_method and e.reason not in ("not_found", "session_not_found"): errors.append(f"unbind_session:{e.reason}")
        except Exception as e: errors.append(f"unbind_session:{e}")
        if h is not None and h.active_admission_id:
            try: await self.rpc("prompt.cancel", session_id=session_id, admission_id=h.active_admission_id, timeout=10.0); h.active_admission_id = None
            except GatewayRPCError as e:
                if e.reason not in ("not_found", "already_terminal", "session_idle"): errors.append(f"prompt.cancel:{e.reason}"); verified = False
            except Exception as e: errors.append(f"prompt.cancel:{e}"); verified = False
        gen = h.execution_generation if h is not None else 0
        for attempt in range(2):
            try:
                res = await self.rpc("session.interrupt", session_id=session_id, execution_generation=gen, timeout=10.0)
                if h is not None and isinstance(res.get("execution_generation"), int): h.execution_generation = res["execution_generation"]
                break
            except GatewayRPCError as e:
                if attempt == 0 and e.reason == "stale_generation":
                    try: gen = int(e.data["execution_generation"]) if isinstance(e.data.get("execution_generation"), int) else (await self._refresh_gen_rev(session_id))[0]; continue
                    except Exception as e2: errors.append(f"session.interrupt:{e2}"); verified = False; break
                if e.reason not in ("not_found", "session_idle", "session_not_found"): errors.append(f"session.interrupt:{e.reason}"); verified = False
                break
            except Exception as e: errors.append(f"session.interrupt:{e}"); verified = False; break
        if detach and h is not None and h.subscription_id:
            try: await self.rpc("session.detach", session_id=session_id, subscription_id=h.subscription_id, end_reason=reason, timeout=10.0)
            except GatewayRPCError as e:
                if e.reason not in ("not_found", "session_not_found"): errors.append(f"session.detach:{e.reason}"); verified = False
            except Exception as e: errors.append(f"session.detach:{e}"); verified = False
            finally: self._sessions.pop(session_id, None)
        rem_ok = False
        if isinstance(remote_ssh, dict):
            rem_ok, rem_err = await cancel_remote_ssh_pgid(remote_ssh)
            if rem_err: errors.append(rem_err); verified = False
        return {"killed": verified and not errors, "verified": verified, "errors": errors, "remoteKilled": rem_ok}

    async def get_session_stats(self, session_id: str) -> dict[str, Any]:
        return await self.rpc("session.stats", session_id=session_id, timeout=10.0)

    async def close(self) -> None:
        self.closed = True
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            with suppress(asyncio.CancelledError, Exception): await self._reader_task
        await self._ws.close(); self._sessions.clear(); self._listeners.clear()


async def cancel_remote_ssh_pgid(remote_ssh: dict[str, Any], *, timeout: float = 5.0) -> tuple[bool, str | None]:
    host, raw_pgid = str(remote_ssh.get("host") or "").strip(), remote_ssh.get("pgid") or remote_ssh.get("pid")
    if not host or raw_pgid is None: return False, None
    if not _SAFE_SSH_HOST_RE.match(host) or host.startswith("-"): return False, f"remote_ssh:invalid_host:{host!r}"
    try: pgid = int(raw_pgid)
    except (TypeError, ValueError): return False, f"remote_ssh:invalid_pgid:{raw_pgid!r}"
    if pgid <= 1: return False, f"remote_ssh:unsafe_pgid:{pgid}"
    tgt = f"-{pgid}" if remote_ssh.get("pgid") else str(pgid)
    proc = None
    try:
        proc = await win_launcher.spawn_hermes_subprocess(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "--", host, f"kill -TERM {tgt} 2>/dev/null || true; sleep 1; kill -KILL {tgt} 2>/dev/null || true"], hidden=True, new_process_group=True)
        await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (proc.returncode == 0), (None if proc.returncode == 0 else f"remote_ssh:exit_{proc.returncode}")
    except Exception as exc:
        if proc is not None and proc.returncode is None: await win_launcher.kill_process_tree(proc, timeout=1.5)
        return False, f"remote_ssh:{exc}"


class GatewayClientManager:
    """Shares one persistent multiplexed `GatewayClient` per `(hermes_home, profile)` across swarms."""

    def __init__(self) -> None:
        self._clients: dict[tuple[str, str], GatewayClient] = {}
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self._tlock = threading.Lock()

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop: self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    def get_connected(self, *, hermes_home: Path | None = None, profile: str = "default") -> GatewayClient | None:
        with self._tlock:
            c = self._clients.get((str(hermes_home or store.default_hermes_home()), str(profile or "default")))
            return c if (c is not None and c.is_open) else None

    async def get_client(self, *, hermes_home: Path | None = None, profile: str = "default", start: bool = True, timeout: float = 15.0) -> GatewayClient:
        home = hermes_home or store.default_hermes_home(); key = (str(home), str(profile or "default"))
        if c := self.get_connected(hermes_home=home, profile=profile): return c
        async with self._get_lock():
            if c := self.get_connected(hermes_home=home, profile=profile): return c
            ws_url, protos = await bootstrap_gateway_attach(hermes_home=home, profile=profile, start=start, timeout=timeout)
            c = await GatewayClient.connect(ws_url, protocols=protos, timeout=min(timeout, 10.0))
            with suppress(Exception): await c.describe()
            with self._tlock: self._clients[key] = c
            return c

    async def close_all(self) -> None:
        with self._tlock: cs = list(self._clients.values()); self._clients.clear()
        for c in cs:
            with suppress(Exception): await c.close()
