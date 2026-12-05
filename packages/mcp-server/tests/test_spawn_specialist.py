import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MCP_SERVER_DIR = Path(__file__).resolve().parents[1]
if str(MCP_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_SERVER_DIR))

import antigravity_conv
import runtime as runtime_mod
import server


class SpawnSpecialistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.daemon_dir = Path(self.tmp.name) / "daemon"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        self.mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
        self.p_mgr = patch.object(server, "_swarm_mgr", self.mgr)
        self.p_mgr.start()

    def tearDown(self) -> None:
        asyncio.run(self.mgr.shutdown())
        self.p_mgr.stop()
        self.tmp.cleanup()

    def test_model_effort_resolver_and_claude_ban(self) -> None:
        self.assertEqual(antigravity_conv.resolve_specialist_model("neon", "xhigh"), "gemini-4-neon-xhigh")
        self.assertEqual(antigravity_conv.resolve_specialist_model("carbon", "high"), "gemini-4-carbon-high")
        self.assertEqual(antigravity_conv.resolve_specialist_model("carbon", "xhigh"), "gemini-4-carbon-high")
        self.assertEqual(antigravity_conv.resolve_specialist_model("hydrogen", "low"), "gemini-4-hydrogen-low")
        self.assertEqual(antigravity_conv.resolve_specialist_model("gemini-4-neon-high"), "gemini-4-neon-high")
        for bad in ("claude-opus-5-5-high", "anthropic/claude-sonnet-4", "opus", "sonnet", "haiku"):
            with self.assertRaises(ValueError):
                antigravity_conv.resolve_specialist_model(bad)

    def test_hub_discovery_from_daemon_dir(self) -> None:
        (self.daemon_dir / "hub_31572.json").write_text(
            json.dumps({"pid": os.getpid(), "httpPort": 31572, "csrfToken": "tok-123"}),
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}, clear=False):
            addr, csrf = antigravity_conv.discover_ls_endpoint(daemon_dir=self.daemon_dir)
        self.assertEqual(addr, "127.0.0.1:31572")
        self.assertEqual(csrf, "tok-123")

    def test_spawn_specialist_persists_member_and_archives_on_close(self) -> None:
        sid = "66666666-6666-4666-8666-666666666666"
        prim_cid = "77777777-7777-4777-8777-777777777777"
        spec_cid = "88888888-8888-4888-8888-888888888888"
        self.mgr.store.upsert_meta(sid, primary_conversation_id=prim_cid, project_id="proj-1", workspace="/tmp/ws", lifecycle="active")

        calls: list[tuple[str, dict]] = []

        def fake_rpc(addr: str, csrf: str, method: str, payload: dict, *, timeout: float = 10.0) -> dict:
            calls.append((method, payload))
            if method == "CreateConversation":
                return {"conversation": {"id": spec_cid}}
            return {"conversation": {"id": spec_cid}}

        with (
            patch.object(antigravity_conv, "discover_ls_endpoint", return_value=("127.0.0.1:31572", "tok-123")),
            patch.object(antigravity_conv, "call_conversation_service", side_effect=fake_rpc),
        ):
            res = json.loads(
                asyncio.run(
                    server.swarm_manage(
                        action="spawn_specialist",
                        swarm_id=sid,
                        name="arch-neon",
                        role="architect",
                        model="neon",
                        effort="xhigh",
                        prompt="Analyze Xid 31",
                    )
                )
            )
            self.assertEqual(res["conversation_id"], spec_cid)
            self.assertEqual(res["model"], "gemini-4-neon-xhigh")
            self.assertEqual(calls[0][0], "CreateConversation")
            self.assertEqual(calls[0][1]["model"], "gemini-4-neon-xhigh")
            self.assertIn(f"swarm:{sid}", calls[0][1]["tags"])

            board = self.mgr.board_service.read_board(sid)
            self.assertEqual(board["members"]["arch-neon"]["conversationId"], spec_cid)
            self.assertEqual(board["members"]["arch-neon"]["provider"], "antigravity-conv")

            asyncio.run(server.swarm_manage(action="close", swarm_id=sid))
            archive_calls = [c for c in calls if c[0] == "UpdateConversation"]
            self.assertEqual(len(archive_calls), 1)
            self.assertEqual(archive_calls[0][1], {"conversationId": spec_cid, "annotations": {"archived": True}})


if __name__ == "__main__":
    unittest.main()
