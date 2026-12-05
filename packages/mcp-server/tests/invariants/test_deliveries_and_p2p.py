"""Invariant tests for SQLite WAL deliveries outbox, all_done suppression, P2P routing, >100 wait, and HTTP wait."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

import httpx

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import init_temp_git_repo, isolated_env

import board as board_mod
import http_server
import models
import runtime as runtime_mod
import wakeup as wakeup_mod


class DeliveriesAndP2pInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-inv-deliv-")
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = init_temp_git_repo(self.tmp_root / "repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_delivery_outbox_state_machine_pending_leased_acked_and_dropped(self) -> None:
        with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir)}):
            bs = board_mod.BoardService(self.state_dir)
            sid = "outbox-fsm"
            bs._store.upsert_meta(sid, title="Outbox FSM", workspace=str(self.repo_dir), primary_conversation_id=sid)
            bs.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)
            bs.upsert_member("w-live", role="worker", runtime="hermes", state="working", swarm_id=sid)
            bs.upsert_member("w-kill", role="worker", runtime="hermes", state="working", swarm_id=sid)
            bs.upsert_member("w-dead", role="worker", runtime="hermes", state="killed", killed=True, swarm_id=sid)

            # Mention live + dead: ONLY killed=0 members receive pending deliveries
            msg = bs.post_message(
                sender="coordinator", sender_role="coordinator", summary="@w-live @w-kill @w-dead start", swarm_id=sid,
            )
            self.assertEqual(len(bs.db.list_pending_deliveries(sid, "w-live")), 1)
            self.assertEqual(len(bs.db.list_pending_deliveries(sid, "w-kill")), 1)
            self.assertEqual(bs.db.list_pending_deliveries(sid, "w-dead"), [])

            # pending -> leased
            claimed = bs.db.claim_deliveries(sid, "w-live", lease_owner="runner-1", lease_seconds=30.0)
            self.assertEqual(claimed["reason"], "delivery")
            self.assertEqual(len(claimed["deliveries"]), 1)
            d1 = claimed["deliveries"][0]
            self.assertEqual(d1["state"], "leased")
            self.assertEqual(d1["eventSeq"], msg["seq"])
            # While leased, a second claim gets nothing
            self.assertEqual(bs.db.claim_deliveries(sid, "w-live", lease_owner="runner-2")["deliveries"], [])

            # leased -> pending via release_delivery_leases (zero-loss transient retry)
            self.assertEqual(bs.db.release_delivery_leases(sid, "w-live", [d1["deliveryId"]]), 1)
            reclaimed = bs.db.claim_deliveries(sid, "w-live", lease_owner="runner-2", lease_seconds=30.0)
            self.assertEqual(len(reclaimed["deliveries"]), 1)

            # Expired lease automatically returns to pending and is reclaimable
            past_iso = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            con = sqlite3.connect(str(self.state_dir / "swarm.db"))
            try:
                con.execute("UPDATE deliveries SET lease_expires_at = ? WHERE delivery_id = ?", (past_iso, d1["deliveryId"]))
                con.commit()
            finally:
                con.close()
            reclaimed_exp = bs.db.claim_deliveries(sid, "w-live", lease_owner="runner-3", lease_seconds=30.0)
            self.assertEqual(len(reclaimed_exp["deliveries"]), 1)

            # leased -> acked
            self.assertEqual(bs.db.ack_deliveries(sid, "w-live", [d1["deliveryId"]], lease_owner="runner-3"), 1)
            self.assertEqual(bs.db.list_pending_deliveries(sid, "w-live"), [])

            # pending/leased -> dropped on kill_member
            bs.db.claim_deliveries(sid, "w-kill", lease_owner="runner-k", lease_seconds=30.0)
            kill_res = bs.kill_member("w-kill", swarm_id=sid)
            self.assertEqual(kill_res["droppedDeliveries"], 1)
            con = sqlite3.connect(str(self.state_dir / "swarm.db"))
            try:
                st_row = con.execute(
                    "SELECT state FROM deliveries WHERE swarm_id = ? AND recipient = 'w-kill'", (sid,),
                ).fetchone()
                self.assertEqual(st_row[0], "dropped")
            finally:
                con.close()

            # close_swarm drops remaining pending deliveries and blocks any future delivery inserts
            bs.post_message(sender="coordinator", sender_role="coordinator", summary="@w-live round 2", swarm_id=sid)
            self.assertEqual(len(bs.db.list_pending_deliveries(sid, "w-live")), 1)
            close_res = bs.close_swarm(swarm_id=sid)
            self.assertGreaterEqual(close_res["droppedDeliveries"], 1)
            self.assertEqual(bs.db.list_pending_deliveries(sid, "w-live"), [])

    def test_all_done_never_emitted_on_cancel_or_kill(self) -> None:
        with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir)}):
            mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
            try:
                sid = "all-done-guard"
                mgr.store.upsert_meta(sid, title="All Done Guard", workspace=str(self.repo_dir), primary_conversation_id=sid)
                mgr.board_service.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)

                # DB layer strictly suppresses all_done for any cancel/kill cause
                for bad_cause in ("canceled", "cancelled", "cancel", "killed", "kill", "aborted", "stopped"):
                    self.assertIsNone(
                        mgr.board_service.db.record_lifecycle_delivery(
                            sid, "coordinator", "all_done", cause=bad_cause, payload={"cause": bad_cause},
                        ),
                        f"all_done must NEVER be recorded for cause={bad_cause!r}",
                    )
                normal = mgr.board_service.db.record_lifecycle_delivery(
                    sid, "coordinator", "all_done", cause="normal", payload={"ok": True},
                )
                self.assertIsNotNone(normal)

                # Runtime layer: killing active workers emits ZERO all_active_finished / all_done wakes
                async def _run_kill() -> None:
                    rt = mgr.get_runtime(sid)
                    emitted: list[tuple[str, dict]] = []
                    mgr._emit_board_event_orig = mgr._emit_board_event
                    q = mgr.subscribe_board(sid)
                    for i in range(1, 4):
                        wname = f"w-{i}"
                        mgr.board_service.upsert_member(wname, role="worker", runtime="hermes", state="working", swarm_id=sid)
                        tid = f"task-k-{i}"
                        with rt._state_rlock:
                            rt._tasks[tid] = {
                                "id": tid,
                                "contextId": f"ctx-{i}",
                                "status": {"state": models.TaskState.WORKING.value, "timestamp": models.now_iso()},
                                "metadata": {"workerConfig": {"worker_name": wname, "role": "worker"}},
                            }
                    for i in range(1, 4):
                        await rt.kill_worker(f"w-{i}", reason="Cancelled by coordinator")
                    while not q.empty():
                        ev = q.get_nowait()
                        emitted.append((str(ev.get("event") or ""), ev))
                    mgr.unsubscribe_board(sid, q)
                    self.assertFalse(
                        any(
                            ev_name in ("all_active_finished", "all_done")
                            or (isinstance(p.get("data"), dict) and p["data"].get("trigger") in ("all_active_finished", "all_done"))
                            for ev_name, p in emitted
                        ),
                        f"Spurious all_done wake emitted on kill: {emitted}",
                    )

                asyncio.run(_run_kill())
            finally:
                asyncio.run(mgr.shutdown())

    def test_p2p_mentions_channels_all_and_three_tier_classification(self) -> None:
        # Mention extraction strips trailing punctuation, ignores emails & code blocks
        mentions = board_mod.extract_mentions(
            "Ping @coordinator., email dev@example.com, `@ignored`, ```\n@fenced\n``` and @impl-1!"
        )
        self.assertEqual(mentions, ["coordinator", "impl-1"])
        self.assertEqual(board_mod.extract_channel_mentions("Alert @#backend and @#general"), ["#backend"])

        # P2P worker routing: @peer, sharded prefix, @#channel (ignoring archived), @all (excluding observers/killed/sender)
        board = {
            "channels": {
                "#general": {"name": "#general", "archived": False},
                "#backend": {"name": "#backend", "archived": False, "members": ["impl-1", "ver-1"]},
                "#legacy": {"name": "#legacy", "archived": True, "members": ["impl-1"]},
            },
            "members": {
                "coordinator": {"name": "coordinator", "role": "coordinator", "runtime": "antigravity", "state": "waiting"},
                "impl-1": {"name": "impl-1", "role": "worker", "runtime": "hermes", "state": "waiting", "channels": ["#general", "#backend"]},
                "impl-2": {"name": "impl-2", "role": "worker", "runtime": "hermes", "state": "waiting", "channels": ["#general"]},
                "ver-1": {"name": "ver-1", "role": "verifier", "runtime": "hermes", "state": "waiting", "channels": ["#general", "#backend"]},
                "dead-1": {"name": "dead-1", "role": "worker", "runtime": "hermes", "state": "killed", "killed": True, "channels": ["#general"]},
                "mon-1": {"name": "mon-1", "role": "monitor", "runtime": "hermes", "state": "waiting", "channels": ["*"]},
                "ide-arch": {"name": "ide-arch", "role": "architect", "runtime": "antigravity", "state": "waiting", "channels": ["*"]},
            },
        }
        self.assertEqual(
            wakeup_mod.resolve_worker_targets({"sender": "coordinator", "mentions": ["impl"]}, board),
            ["impl-1", "impl-2"],
        )
        self.assertEqual(
            wakeup_mod.resolve_worker_targets({"sender": "impl-1", "mentions": [], "channelMentions": ["#backend", "#legacy"]}, board),
            ["ver-1", "mon-1"],
        )
        self.assertEqual(
            wakeup_mod.resolve_worker_targets({"sender": "coordinator", "mentions": ["all"]}, board),
            ["impl-1", "impl-2", "ver-1"],
        )

        # Strict 3-tier wake classification
        self.assertEqual(wakeup_mod.classify_wake_event({"sender": "primary", "senderRole": "primary", "summary": "@coordinator go"}), "coordinator_wake")
        self.assertIsNone(wakeup_mod.classify_wake_event({"sender": "primary", "senderRole": "primary", "summary": "note"}))
        self.assertEqual(wakeup_mod.classify_wake_event({"sender": "coordinator", "senderRole": "coordinator", "summary": "@primary review"}), "primary_wake")
        self.assertEqual(wakeup_mod.classify_wake_event({"sender": "coordinator", "senderRole": "coordinator", "type": "escalation", "summary": "need go"}), "primary_wake")
        self.assertIsNone(wakeup_mod.classify_wake_event({"sender": "coordinator", "senderRole": "coordinator", "summary": "@impl-1 build"}))
        self.assertEqual(wakeup_mod.classify_wake_event({"sender": "impl-1", "senderRole": "worker", "summary": "[done] shipped"}), "coordinator_wake")
        self.assertEqual(wakeup_mod.classify_wake_event({"sender": "impl-1", "senderRole": "worker", "type": "question", "summary": "which port?"}), "coordinator_wake")
        self.assertIsNone(wakeup_mod.classify_wake_event({"sender": "impl-1", "senderRole": "worker", "summary": "@ver-1 please check"}))
        self.assertIsNone(wakeup_mod.classify_wake_event({"sender": "leaf-sub", "senderRole": "subagent", "senderTier": 3, "summary": "@coordinator @primary [done]"}))

    def test_swarm_wait_prevents_limit_over_100_deadlock(self) -> None:
        """A matching mention beyond 100 unread messages MUST wake `wait_for_update` immediately instead of deadlocking."""
        with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir)}):
            bs = board_mod.BoardService(self.state_dir)
            sid = "wait-over-100"
            bs._store.upsert_meta(sid, title="Over 100", workspace=str(self.repo_dir), primary_conversation_id=sid)
            bs.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)
            bs.upsert_member("w-target", role="worker", runtime="hermes", state="waiting", swarm_id=sid)

            for i in range(1, 136):
                bs.post_message(sender="coordinator", sender_role="coordinator", summary=f"chatter #{i}", swarm_id=sid)
            target_msg = bs.post_message(
                sender="coordinator", sender_role="coordinator", summary="@w-target wake up at #136", swarm_id=sid,
            )
            self.assertEqual(target_msg["seq"], 136)

            # wait_for_update(since=0) MUST find seq 136 (past 100-message read default) immediately
            res = asyncio.run(bs.wait_for_update(
                swarm_id=sid, since=0, target="w-target", mentions_only=True, timeout_seconds=2.0,
            ))
            self.assertTrue(res["woken"])
            self.assertFalse(res["timedOut"])
            self.assertEqual([m["seq"] for m in res["messages"]], [136])

            # read_messages paginates cleanly with default limit=100 and supports full=True up to 2000
            page1 = bs.read_messages(swarm_id=sid, since=1, limit=100)
            self.assertEqual(page1["count"], 100)
            full_all = bs.read_messages(swarm_id=sid, since=0, limit=500, full=True)
            self.assertEqual(full_all["count"], 136)

    def test_http_deliveries_wait_claim_ack_and_kill_close_wakeups(self) -> None:
        async def _run() -> None:
            with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_A2A_HTTP_TOKEN": None}):
                mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
                sid = "http-deliv-wait"
                mgr.store.upsert_meta(sid, title="HTTP Deliveries", workspace=str(self.repo_dir), primary_conversation_id="conv-hw-p")
                bs = mgr.board_service
                bs.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)
                bs.upsert_member("arch-1", role="architect", runtime="antigravity", state="waiting", swarm_id=sid)
                bs.upsert_member("w-1", role="worker", runtime="hermes", state="working", swarm_id=sid)
                mgr.mention_router.set_callbacks(is_worker_busy=lambda _s, w: w.lower() == "w-1")

                msg = bs.post_message(sender="coordinator", sender_role="coordinator", summary="@arch-1 @w-1 review", swarm_id=sid)

                ctrl = http_server.EmbeddedA2AHttpController(mgr)
                base_url = ctrl.start(host="127.0.0.1", port=0)
                hdr = {"Authorization": f"Bearer {mgr.get_internal_token()}"}
                try:
                    async with httpx.AsyncClient(timeout=10.0) as hc:
                        # 1) POST /internal/deliveries/claim + /ack
                        rc = await hc.post(f"{base_url}/internal/deliveries/claim", headers=hdr, json={"swarmId": sid, "member": "w-1"})
                        self.assertEqual(rc.status_code, 200)
                        items = rc.json()["deliveries"]
                        self.assertEqual(len(items), 1)
                        self.assertEqual(items[0]["eventSeq"], msg["seq"])
                        ra = await hc.post(
                            f"{base_url}/internal/deliveries/ack",
                            headers=hdr,
                            json={"swarmId": sid, "member": "w-1", "deliveryIds": [items[0]["deliveryId"]]},
                        )
                        self.assertEqual(ra.status_code, 200)
                        self.assertEqual(ra.json()["acked"], 1)

                        # 2) GET /internal/deliveries/wait?ack=1 returns pending delivery immediately
                        rw = await hc.get(
                            f"{base_url}/internal/deliveries/wait",
                            headers=hdr,
                            params={"swarm": sid, "member": "arch-1", "since": 0, "timeout": 2, "ack": "1"},
                        )
                        self.assertEqual(rw.status_code, 200)
                        self.assertEqual((rw.json()["woken"], rw.json()["reason"]), (True, "delivery"))
                        last_id = rw.json()["lastDeliveryId"]

                        # 3) Concurrent long-poll waiter wakes immediately on new P2P mention
                        wait_msg = asyncio.create_task(
                            hc.get(
                                f"{base_url}/internal/deliveries/wait",
                                headers=hdr,
                                params={"swarm": sid, "member": "arch-1", "since": last_id, "timeout": 8, "ack": "1"},
                            )
                        )
                        await asyncio.sleep(0.12)
                        bs.post_message(sender="w-1", sender_role="worker", summary="@arch-1 peer ping", swarm_id=sid)
                        r_peer = await asyncio.wait_for(wait_msg, timeout=3.0)
                        self.assertEqual((r_peer.json()["woken"], r_peer.json()["reason"]), (True, "delivery"))
                        last_id = r_peer.json()["lastDeliveryId"]

                        # 4) Concurrent waiter wakes immediately with reason="killed"
                        wait_kill = asyncio.create_task(
                            hc.get(
                                f"{base_url}/internal/deliveries/wait",
                                headers=hdr,
                                params={"swarm": sid, "member": "arch-1", "since": last_id, "timeout": 8},
                            )
                        )
                        await asyncio.sleep(0.12)
                        bs.kill_member("arch-1", swarm_id=sid)
                        r_kill = await asyncio.wait_for(wait_kill, timeout=3.0)
                        self.assertEqual(r_kill.json()["reason"], "killed")

                        # 5) Drain coordinator's IDE-relay delivery from step 3, then concurrent waiter wakes immediately with reason="swarm_closed"
                        r_coord_drain = await hc.post(
                            f"{base_url}/internal/deliveries/claim",
                            headers=hdr,
                            json={"swarmId": sid, "member": "coordinator", "ack": True},
                        )
                        self.assertEqual(r_coord_drain.status_code, 200)
                        coord_since = max((int(d.get("deliveryId") or 0) for d in (r_coord_drain.json().get("deliveries") or [])), default=0)
                        wait_close = asyncio.create_task(
                            hc.get(
                                f"{base_url}/internal/deliveries/wait",
                                headers=hdr,
                                params={"swarm": sid, "member": "coordinator", "since": coord_since, "timeout": 8},
                            )
                        )
                        await asyncio.sleep(0.12)
                        bs.close_swarm(swarm_id=sid)
                        r_close = await asyncio.wait_for(wait_close, timeout=3.0)
                        self.assertEqual(r_close.json()["reason"], "swarm_closed")
                finally:
                    ctrl.stop()
                    await mgr.shutdown()

        asyncio.run(_run())

    def test_worker_failure_and_input_required_wake_coordinator_and_ide_specialist_relay(self) -> None:
        async def _run() -> None:
            with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir)}):
                mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
                try:
                    sid = "fail-wake-ide-relay"
                    mgr.store.upsert_meta(sid, title="Failure Wake & IDE Relay", workspace=str(self.repo_dir), primary_conversation_id="conv-f-p")
                    bs = mgr.board_service
                    bs.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)
                    bs.upsert_member("ide-ver", role="verifier", runtime="antigravity", state="waiting", swarm_id=sid)
                    bs.upsert_member("impl-1", role="worker", runtime="hermes", state="working", swarm_id=sid)
                    rt = mgr.get_runtime(sid)

                    # 1) _finalize_failure posts a real [failed][quota] board alert waking coordinator wait_for_update
                    tid_fail = "task-fail-quota"
                    with rt._state_rlock:
                        rt._tasks[tid_fail] = {
                            "id": tid_fail,
                            "contextId": "ctx-fail",
                            "status": {"state": models.TaskState.WORKING.value, "timestamp": models.now_iso()},
                            "metadata": {"workerConfig": {"worker_name": "impl-1", "role": "worker"}, "liveActivity": {}},
                        }
                    await rt._finalize_failure(tid_fail, "HTTP 429 quota exceeded on upstream provider", [])
                    woke_fail = await bs.wait_for_update(
                        swarm_id=sid, since=0, target="coordinator", mentions_only=True, timeout_seconds=1.5,
                    )
                    self.assertTrue(woke_fail["woken"])
                    self.assertIn("[failed][quota]", woke_fail["messages"][0]["summary"])
                    last_seq = woke_fail["head"]

                    # 2) Parked IDE specialist wakes directly on @ide-ver without waking coordinator
                    ide_wait_task = asyncio.create_task(
                        bs.wait_for_update(swarm_id=sid, since=last_seq, target="ide-ver", mentions_only=True, timeout_seconds=4.0)
                    )
                    await asyncio.sleep(0.12)
                    msg_direct = bs.post_message(
                        sender="impl-1", sender_role="worker", summary="@ide-ver ready for parked review", swarm_id=sid,
                    )
                    woke_ide = await asyncio.wait_for(ide_wait_task, timeout=2.5)
                    self.assertTrue(woke_ide["woken"])
                    self.assertEqual([m["seq"] for m in woke_ide["messages"]], [msg_direct["seq"]])
                    coord_delivs = bs.db.list_pending_deliveries(sid, "coordinator")
                    self.assertFalse(any(d.get("eventSeq") == msg_direct["seq"] for d in coord_delivs))
                    last_seq = msg_direct["seq"]

                    # 3) Once IDE specialist exited wait (waiter_id cleared), @ide-ver queues coordinator relay wake
                    msg_relay = bs.post_message(
                        sender="impl-1", sender_role="worker", summary="@ide-ver follow-up recheck needed", swarm_id=sid,
                    )
                    woke_relay = await bs.wait_for_update(
                        swarm_id=sid, since=last_seq, target="coordinator", mentions_only=True, timeout_seconds=1.5,
                    )
                    self.assertTrue(woke_relay["woken"])
                    self.assertEqual([m["seq"] for m in woke_relay["messages"]], [msg_relay["seq"]])
                    coord_delivs2 = bs.db.list_pending_deliveries(sid, "coordinator")
                    self.assertTrue(any(d.get("eventSeq") == msg_relay["seq"] and d.get("cause") == "ide_member_relay" for d in coord_delivs2))
                finally:
                    await mgr.shutdown()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
