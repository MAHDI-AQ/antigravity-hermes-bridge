import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MCP_SERVER_DIR = Path(__file__).resolve().parents[1]
if str(MCP_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_SERVER_DIR))

import http_server
import models
import runtime as runtime_mod
import server
import store


def _write_invoke_transcript(brain_root: Path, parent_cid: str, child_cid: str, *, role: str = "Phase 3 Tail Runner", model: str = "flash") -> None:
    log_dir = brain_root / parent_cid / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    steps = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-30T01:23:00Z",
            "model": "gemini-4-hydrogen",
            "tool_calls": [
                {
                    "id": "tc-1",
                    "name": "invoke_subagent",
                    "args": {"TypeName": "self", "Role": role, "Model": model, "Prompt": "You are @lane-p3-tail"},
                }
            ],
        },
        {
            "step_index": 1,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-11-30T01:23:01Z",
            "content": json.dumps({"conversationId": child_cid, "status": "running"}),
        },
    ]
    (log_dir / "transcript.jsonl").write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")


class SubagentAutobindTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.brain_dir = Path(self.tmp.name) / "brain"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        self.mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
        self.patchers = [
            patch.object(server, "_swarm_mgr", self.mgr),
            patch("transcripts.resolve_antigravity_brain_roots", return_value=[self.brain_dir]),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self) -> None:
        asyncio.run(self.mgr.shutdown())
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def _init_swarm(self, sid: str, prim_cid: str, coord_cid: str, ws: str = "/tmp/ws1") -> None:
        self.mgr.store.upsert_meta(
            sid,
            primary_conversation_id=prim_cid,
            coordinator_conversation_id=coord_cid,
            workspace=ws,
            lifecycle="active",
        )
        self.mgr.board_service.upsert_member(
            "coordinator",
            role="coordinator",
            runtime="antigravity",
            conversation_id=coord_cid,
            swarm_id=sid,
        )

    def test_unregistered_child_auto_persisted_in_db_and_snapshot(self) -> None:
        sid = "11111111-1111-4111-8111-111111111111"
        coord_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        child_cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        self._init_swarm(sid, "00000000-0000-4000-8000-000000000000", coord_cid)
        _write_invoke_transcript(self.brain_dir, coord_cid, child_cid, role="Auditor")

        status_res = json.loads(asyncio.run(server.swarm_board_read(swarm_id=sid, status=True)))
        members = status_res["members"]
        self.assertIn("lane-p3-tail", members)
        self.assertEqual(members["lane-p3-tail"]["conversationId"], child_cid)

        snap = http_server.build_observer_snapshot(self.mgr, sid)
        snap_names = [m["name"] for m in snap["members"] if m.get("conversationId") == child_cid]
        self.assertEqual(snap_names, ["lane-p3-tail"])

    def test_same_turn_register_without_cid_backfills_no_duplicate(self) -> None:
        sid = "22222222-2222-4222-8222-222222222222"
        coord_cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        child_cid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        self._init_swarm(sid, "00000000-0000-4000-8000-000000000001", coord_cid)
        self.mgr.board_service.upsert_member(
            "lane-p3-tail",
            role="worker",
            runtime="antigravity",
            conversation_id=None,
            swarm_id=sid,
        )
        _write_invoke_transcript(self.brain_dir, coord_cid, child_cid, role="Tail Runner")

        self.mgr.reconcile_antigravity_subagents(sid)
        board = self.mgr.board_service.read_board(sid)
        members = board["members"]
        cid_matches = [k for k, v in members.items() if v.get("conversationId") == child_cid]
        self.assertEqual(cid_matches, ["lane-p3-tail"])
        self.assertEqual(len([k for k in members if "tail" in k.lower()]), 1)

    def test_unregistered_subagent_post_without_swarm_id_resolves_and_lazy_binds(self) -> None:
        sid = "33333333-3333-4333-8333-333333333333"
        coord_cid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        self._init_swarm(sid, "00000000-0000-4000-8000-000000000002", coord_cid)

        res = json.loads(asyncio.run(server.swarm_board_post(sender="lane-p3-tail", summary="All green")))
        self.assertEqual(res["sender"], "lane-p3-tail")
        board = self.mgr.board_service.read_board(sid)
        self.assertIn("lane-p3-tail", board["members"])

    def test_multiple_active_swarms_rejects_ambiguous_omitted_scope(self) -> None:
        self._init_swarm("44444444-4444-4444-8444-444444444444", "00000000-0000-4000-8000-000000000003", "ffffffff-ffff-4fff-8fff-fffffffffff1", ws="/tmp/w1")
        self._init_swarm("55555555-5555-4555-8555-555555555555", "00000000-0000-4000-8000-000000000004", "ffffffff-ffff-4fff-8fff-fffffffffff2", ws="/tmp/w2")

        with self.assertRaises(ValueError) as ctx:
            asyncio.run(server.swarm_board_post(sender="lane-p3-tail", summary="Should fail"))
        msg = str(ctx.exception)
        self.assertIn("44444444-4444-4444-8444-444444444444", msg)
        self.assertIn("55555555-5555-4555-8555-555555555555", msg)


if __name__ == "__main__":
    unittest.main()
