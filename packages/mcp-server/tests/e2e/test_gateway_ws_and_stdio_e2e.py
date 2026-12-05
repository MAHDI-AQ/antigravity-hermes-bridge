"""Real-stack E2E tests: loopback RFC 6455 gateway WS runtime, silent auto-bridge, and live MCP stdio + HTTP + SSE."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import MCP_SERVER_DIR, init_temp_git_repo, isolated_env, start_loopback_gateway_ws

import gateway_client as gw_mod
import models
import runtime as runtime_mod


class GatewayWsAndStdioE2eTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-e2e-")
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = init_temp_git_repo(self.tmp_root / "repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gateway_ws_client_spawn_steer_redirect_mutate_resume_and_fail_closed_kill(self) -> None:
        # Non-loopback gateway WS URLs are rejected before connecting
        with self.assertRaises(gw_mod.GatewayUnavailableError):
            gw_mod._validate_loopback_ws_url("ws://10.0.0.5:8080/gateway")

        async def _run() -> None:
            rpc_log: list[tuple[str, dict]] = []
            st = {
                "gen": 1,
                "rev": 1,
                "stale_redir": True,
                "stale_mut": True,
                "stale_int": True,
                "fail_int": False,
            }

            async def _handler(msg: dict, send) -> None:
                m, rid, params = msg["method"], msg["id"], msg.get("params") or {}
                rpc_log.append((m, params))
                if m == "runtime.describe":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"capabilities": ["session.steer", "session.mutate"]}})
                elif m == "session.create":
                    await send({
                        "jsonrpc": "2.0", "id": rid,
                        "result": {
                            "session_id": "gw-sess-1", "stored_session_id": "gw-sess-1", "subscription_id": "sub-1",
                            "execution_generation": st["gen"], "revision": st["rev"],
                            "info": {"model": params.get("model") or "m1", "context_length": 200_000},
                        },
                    })
                elif m == "plugin.antigravity-hermes-bridge.bind_session":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True, "bound": True}})
                elif m == "plugin.antigravity-hermes-bridge.unbind_session":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True, "unbound": True}})
                elif m == "prompt.submit":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"admission_id": "adm-1", "status": "running", "execution_generation": st["gen"]}})
                    events = [
                        ("reasoning.delta", {"text": "plan "}),
                        ("message.delta", {"text": "ok "}),
                        ("tool.start", {"tool_id": "tc-1", "name": "bash", "args": {"cmd": "echo 1", "api_key": "secret"}}),
                        ("tool.complete", {"tool_id": "tc-1", "name": "bash", "result_text": "1", "duration_s": 0.05}),
                        ("session.usage", {"input_tokens": 1200, "cache_read_tokens": 4800, "cache_write_tokens": 200, "output_tokens": 150, "context_tokens": 6200}),
                        ("subagent.start", {"subagent_id": "sub-1", "goal": "check", "model": "leaf-m"}),
                        ("subagent.complete", {"subagent_id": "sub-1", "status": "completed", "input_tokens": 50, "output_tokens": 25, "cache_read_tokens": 100, "duration_seconds": 0.2, "summary": "done"}),
                        ("message.complete", {"status": "complete", "text": "ok done"}),
                    ]
                    for seq, (et, pl) in enumerate(events, 1):
                        await send({
                            "jsonrpc": "2.0", "method": "session.event",
                            "params": {"session_id": params["session_id"], "seq": seq, "type": et, "execution_generation": st["gen"], "payload": pl},
                        })
                elif m == "session.resume":
                    await send({
                        "jsonrpc": "2.0", "id": rid,
                        "result": {
                            "session_id": params["session_id"], "stored_session_id": params["session_id"], "subscription_id": "sub-2",
                            "execution_generation": 2, "revision": 3,
                            "pending": [{"admission_id": "adm-unk", "status": "unknown", "execution_generation": 2}],
                        },
                    })
                elif m == "prompt.resolve_unknown":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"resolved": True}})
                elif m == "session.redirect":
                    if st["stale_redir"]:
                        st["stale_redir"] = False
                        st["gen"] = 4
                        await send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32001, "message": "stale_generation", "data": {"execution_generation": 4}}})
                    else:
                        await send({"jsonrpc": "2.0", "id": rid, "result": {"status": "redirected", "delivered": True}})
                elif m == "session.steer":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"status": "rejected", "delivered": False}})
                elif m == "session.mutate":
                    if st["stale_mut"]:
                        st["stale_mut"] = False
                        st["rev"] = 7
                        await send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32002, "message": "stale_revision", "data": {"revision": 7, "execution_generation": st["gen"]}}})
                    else:
                        st["rev"] += 1
                        await send({"jsonrpc": "2.0", "id": rid, "result": {"revision": st["rev"]}})
                elif m == "prompt.cancel":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"canceled": True}})
                elif m == "session.interrupt":
                    if st["fail_int"]:
                        await send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32009, "message": "interrupt_failed"}})
                    elif st["stale_int"]:
                        st["stale_int"] = False
                        st["gen"] = 9
                        await send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32001, "message": "stale_generation", "data": {"execution_generation": 9}}})
                    else:
                        await send({"jsonrpc": "2.0", "id": rid, "result": {"interrupted": True, "execution_generation": st["gen"]}})
                elif m == "session.detach":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"detached": True}})
                elif m == "session.info":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"execution_generation": st["gen"], "revision": st["rev"]}})

            srv, ws_url = await start_loopback_gateway_ws(_handler)
            try:
                client = await gw_mod.GatewayClient.connect(ws_url, protocols=[gw_mod.GATEWAY_WS_PROTOCOL])
                try:
                    await client.describe()
                    self.assertIn("session.steer", client.capabilities)
                    handle, _ = await client.create_session(cwd=str(self.repo_dir), model="m1", yolo=True)
                    await client.bind_session(
                        handle.session_id, swarm_id="sw-e2e", agent="w1", role="worker",
                        http_url="http://127.0.0.1:9999", cap_token="cap_v1.tok", task_id="t-1",
                    )
                    self.assertTrue(handle.bound_plugin)

                    seen: list[str] = []
                    done_ev = asyncio.Event()
                    client.register_listener(handle.session_id, lambda _s, et, _p, _e: (seen.append(et), done_ev.set() if et == "message.complete" else None))
                    await client.submit_prompt(handle.session_id, "Run check")
                    await asyncio.wait_for(done_ev.wait(), timeout=5.0)
                    self.assertIn("session.usage", seen)
                    self.assertIn("subagent.complete", seen)

                    await client.resume_session("gw-sess-1")
                    self.assertTrue(any(m == "prompt.resolve_unknown" and p["admission_id"] == "adm-unk" for m, p in rpc_log))

                    redir = await client.steer_or_redirect("gw-sess-1", "pivot", urgent=True)
                    self.assertEqual((redir["delivered"], redir["mode"]), (True, "redirect"))
                    settled = await client.steer_or_redirect("gw-sess-1", "follow-up", urgent=False)
                    self.assertEqual((settled["delivered"], settled["mode"]), (True, "submit"))

                    mres = await client.mutate_session("gw-sess-1", operation="model", payload={"model": "m2"})
                    self.assertEqual(mres["revision"], 8)

                    with patch.object(gw_mod, "cancel_remote_ssh_pgid", return_value=(True, None)):
                        ares = await client.abort_and_kill_session("gw-sess-1", remote_ssh={"host": "box", "pgid": 4242})
                    self.assertTrue(ares["killed"])
                    self.assertTrue(ares["remoteKilled"])
                    self.assertTrue(any(m == "session.detach" and p["end_reason"] == "worker_killed" for m, p in rpc_log))

                    # Fail-closed kill: RPC failure MUST surface killed=False and errors
                    st["fail_int"] = True
                    h2, _ = await client.create_session(model="m1")
                    afail = await client.abort_and_kill_session(h2.session_id)
                    self.assertFalse(afail["killed"])
                    self.assertTrue(any("session.interrupt:interrupt_failed" in e for e in afail["errors"]))
                finally:
                    await client.close()
            finally:
                srv.close()
                await srv.wait_closed()

        asyncio.run(_run())

    def test_runtime_gateway_worker_lossless_switch_midturn_steer_and_silent_bridge(self) -> None:
        async def _run() -> None:
            bound_payloads: list[dict] = []
            mutated_ops: list[dict] = []
            steered_texts: list[str] = []
            w2_started = asyncio.Event()
            w2_release = asyncio.Event()
            sess_counter = {"n": 0}

            async def _handler(msg: dict, send) -> None:
                m, rid, params = msg["method"], msg["id"], msg.get("params") or {}
                if m == "runtime.describe":
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"capabilities": ["session.steer", "session.mutate"]}})
                elif m == "session.create":
                    sess_counter["n"] += 1
                    sid_gw = f"gw-live-{sess_counter['n']}"
                    await send({
                        "jsonrpc": "2.0", "id": rid,
                        "result": {
                            "session_id": sid_gw, "stored_session_id": sid_gw, "subscription_id": f"sub-{sess_counter['n']}",
                            "execution_generation": 1, "revision": 1, "info": {"model": params.get("model") or "m1", "context_length": 262_144},
                        },
                    })
                elif m == "session.resume":
                    await send({
                        "jsonrpc": "2.0", "id": rid,
                        "result": {
                            "session_id": params["session_id"], "stored_session_id": params["session_id"], "subscription_id": "sub-1",
                            "execution_generation": 2, "revision": 2, "info": {"model": "m2", "context_length": 262_144},
                        },
                    })
                elif m == "plugin.antigravity-hermes-bridge.bind_session":
                    bound_payloads.append(params)
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
                elif m == "session.mutate":
                    mutated_ops.append(params)
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"revision": 2}})
                elif m in ("session.steer", "session.redirect"):
                    steered_texts.append(str(params.get("text") or ""))
                    w2_release.set()
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"status": "redirected", "delivered": True}})
                elif m == "prompt.submit":
                    sid_gw = params["session_id"]
                    await send({"jsonrpc": "2.0", "id": rid, "result": {"admission_id": f"adm-{sid_gw}", "status": "running", "execution_generation": 1}})

                    async def _emit_turn() -> None:
                        if sid_gw == "gw-live-2":
                            w2_started.set()
                            await asyncio.wait_for(w2_release.wait(), timeout=5.0)
                        await send({"jsonrpc": "2.0", "method": "session.event", "params": {"session_id": sid_gw, "seq": 1, "type": "message.delta", "payload": {"text": "All gateway checks passed."}}})
                        await send({"jsonrpc": "2.0", "method": "session.event", "params": {"session_id": sid_gw, "seq": 2, "type": "session.usage", "payload": {"input_tokens": 500, "cache_read_tokens": 1500, "cache_write_tokens": 100, "output_tokens": 40, "context_tokens": 2100}}})
                        await send({"jsonrpc": "2.0", "method": "session.event", "params": {"session_id": sid_gw, "seq": 3, "type": "message.complete", "payload": {"status": "complete", "text": "All gateway checks passed."}}})

                    asyncio.create_task(_emit_turn())

            srv, ws_url = await start_loopback_gateway_ws(_handler)
            with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_TUI_GATEWAY_URL": ws_url}):
                mgr = runtime_mod.SwarmManager(state_dir=self.state_dir, http_url="http://127.0.0.1:19999")
                mgr.set_host_loop(asyncio.get_running_loop())
                sid = "sw-e2e-gw"
                mgr.store.upsert_meta(sid, title="GW Worker E2E", workspace=str(self.repo_dir), primary_conversation_id=sid)
                try:
                    rt = mgr.get_runtime(sid)
                    # 1) Spawn silent worker -> binds scoped cap_v1.* token + auto-bridges `@coordinator [done]`
                    res = await rt.spawn_workers(
                        name="gw-w1", prompt="Audit module", workdir=str(self.repo_dir),
                        model="m1", return_immediately=False, wait_seconds=10.0,
                    )
                    self.assertEqual(res["tasks"][0]["status"]["state"], models.TaskState.COMPLETED.value)
                    self.assertTrue(bound_payloads and str(bound_payloads[0].get("cap_token") or "").startswith("cap_v1."))
                    board = mgr.board_service.read_board(sid)
                    self.assertTrue(any(
                        m.get("sender") == "gw-w1" and "@coordinator [done]" in str(m.get("summary") or "")
                        for m in board["messages"]
                    ))

                    # 2) Lossless in-place switch_model via session.mutate
                    sw = await rt.switch_model("gw-w1", model="m2", return_immediately=False, wait_seconds=10.0)
                    self.assertTrue(sw["switched"] and sw["lossless"])
                    self.assertTrue(any(op.get("operation") == "model" and op["payload"].get("model") == "m2" for op in mutated_ops))

                    # 3) Live mid-turn P2P steer wakes busy gateway worker immediately over WS
                    t2 = asyncio.create_task(rt.spawn_workers(
                        name="gw-w2", prompt="Long task", workdir=str(self.repo_dir),
                        model="m1", return_immediately=False, wait_seconds=10.0,
                    ))
                    await asyncio.wait_for(w2_started.wait(), timeout=5.0)
                    mgr.board_service.post_message(
                        sender="coordinator", sender_role="coordinator",
                        summary="@gw-w2 [urgent] pivot to hotfix", swarm_id=sid,
                    )
                    res2 = await asyncio.wait_for(t2, timeout=8.0)
                    self.assertEqual(res2["tasks"][0]["status"]["state"], models.TaskState.COMPLETED.value)
                    self.assertTrue(any("pivot to hotfix" in txt for txt in steered_texts))
                finally:
                    await mgr.shutdown()
                    srv.close()
                    await srv.wait_closed()

        asyncio.run(_run())

    def test_real_mcp_stdio_server_embedded_http_sse_and_close_e2e(self) -> None:
        async def _run() -> None:
            app_data = self.tmp_root / "app_data"
            brain_root = app_data / "brain"
            prim_cid = "e1000001-1111-4111-8111-111111111111"
            arch_cid = "e2000002-2222-4222-8222-222222222222"
            for cid in (prim_cid, arch_cid):
                (brain_root / cid / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)
            (brain_root / prim_cid / ".system_generated" / "subagents").mkdir(parents=True, exist_ok=True)
            (brain_root / prim_cid / ".system_generated" / "subagents" / f"{arch_cid}.json").write_text(
                json.dumps({"conversationId": arch_cid, "subagentDescriptor": {"role": "Architect"}}),
                encoding="utf-8",
            )

            async def _list_roots(_context: object) -> types.ListRootsResult:
                return types.ListRootsResult(roots=[types.Root(uri=self.repo_dir.as_uri(), name="repo")])

            env = dict(os.environ)
            env["HERMES_A2A_STATE_DIR"] = str(self.state_dir)
            env["ANTIGRAVITY_APP_DATA_DIR"] = str(app_data)
            env["HERMES_A2A_HTTP_PORT"] = "0"
            env.pop("HERMES_A2A_HTTP_URL", None)
            env.pop("HERMES_A2A_SWARM_ID", None)
            env.pop("HERMES_A2A_HTTP_TOKEN", None)

            params = StdioServerParameters(
                command=sys.executable,
                args=[str(MCP_SERVER_DIR / "server.py"), "--with-http", "--port", "0"],
                env=env,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write, list_roots_callback=_list_roots) as session:
                    await session.initialize()

                    # 1) Exact 7 MCP tools exposed over live stdio JSON-RPC
                    tools = await session.list_tools()
                    self.assertEqual(
                        {t.name for t in tools.tools},
                        {"swarm_catalog", "swarm_workspace", "swarm_manage", "swarm_worker", "swarm_board_post", "swarm_board_read", "swarm_wait"},
                    )

                    # 2) Workspace resolves via MCP roots & embedded HTTP server starts with CSPRNG token
                    wd_info = json.loads((await session.call_tool("swarm_workspace", {"action": "get"})).content[0].text)
                    self.assertEqual(wd_info["source"], "mcp_roots")
                    self.assertEqual(Path(wd_info["workdir"]).resolve(), self.repo_dir.resolve())

                    cat = json.loads((await session.call_tool("swarm_catalog", {})).content[0].text)
                    base_url = cat["http_url"]
                    self.assertTrue(base_url and base_url.startswith("http://127.0.0.1:"))
                    tok = (self.state_dir / "internal_token").read_text(encoding="utf-8").strip()
                    self.assertGreaterEqual(len(tok), 32)
                    auth_hdr = {"Authorization": f"Bearer {tok}"}

                    # 3) Pre-swarm SSE connects cleanly (swarm: null), transitions on init, receives coordinator_wake
                    sse_events: list[tuple[str, dict]] = []
                    sse_null_ready = asyncio.Event()
                    sse_live_ready = asyncio.Event()
                    sse_wake_ready = asyncio.Event()

                    async def _consume_sse() -> None:
                        async with httpx.AsyncClient(timeout=15.0) as hc:
                            async with hc.stream("GET", f"{base_url}/board/events?conversationId={prim_cid}", headers=auth_hdr) as resp:
                                self.assertEqual(resp.status_code, 200)
                                cur_ev = ""
                                async for line in resp.aiter_lines():
                                    if line.startswith("event: "):
                                        cur_ev = line[7:].strip()
                                    elif line.startswith("data: "):
                                        pl = json.loads(line[6:])
                                        sse_events.append((cur_ev, pl))
                                        if cur_ev == "snapshot" and pl.get("swarm") is None:
                                            sse_null_ready.set()
                                        elif cur_ev == "snapshot" and pl.get("swarm") == prim_cid:
                                            sse_live_ready.set()
                                        elif cur_ev == "coordinator_wake":
                                            sse_wake_ready.set()
                                            return

                    sse_task = asyncio.create_task(_consume_sse())
                    try:
                        await asyncio.wait_for(sse_null_ready.wait(), timeout=8.0)

                        init_res = json.loads((await session.call_tool("swarm_manage", {
                            "action": "init", "primary_conversation_id": prim_cid, "title": "Stdio E2E", "workspace": str(self.repo_dir),
                        })).content[0].text)
                        self.assertEqual(init_res["swarm_id"], prim_cid)
                        await asyncio.wait_for(sse_live_ready.wait(), timeout=8.0)

                        # Register IDE architect & post P2P message waking coordinator
                        reg = json.loads((await session.call_tool("swarm_manage", {
                            "action": "register_member", "name": "sys-arch", "role": "architect", "conversation_id": arch_cid,
                        })).content[0].text)
                        self.assertEqual(reg["swarm_id"], prim_cid)
                        self.assertEqual(reg["member"]["role"], "architect")

                        post = json.loads((await session.call_tool("swarm_board_post", {
                            "sender": "sys-arch", "summary": "@coordinator [done] stdio E2E verified",
                        })).content[0].text)
                        await asyncio.wait_for(sse_wake_ready.wait(), timeout=8.0)

                        # Wait tool returns immediately with post & HTTP observer confirms role + omitRaw + /board/raw
                        w_res = json.loads((await session.call_tool("swarm_wait", {
                            "since": post["seq"] - 1, "mentions_only": True, "timeout_seconds": 3.0,
                        })).content[0].text)
                        self.assertTrue(w_res["woken"])
                        self.assertEqual(w_res["messages"][0]["seq"], post["seq"])

                        async with httpx.AsyncClient(timeout=10.0) as hc:
                            self.assertEqual((await hc.get(f"{base_url}/board?conversationId={prim_cid}")).status_code, 401)
                            r_snap = await hc.get(f"{base_url}/board?conversationId={prim_cid}&omitRaw=1", headers=auth_hdr)
                            self.assertEqual(r_snap.status_code, 200)
                            snap = r_snap.json()
                            self.assertEqual(snap["raw"], {})
                            arch_m = next(m for m in snap["members"] if m["name"] == "sys-arch")
                            self.assertEqual(arch_m["role"], "architect")
                            r_raw = await hc.get(f"{base_url}/board/raw?conversationId={prim_cid}&kind=board", headers=auth_hdr)
                            self.assertEqual(r_raw.status_code, 200)
                            self.assertTrue(r_raw.json()["content"])

                        # Close swarm cleanly via MCP
                        cl = json.loads((await session.call_tool("swarm_manage", {"action": "close"})).content[0].text)
                        self.assertTrue(cl["closed"] and cl["archived"])
                    finally:
                        if not sse_task.done():
                            sse_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await sse_task

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
