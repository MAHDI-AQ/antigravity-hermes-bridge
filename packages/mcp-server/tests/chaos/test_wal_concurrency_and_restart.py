"""Chaos and concurrency tests for SQLite WAL multi-thread/multi-process writes, crash recovery, and delivery leasing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import MCP_SERVER_DIR, init_temp_git_repo, isolated_env

import board as board_mod
import db as db_mod
import runtime as runtime_mod
import store


class WalConcurrencyAndRestartChaosTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-chaos-wal-")
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = init_temp_git_repo(self.tmp_root / "repo")

    def tearDown(self) -> None:
        key = os.path.normcase(os.path.abspath(str(self.state_dir)))
        with db_mod._DB_INSTANCES_GUARD:
            db_mod._DB_INSTANCES.pop(key, None)
        self._tmp.cleanup()

    def _assert_sqlite_integrity(self) -> None:
        db_file = self.state_dir / "swarm.db"
        self.assertTrue(db_file.is_file())
        con = sqlite3.connect(str(db_file))
        try:
            jm = str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            self.assertEqual(jm, "wal")
            chk = str(con.execute("PRAGMA integrity_check").fetchone()[0]).lower()
            self.assertEqual(chk, "ok")
        finally:
            con.close()

    def test_wal_pragmas_seven_tables_and_legacy_json_migration(self) -> None:
        legacy_sid = "legacy-chaos-1"
        legacy_dir = self.state_dir / "swarms" / legacy_sid
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "meta.json").write_text(
            json.dumps({
                "swarmId": legacy_sid,
                "title": "Legacy Chaos Swarm",
                "workspace": str(self.repo_dir),
                "primaryConversationId": "conv-leg-p",
                "coordinatorConversationId": "conv-leg-c",
                "wakeSeq": 7,
            }),
            encoding="utf-8",
        )
        (legacy_dir / "board.json").write_text(
            json.dumps({
                "swarmId": legacy_sid,
                "title": "Legacy Chaos Swarm",
                "nextSeq": 2,
                "members": {
                    "sys-arch": {
                        "name": "sys-arch",
                        "role": "architect",
                        "runtime": "antigravity",
                        "state": "waiting",
                        "conversationId": "conv-leg-arch",
                    },
                },
                "messages": [
                    {
                        "id": "bmsg-1",
                        "seq": 1,
                        "sender": "coordinator",
                        "senderRole": "coordinator",
                        "channel": "#general",
                        "type": "post",
                        "summary": "Legacy migrated message",
                        "createdAt": "2026-11-28T00:00:00Z",
                    },
                ],
                "claims": {
                    "src/core.py": {"scope": "src/core.py", "holder": "sys-arch", "notes": "mig", "claimedAt": "2026-11-28T00:00:00Z"},
                },
            }),
            encoding="utf-8",
        )

        st = store.SwarmStore(self.state_dir)
        meta = st.read_meta(legacy_sid)
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta["title"], "Legacy Chaos Swarm")
        self.assertEqual(meta["wakeSeq"], 7)
        self.assertEqual(st.resolve_swarm_for_conversation("conv-leg-arch"), legacy_sid)

        b = db_mod.get_db(self.state_dir).read_board_dict(legacy_sid)
        self.assertEqual(b["members"]["sys-arch"]["role"], "architect")
        self.assertEqual([m["summary"] for m in b["messages"]], ["Legacy migrated message"])
        self.assertIn("src/core.py", b["claims"])

        self._assert_sqlite_integrity()
        con = sqlite3.connect(str(self.state_dir / "swarm.db"))
        try:
            tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertTrue({"swarms", "conversations", "members", "messages", "deliveries", "tasks", "claims"}.issubset(tables))
        finally:
            con.close()

    def test_multithread_wal_concurrent_writes_and_reads(self) -> None:
        bs = board_mod.BoardService(self.state_dir)
        sid = "mt-wal-swarm"
        bs._store.upsert_meta(sid, title="MT WAL", workspace=str(self.repo_dir), primary_conversation_id=sid)
        bs.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)

        n_writers = 6
        per_writer = 10
        errors: list[BaseException] = []
        stop_readers = threading.Event()

        def _writer(tid: int) -> None:
            try:
                wname = f"writer-{tid}"
                bs.upsert_member(wname, role="worker", runtime="hermes", state="working", swarm_id=sid)
                for idx in range(per_writer):
                    bs.post_message(
                        sender=wname,
                        sender_role="worker",
                        summary=f"msg from {wname} #{idx}",
                        swarm_id=sid,
                    )
            except BaseException as exc:
                errors.append(exc)

        def _reader() -> None:
            try:
                while not stop_readers.is_set():
                    doc = bs.read_board(sid)
                    self.assertIsInstance(doc["messages"], list)
                    rev, _, _ = bs.db.get_swarm_revision(sid)
                    self.assertGreaterEqual(rev, 1)
            except BaseException as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=n_writers + 2) as pool:
            reader_futs = [pool.submit(_reader) for _ in range(2)]
            writer_futs = [pool.submit(_writer, i) for i in range(n_writers)]
            for f in writer_futs:
                f.result(timeout=30.0)
            stop_readers.set()
            for f in reader_futs:
                f.result(timeout=10.0)

        self.assertEqual(errors, [])
        board = bs.read_board(sid)
        seqs = [int(m["seq"]) for m in board["messages"]]
        self.assertEqual(seqs, list(range(1, n_writers * per_writer + 1)))
        self._assert_sqlite_integrity()

    def test_multiprocess_wal_writes_and_restart_recovery(self) -> None:
        sid = "mp-wal-swarm"
        st = store.SwarmStore(self.state_dir)
        st.upsert_meta(sid, title="MP WAL", workspace=str(self.repo_dir), primary_conversation_id=sid)

        worker_script = (
            "import sys; "
            f"sys.path.insert(0, {str(MCP_SERVER_DIR)!r}); "
            "import board as board_mod; "
            "sd, sid, wid, n = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]); "
            "bs = board_mod.BoardService(sd); "
            "bs.upsert_member(wid, role='worker', runtime='hermes', state='working', swarm_id=sid); "
            "bs.claim_scope(scope=f'src/{wid}.py', holder=wid, swarm_id=sid); "
            "[bs.post_message(sender=wid, sender_role='worker', summary=f'{wid} step {i}', swarm_id=sid) for i in range(n)]"
        )

        procs: list[subprocess.Popen[str]] = []
        n_procs, per_proc = 3, 8
        try:
            for idx in range(n_procs):
                p = subprocess.Popen(
                    [sys.executable, "-c", worker_script, str(self.state_dir), sid, f"proc-{idx}", str(per_proc)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                procs.append(p)
            for p in procs:
                out, err = p.communicate(timeout=30)
                self.assertEqual(p.returncode, 0, msg=f"Child writer failed: {err or out}")
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=5)

        # Simulate cold server restart by evicting cached SwarmDB instance and reopening from disk
        key = os.path.normcase(os.path.abspath(str(self.state_dir)))
        with db_mod._DB_INSTANCES_GUARD:
            db_mod._DB_INSTANCES.pop(key, None)

        fresh_db = db_mod.get_db(self.state_dir)
        board = fresh_db.read_board_dict(sid)
        seqs = [int(m["seq"]) for m in board["messages"]]
        self.assertEqual(seqs, list(range(1, n_procs * per_proc + 1)))
        for idx in range(n_procs):
            self.assertIn(f"proc-{idx}", board["members"])
            self.assertIn(f"src/proc-{idx}.py", board["claims"])
        self._assert_sqlite_integrity()

    def test_concurrent_delivery_claims_guarantee_exact_lease_exclusivity(self) -> None:
        bs = board_mod.BoardService(self.state_dir)
        sid = "claim-race-swarm"
        bs._store.upsert_meta(sid, title="Claim Race", workspace=str(self.repo_dir), primary_conversation_id=sid)
        bs.upsert_member("coordinator", role="coordinator", runtime="antigravity", state="waiting", swarm_id=sid)
        bs.upsert_member("w-pool", role="worker", runtime="hermes", state="working", swarm_id=sid)

        total_msgs = 24
        for idx in range(total_msgs):
            bs.post_message(sender="coordinator", sender_role="coordinator", summary=f"@w-pool job #{idx}", swarm_id=sid)

        claimed_by_thread: list[list[int]] = [[] for _ in range(8)]
        errors: list[BaseException] = []

        def _claimer(tid: int) -> None:
            try:
                while True:
                    res = bs.db.claim_deliveries(
                        sid, "w-pool", lease_owner=f"claimer-{tid}", lease_seconds=30.0, limit=3, ack=False,
                    )
                    items = res.get("deliveries") or []
                    if not items:
                        break
                    claimed_by_thread[tid].extend(int(d["deliveryId"]) for d in items)
            except BaseException as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_claimer, i) for i in range(8)]
            for f in futs:
                f.result(timeout=20.0)

        self.assertEqual(errors, [])
        all_claimed = [did for batch in claimed_by_thread for did in batch]
        # Every delivery is leased by AT MOST ONE thread (zero double-delivery!)
        self.assertEqual(len(all_claimed), total_msgs)
        self.assertEqual(len(set(all_claimed)), total_msgs)

        # Releasing leases restores all 24 deliveries cleanly back to pending
        self.assertEqual(bs.db.release_delivery_leases(sid, "w-pool", all_claimed), total_msgs)
        self.assertEqual(len(bs.db.list_pending_deliveries(sid, "w-pool", limit=50)), total_msgs)

    def test_lockfree_notifier_and_router_thread_safety(self) -> None:
        with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir)}):
            mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
            sid = "lockfree-safety"
            mgr.store.upsert_meta(sid, title="Lockfree", workspace=str(self.repo_dir), primary_conversation_id=sid)
            mgr.board_service.upsert_member("w-1", role="worker", runtime="hermes", state="working", swarm_id=sid)
            router = mgr.mention_router
            errors: list[BaseException] = []

            def _mutator(idx: int) -> None:
                try:
                    for step in range(25):
                        with router._pending_swarms_lock:
                            router._swarms_with_pending.add(f"{sid}-{idx}-{step % 3}")
                            router._swarms_with_pending.discard(f"{sid}-{idx}-{(step + 1) % 3}")
                        mgr.board_service.db.notifier.notify(sid, recipients={"w-1"}, reason="delivery")
                except BaseException as exc:
                    errors.append(exc)

            def _scanner() -> None:
                try:
                    for _ in range(50):
                        with router._pending_swarms_lock:
                            _ = list(router._swarms_with_pending)
                        _ = mgr.board_service.db.list_swarms_with_pending_deliveries()
                except BaseException as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(_mutator, i) for i in range(4)] + [pool.submit(_scanner) for _ in range(2)]
                for f in futs:
                    f.result(timeout=20.0)
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
