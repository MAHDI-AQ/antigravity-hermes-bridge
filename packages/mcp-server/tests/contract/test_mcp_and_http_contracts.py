"""Contract tests for the 7-tool MCP surface, P2P board cursor/close semantics, and Observer HTTP API."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import sys
import tempfile
import unittest

from starlette.testclient import TestClient

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import init_temp_git_repo, isolated_env, isolated_mcp_context

import board as board_mod
import http_server
import runtime as runtime_mod
import server as mcp_srv
import store

EXPECTED_MCP_TOOLS = frozenset({
    "swarm_catalog",
    "swarm_workspace",
    "swarm_manage",
    "swarm_worker",
    "swarm_board_post",
    "swarm_board_read",
    "swarm_wait",
})


class McpAndHttpContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-contract-")
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = init_temp_git_repo(self.tmp_root / "repo")
        self.brain_root = self.tmp_root / "app_data" / "brain"
        self.brain_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_exact_seven_mcp_tool_schemas_and_p2p_instructions(self) -> None:
        tools = asyncio.run(mcp_srv.mcp.list_tools())
        by_name = {t.name: t for t in tools}
        self.assertEqual(set(by_name.keys()), EXPECTED_MCP_TOOLS)

        def _props(tool_name: str) -> dict:
            t = by_name[tool_name]
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
            return schema["properties"]

        # Verify critical typed parameters on every contract tool
        manage_props = _props("swarm_manage")
        for key in ("action", "swarm_id", "primary_conversation_id", "member_conversation_id", "name", "role", "plan"):
            self.assertIn(key, manage_props)
        read_props = _props("swarm_board_read")
        for key in ("swarm_id", "since", "seqs", "status", "agent", "mark_read_by", "scope_action", "limit"):
            self.assertIn(key, read_props)
        self.assertEqual(inspect.signature(mcp_srv.swarm_board_read).parameters["limit"].default, 100)
        self.assertEqual(inspect.signature(board_mod.BoardService.read_messages).parameters["limit"].default, 100)

        post_props = _props("swarm_board_post")
        for key in ("sender", "sender_role", "summary", "kind", "channel", "to", "details", "files"):
            self.assertIn(key, post_props)
        wait_props = _props("swarm_wait")
        for key in ("since", "mentions_only", "timeout_seconds", "target"):
            self.assertIn(key, wait_props)
        worker_props = _props("swarm_worker")
        for key in ("action", "name", "prompt", "role", "worktree", "model", "allow_ide_only_role"):
            self.assertIn(key, worker_props)

        # ORCHESTRATOR_INSTRUCTIONS stays concise (<=12 non-empty lines), enforces /hermes-swarm dormancy, and teaches true P2P
        inst_lines = [ln for ln in mcp_srv.ORCHESTRATOR_INSTRUCTIONS.splitlines() if ln.strip()]
        self.assertLessEqual(len(inst_lines), 12)
        self.assertIn("/hermes-swarm", mcp_srv.ORCHESTRATOR_INSTRUCTIONS)
        self.assertIn("@peer", mcp_srv.ORCHESTRATOR_INSTRUCTIONS)
        self.assertIn("register_member", mcp_srv.ORCHESTRATOR_INSTRUCTIONS)
        self.assertIn('action="close"', mcp_srv.ORCHESTRATOR_INSTRUCTIONS)

    def test_register_member_never_creates_orphan_swarm(self) -> None:
        prim_cid = "10000001-1111-4111-8111-111111111111"
        child1_cid = "20000002-2222-4222-8222-222222222222"
        child2_cid = "30000003-3333-4333-8333-333333333333"
        for cid in (prim_cid, child1_cid, child2_cid):
            (self.brain_root / cid / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)
        (self.brain_root / prim_cid / ".system_generated" / "subagents").mkdir(parents=True, exist_ok=True)
        for cid, label in ((child1_cid, "Architect"), (child2_cid, "Reviewer")):
            (self.brain_root / prim_cid / ".system_generated" / "subagents" / f"{cid}.json").write_text(
                json.dumps({"conversationId": cid, "subagentDescriptor": {"role": label}}),
                encoding="utf-8",
            )

        env = {"HERMES_A2A_STATE_DIR": str(self.state_dir), "ANTIGRAVITY_APP_DATA_DIR": str(self.tmp_root / "app_data")}
        with isolated_env(env), isolated_mcp_context(self.state_dir) as (mgr, _):
            async def _run() -> None:
                init_res = json.loads(await mcp_srv.swarm_manage(
                    "init",
                    primary_conversation_id=prim_cid,
                    title="No Orphan Swarm",
                    workspace=str(self.repo_dir),
                ))
                sid = init_res["swarm_id"]

                # Omitting swarm_id & primary_conversation_id uses session context, NOT child1_cid
                reg1 = json.loads(await mcp_srv.swarm_manage(
                    "register_member",
                    name="sys-arch",
                    role="architect",
                    conversation_id=child1_cid,
                    assignment="Audit layout",
                ))
                self.assertEqual(reg1["swarm_id"], sid)
                self.assertEqual(reg1["member"]["conversationId"], child1_cid)
                self.assertEqual(reg1["member"]["role"], "architect")
                self.assertFalse(mgr.store.swarm_exists(child1_cid))

                # Cold session context with explicit swarm_id + member_conversation_id
                mcp_srv._session_conversation_id = None
                mcp_srv._session_swarm_id = None
                reg2 = json.loads(await mcp_srv.swarm_manage(
                    "register_member",
                    swarm_id=sid,
                    name="code-rev",
                    role="reviewer",
                    member_conversation_id=child2_cid,
                    assignment="Review diff",
                ))
                self.assertEqual(reg2["swarm_id"], sid)
                self.assertEqual(reg2["member"]["conversationId"], child2_cid)
                self.assertEqual(reg2["member"]["role"], "reviewer")
                self.assertFalse(mgr.store.swarm_exists(child2_cid))
                non_default = [s["swarmId"] for s in mgr.store.list_swarms() if s["swarmId"] != "default"]
                self.assertEqual(non_default, [sid])

            asyncio.run(_run())

    def test_swarm_board_read_non_mutating_cursor_and_scope_claims(self) -> None:
        prim_cid = "40000004-4444-4444-8444-444444444444"
        env = {"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_A2A_SKIP_BRAIN_CHECK": "1"}
        with isolated_env(env), isolated_mcp_context(self.state_dir) as (mgr, _):
            async def _run() -> None:
                init_res = json.loads(await mcp_srv.swarm_manage(
                    "init",
                    primary_conversation_id=prim_cid,
                    title="Cursor Safety",
                    workspace=str(self.repo_dir),
                ))
                sid = init_res["swarm_id"]
                mgr.board_service.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)
                mgr.board_service.upsert_member("worker-a", role="worker", runtime="hermes", state="working", swarm_id=sid)

                await mcp_srv.swarm_board_post(sender="worker-a", summary="@coordinator step 1", swarm_id=sid)
                await mcp_srv.swarm_board_post(sender="worker-a", summary="@coordinator step 2", swarm_id=sid)

                # Default swarm_board_read without agent/mark_read_by MUST NOT mutate coordinator.lastReadSeq
                read_plain = json.loads(await mcp_srv.swarm_board_read(swarm_id=sid, since=0))
                self.assertEqual(read_plain["count"], 2)
                b1 = mgr.board_service.read_board(sid)
                self.assertEqual(b1["members"]["coordinator"]["lastReadSeq"], 0)

                # Explicit mark_read_by with subset seqs advances contiguously (never jumps past unread #1)
                await mcp_srv.swarm_board_read(swarm_id=sid, seqs=[2], mark_read_by="coordinator")
                b2 = mgr.board_service.read_board(sid)
                self.assertEqual(b2["members"]["coordinator"]["lastReadSeq"], 0)

                # Explicit agent read of full feed advances contiguous cursor to #2
                read_adv = json.loads(await mcp_srv.swarm_board_read(swarm_id=sid, since=0, agent="coordinator"))
                self.assertEqual(read_adv["visibleUnread"], 0)
                b3 = mgr.board_service.read_board(sid)
                self.assertEqual(b3["members"]["coordinator"]["lastReadSeq"], 2)

                # Scope claims via swarm_board_read(scope_action=...)
                claimed = json.loads(await mcp_srv.swarm_board_read(
                    swarm_id=sid, scope_action="claim", scope="src/api.py", holder="worker-a", notes="edit",
                ))
                self.assertEqual(claimed["claimed"]["holder"], "worker-a")
                with self.assertRaises(board_mod.ScopeConflictError):
                    await mcp_srv.swarm_board_read(
                        swarm_id=sid, scope_action="claim", scope="src/api.py", holder="coordinator",
                    )
                listed = json.loads(await mcp_srv.swarm_board_read(swarm_id=sid, scope_action="list"))
                self.assertIn("src/api.py", listed["claims"])
                released = json.loads(await mcp_srv.swarm_board_read(
                    swarm_id=sid, scope_action="release", scope="src/api.py", holder="worker-a",
                ))
                self.assertIn("src/api.py", released["released"])

            asyncio.run(_run())

    def test_swarm_manage_close_and_removed_actions_rejected(self) -> None:
        prim_cid = "50000005-5555-4555-8555-555555555555"
        env = {"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_A2A_SKIP_BRAIN_CHECK": "1"}
        with isolated_env(env), isolated_mcp_context(self.state_dir) as (mgr, _):
            async def _run() -> None:
                init_res = json.loads(await mcp_srv.swarm_manage(
                    "init", primary_conversation_id=prim_cid, title="Close Lifecycle", workspace=str(self.repo_dir),
                ))
                sid = init_res["swarm_id"]

                # Removed legacy actions fail closed
                for dead_action in ("select", "archive"):
                    with self.assertRaises(ValueError):
                        await mcp_srv.swarm_manage(dead_action, swarm_id=sid)

                mgr.board_service.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="working", swarm_id=sid)
                mgr.board_service.upsert_member("arch-1", role="architect", runtime="antigravity", state="working", swarm_id=sid)
                mgr.board_service.upsert_member("dead-w", role="worker", runtime="hermes", state="killed", killed=True, swarm_id=sid)
                mgr.board_service.claim_scope(scope="src/a.py", holder="arch-1", swarm_id=sid)
                mgr.board_service.enqueue_pending_mention("arch-1", {"seq": 1, "summary": "ping"}, swarm_id=sid)
                self.assertTrue(any(s["swarmId"] == sid for s in mgr.list_active_wake_swarms()))

                closed = json.loads(await mcp_srv.swarm_manage("close", swarm_id=sid))
                self.assertTrue(closed["closed"])
                self.assertTrue(closed["archived"])
                self.assertTrue(closed["meta"]["closed"])
                self.assertTrue(closed["meta"]["archived"])

                board_after = mgr.board_service.read_board(sid)
                self.assertEqual(board_after["lifecycle"], "closed")
                self.assertEqual(board_after["members"]["coordinator"]["state"], "done")
                self.assertEqual(board_after["members"]["arch-1"]["state"], "done")
                self.assertEqual(board_after["members"]["arch-1"]["role"], "architect")
                self.assertEqual(board_after["members"]["dead-w"]["state"], "killed")
                self.assertTrue(board_after["members"]["dead-w"]["killed"])
                self.assertEqual(board_after["claims"], {})
                self.assertEqual(board_after["pendingMentions"], {})
                self.assertFalse(any(s["swarmId"] == sid for s in mgr.list_active_wake_swarms()))
                self.assertEqual(mgr.get_wake_catchup_events({sid: {"seq": 0, "wakeSeq": 0}}), [])

                # Closed swarms remain hidden from active-only lookups, yet readable on Observer /board
                self.assertIsNone(mgr.store.resolve_swarm_for_conversation(prim_cid))
                self.assertEqual(mgr.store.resolve_swarm_for_conversation(prim_cid, include_closed=True), sid)
                app = http_server.create_a2a_app(mgr)
                client = TestClient(
                    app,
                    base_url="http://127.0.0.1",
                    headers={"Authorization": f"Bearer {app.state.bearer_token}"},
                )
                r_closed_board = client.get(f"/board?conversationId={prim_cid}")
                self.assertEqual(r_closed_board.status_code, 200)
                cb = r_closed_board.json()
                self.assertEqual(cb["swarm"], sid)
                self.assertTrue(cb["closed"])
                self.assertTrue(cb["archived"])

            asyncio.run(_run())

    def test_http_observer_readonly_omit_raw_lazy_raw_etag_and_frame_containment(self) -> None:
        prim_cid = "60000006-6666-4666-8666-666666666666"
        other_cid = "70000007-7777-4777-8777-777777777777"
        with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_A2A_HTTP_TOKEN": None}):
            mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
            try:
                sid = store.derive_swarm_id(conversation_id=prim_cid)
                other_sid = store.derive_swarm_id(conversation_id=other_cid)
                mgr.store.upsert_meta(sid, title="HTTP Contract", workspace=str(self.repo_dir), primary_conversation_id=prim_cid)
                mgr.store.upsert_meta(other_sid, title="Other HTTP", workspace=str(self.repo_dir), primary_conversation_id=other_cid)

                frames_dir = mgr.store.paths(sid).frames_dir
                frames_dir.mkdir(parents=True, exist_ok=True)
                frame_png = frames_dir / "shot.png"
                frame_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 24)
                unreferenced_png = frames_dir / "secret.png"
                unreferenced_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
                outside_png = self.tmp_root / "outside.png"
                outside_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

                mgr.board_service.upsert_member("worker-1", role="worker", runtime="hermes", state="waiting", swarm_id=sid)
                mgr.board_service.post_message(
                    sender="worker-1",
                    sender_role="worker",
                    summary="@coordinator frame ready",
                    details=f"Screenshot: {frame_png} | Rendered shot",
                    swarm_id=sid,
                )

                app = http_server.create_a2a_app(mgr)
                client = TestClient(
                    app,
                    base_url="http://127.0.0.1",
                    headers={"Authorization": f"Bearer {app.state.bearer_token}"},
                )

                # Read-only GET /board never mutates meta or bumps revision
                rev_before = mgr.store.get_revision(sid)
                meta_before = mgr.store.read_meta(sid)

                r_full = client.get(f"/board?conversationId={prim_cid}")
                self.assertEqual(r_full.status_code, 200)
                snap = r_full.json()
                self.assertEqual(snap["swarm"], sid)
                self.assertNotIn("swarms", snap)
                self.assertIn("board", snap["raw"])
                self.assertEqual(mgr.store.get_revision(sid), rev_before)
                self.assertEqual(mgr.store.read_meta(sid), meta_before)

                # omitRaw=1 & compact=1 skip raw payload and share ETag; etag fast-path returns unchanged
                r_omit = client.get(f"/board?conversationId={prim_cid}&omitRaw=1")
                r_comp = client.get(f"/board?conversationId={prim_cid}&compact=1")
                self.assertEqual(r_omit.status_code, 200)
                self.assertEqual(r_omit.json()["raw"], {})
                self.assertEqual(r_omit.json()["etag"], r_comp.json()["etag"])
                self.assertNotEqual(r_omit.json()["etag"], snap["etag"])

                r_unch = client.get(f"/board?conversationId={prim_cid}&omitRaw=1&etag={r_omit.json()['etag']}")
                self.assertEqual(r_unch.status_code, 200)
                self.assertTrue(r_unch.json()["unchanged"])

                # Lazy /board/raw and /board/api/swarm/raw (direct /board/ui Raw tab) serve board, meta, members, archive
                for raw_route in ("/board/raw", "/board/api/swarm/raw"):
                    for kind in ("board", "meta", "members"):
                        r_raw = client.get(f"{raw_route}?conversationId={prim_cid}&kind={kind}")
                        self.assertEqual(r_raw.status_code, 200)
                        self.assertEqual(r_raw.json()["kind"], kind)
                        self.assertTrue(r_raw.json()["content"])
                    r_arch = client.get(f"{raw_route}?conversationId={prim_cid}&kind=archive")
                    self.assertEqual(r_arch.status_code, 200)
                    self.assertEqual(r_arch.json()["kind"], "archive")
                    self.assertEqual(client.get(f"{raw_route}?conversationId={prim_cid}&kind=bogus").status_code, 400)
                    self.assertEqual(client.get(f"{raw_route}?kind=board").status_code, 404)

                # Removed multi-swarm route, write route, and dead /internal/wake/* routes rejected
                self.assertEqual(client.get("/board/swarms").status_code, 404)
                self.assertIn(client.post("/board/post", json={"summary": "nope"}).status_code, (404, 405))
                self.assertEqual(client.get("/internal/wake/swarms").status_code, 404)
                self.assertEqual(client.get("/internal/wake/events").status_code, 404)

                # Frame containment: referenced frame allowed; unreferenced / cross-swarm / traversal / outside blocked
                r_ok = client.get(f"/board/frame?conversationId={prim_cid}&path={frame_png}")
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.headers["content-type"], "image/png")
                self.assertEqual(client.get(f"/board/frame?conversationId={prim_cid}&path={unreferenced_png}").status_code, 403)
                self.assertEqual(client.get(f"/board/frame?conversationId={other_cid}&path={frame_png}").status_code, 403)
                self.assertEqual(client.get(f"/board/frame?conversationId={prim_cid}&path=../outside.png").status_code, 403)
                self.assertEqual(client.get(f"/board/frame?conversationId={prim_cid}&path={outside_png}").status_code, 403)
            finally:
                asyncio.run(mgr.shutdown())


if __name__ == "__main__":
    unittest.main(verbosity=2)
