"""Shared fixtures and loopback servers for the modular Hermes Swarm test pyramid."""

from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from typing import Any, Callable, Iterator

TESTS_DIR = Path(__file__).resolve().parent
MCP_SERVER_DIR = TESTS_DIR.parent
REPO_ROOT = MCP_SERVER_DIR.parent.parent

for _p in (str(MCP_SERVER_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

ISOLATED_ENV_KEYS = (
    "HERMES_A2A_STATE_DIR",
    "HERMES_A2A_SWARM_ID",
    "HERMES_A2A_HTTP_TOKEN",
    "HERMES_A2A_HTTP_URL",
    "HERMES_A2A_DEFAULT_WORKDIR",
    "HERMES_A2A_SKIP_BRAIN_CHECK",
    "HERMES_SWARM_ROLE_POLICY",
    "HERMES_TUI_GATEWAY_URL",
    "HERMES_SWARM_GATEWAY_DISABLE",
    "ANTIGRAVITY_APP_DATA_DIR",
    "ANTIGRAVITY_EXECUTABLE_DATA_DIR",
    "HERMES_HOME",
)


def init_temp_git_repo(repo_dir: Path) -> Path:
    """Create a real isolated git repository with an initial commit."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=str(repo_dir),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Swarm CI"], cwd=str(repo_dir), check=True)
    (repo_dir / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=str(repo_dir),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return repo_dir


@contextmanager
def isolated_env(updates: dict[str, str | None] | None = None) -> Iterator[None]:
    """Snapshot and restore swarm-related environment variables cleanly."""
    keys = set(ISOLATED_ENV_KEYS)
    if updates:
        keys.update(updates.keys())
    backup = {k: os.environ.get(k) for k in keys}
    try:
        for k, v in (updates or {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def isolated_mcp_context(state_dir: Path) -> Iterator[tuple[Any, Any]]:
    """Bind `server._swarm_mgr` and `_http_ctrl` to an isolated `SwarmManager` and restore on exit."""
    import http_server
    import runtime as runtime_mod
    import server as mcp_srv

    orig_mgr = mcp_srv._swarm_mgr
    orig_http = mcp_srv._http_ctrl
    orig_wd = mcp_srv._session_workdir
    orig_conv = mcp_srv._session_conversation_id
    orig_sid = mcp_srv._session_swarm_id

    mgr = runtime_mod.SwarmManager(state_dir=state_dir)
    ctrl = http_server.EmbeddedA2AHttpController(mgr)
    mcp_srv._swarm_mgr = mgr
    mcp_srv._http_ctrl = ctrl
    mcp_srv._session_workdir = None
    mcp_srv._session_conversation_id = None
    mcp_srv._session_swarm_id = None
    try:
        yield mgr, ctrl
    finally:
        ctrl.stop()
        try:
            asyncio.run(mgr.shutdown())
        except RuntimeError:
            pass
        mcp_srv._swarm_mgr = orig_mgr
        mcp_srv._http_ctrl = orig_http
        mcp_srv._session_workdir = orig_wd
        mcp_srv._session_conversation_id = orig_conv
        mcp_srv._session_swarm_id = orig_sid


async def start_loopback_gateway_ws(handler: Callable[[dict[str, Any], Callable[[dict[str, Any]], Any]], Any]):
    """Start a real loopback RFC 6455 WebSocket server speaking `hermes-gateway-v1`."""

    async def _ws_read_text(reader: asyncio.StreamReader) -> str | None:
        try:
            hdr = await reader.readexactly(2)
        except asyncio.IncompleteReadError:
            return None
        op, masked, ln = hdr[0] & 0x0F, bool(hdr[1] & 0x80), hdr[1] & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", await reader.readexactly(2))[0]
        elif ln == 127:
            ln = struct.unpack("!Q", await reader.readexactly(8))[0]
        mk = await reader.readexactly(4) if masked else b""
        pl = await reader.readexactly(ln) if ln else b""
        if masked:
            pl = bytes(b ^ mk[i & 3] for i, b in enumerate(pl))
        if op == 0x8:
            return None
        return pl.decode("utf-8", errors="replace")

    async def _ws_send_text(writer: asyncio.StreamWriter, text: str) -> None:
        pl = text.encode("utf-8")
        head = bytearray([0x81])
        n = len(pl)
        if n < 126:
            head.append(n)
        elif n < 65536:
            head.append(126)
            head.extend(struct.pack("!H", n))
        else:
            head.append(127)
            head.extend(struct.pack("!Q", n))
        writer.write(bytes(head) + pl)
        await writer.drain()

    async def _client_cb(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await reader.readuntil(b"\r\n\r\n")
            hdrs = {
                k.strip().lower(): v.strip()
                for ln in req.decode("latin-1").split("\r\n")[1:]
                if ":" in ln
                for k, v in [ln.split(":", 1)]
            }
            acc = base64.b64encode(
                hashlib.sha1((hdrs["sec-websocket-key"] + _WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            resp = [
                "HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Accept: {acc}",
                "Sec-WebSocket-Protocol: hermes-gateway-v1",
                "",
                "",
            ]
            writer.write("\r\n".join(resp).encode("ascii"))
            await writer.drain()
            while True:
                raw = await _ws_read_text(reader)
                if raw is None:
                    break
                msg = json.loads(raw)
                await handler(msg, lambda obj: _ws_send_text(writer, json.dumps(obj)))
        except Exception:
            pass
        finally:
            writer.close()

    srv = await asyncio.start_server(_client_cb, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    return srv, f"ws://127.0.0.1:{port}/gateway"
