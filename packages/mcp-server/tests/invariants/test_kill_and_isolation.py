"""Invariant tests for HTTP auth/CSRF, scoped capability tokens, post-kill 403, isolation, paths, and worktrees."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import init_temp_git_repo, isolated_env, isolated_mcp_context

import http_server
import runtime as runtime_mod
import server as mcp_srv
import store
import transcripts
import win_launcher
import worktree as worktree_mod


class KillAndIsolationInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-inv-sec-")
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = init_temp_git_repo(self.tmp_root / "repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mandatory_bearer_auth_rfc3986_host_csrf_and_content_type(self) -> None:
        with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_A2A_HTTP_TOKEN": None}):
            mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
            try:
                sid = "sec-auth-swarm"
                mgr.store.upsert_meta(sid, title="Auth Test", workspace=str(self.repo_dir), primary_conversation_id="conv-auth-1")
                app = http_server.create_a2a_app(mgr)

                # Mandatory per-boot CSPRNG bearer token (never optional None)
                tok = app.state.bearer_token
                self.assertTrue(isinstance(tok, str) and len(tok) >= 32)
                client = TestClient(app, base_url="http://127.0.0.1")
                auth_hdr = {"Authorization": f"Bearer {tok}"}

                # Unauthenticated / wrong-token requests fail closed with 401
                self.assertEqual(client.get("/board?conversationId=conv-auth-1").status_code, 401)
                self.assertEqual(client.get("/board/raw?conversationId=conv-auth-1&kind=board").status_code, 401)
                self.assertEqual(client.get("/board?conversationId=conv-auth-1", headers={"Authorization": "Bearer wrong"}).status_code, 401)
                self.assertEqual(client.get("/board?conversationId=conv-auth-1", headers=auth_hdr).status_code, 200)

                # Strict RFC 3986 loopback Host validation
                for bad_host in ("evil@127.0.0.1:8080", "127.0.0.1.evil.com", "evil.example", "127.0.0.1:999999", "127.0.0.1:0"):
                    self.assertEqual(
                        client.get("/board?conversationId=conv-auth-1", headers={**auth_hdr, "Host": bad_host}).status_code,
                        403,
                        f"Expected 403 for Host={bad_host!r}",
                    )
                for good_host in ("127.0.0.1", "localhost:9910", "[::1]:9910"):
                    self.assertEqual(
                        client.get("/board?conversationId=conv-auth-1", headers={**auth_hdr, "Host": good_host}).status_code,
                        200,
                        f"Expected 200 for Host={good_host!r}",
                    )

                # Origin & Sec-Fetch-Site CSRF guards
                self.assertEqual(
                    client.get("/board?conversationId=conv-auth-1", headers={**auth_hdr, "Origin": "https://evil.example"}).status_code,
                    403,
                )
                self.assertEqual(
                    client.get("/board?conversationId=conv-auth-1", headers={**auth_hdr, "Origin": "http://127.0.0.1:9999"}).status_code,
                    403,
                )
                self.assertEqual(
                    client.get("/board?conversationId=conv-auth-1", headers={**auth_hdr, "Sec-Fetch-Site": "cross-site"}).status_code,
                    403,
                )

                # Content-Type: application/json enforced on mutating internal routes (415)
                r_415 = client.post(
                    "/internal/board/post",
                    headers={"Authorization": f"Bearer {mgr.get_internal_token()}", "Content-Type": "text/plain"},
                    content=b'{"swarmId":"sec-auth-swarm","sender":"coordinator","summary":"bad ct"}',
                )
                self.assertEqual(r_415.status_code, 415)
            finally:
                asyncio.run(mgr.shutdown())

    def test_scoped_cap_token_sender_enforcement_cross_swarm_and_killed_403_all_routes(self) -> None:
        with isolated_env({"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_A2A_HTTP_TOKEN": None}):
            mgr = runtime_mod.SwarmManager(state_dir=self.state_dir)
            try:
                sid = "sec-cap-swarm"
                sid_other = "sec-cap-other"
                mgr.store.upsert_meta(sid, title="Cap Swarm", workspace=str(self.repo_dir), primary_conversation_id="conv-cap-a")
                mgr.store.upsert_meta(sid_other, title="Other Swarm", workspace=str(self.repo_dir), primary_conversation_id="conv-cap-b")
                mgr.board_service.upsert_member("w-scoped", role="worker", runtime="hermes", state="waiting", conversation_id="conv-w-scoped", swarm_id=sid)
                mgr.board_service.upsert_member("w-peer", role="worker", runtime="hermes", state="waiting", swarm_id=sid)
                mgr.board_service.claim_scope(scope="src/owned.py", holder="w-peer", swarm_id=sid)
                mgr.board_service.claim_scope(scope="src/scoped.py", holder="w-scoped", swarm_id=sid)

                app = http_server.create_a2a_app(mgr)
                client = TestClient(app, base_url="http://127.0.0.1")

                # holder=None wildcard release is eliminated at both service & HTTP layers
                with self.assertRaises(ValueError):
                    mgr.board_service.release_scope(scope="src/owned.py", holder=None, swarm_id=sid)
                r_no_holder = client.post(
                    "/internal/board/release",
                    headers={"Authorization": f"Bearer {mgr.get_internal_token()}"},
                    json={"swarmId": sid, "scope": "src/owned.py"},
                )
                self.assertEqual(r_no_holder.status_code, 400)
                self.assertIn("src/owned.py", mgr.board_service.list_claims(swarm_id=sid)["claims"])

                # Scoped cap_v1.* token derives sender & role server-side (spoof attempt ignored)
                cap_tok = mgr.board_service.mint_capability_token(
                    "w-scoped", role="worker", signing_key=mgr.get_internal_token(), swarm_id=sid,
                )
                self.assertTrue(cap_tok.startswith("cap_v1."))
                cap_hdr = {"Authorization": f"Bearer {cap_tok}"}

                r_post = client.post(
                    "/internal/board/post",
                    headers=cap_hdr,
                    json={"swarmId": sid, "sender": "coordinator", "senderRole": "coordinator", "summary": "Spoof attempt"},
                )
                self.assertEqual(r_post.status_code, 200)
                self.assertEqual(r_post.json()["sender"], "w-scoped")
                self.assertEqual(r_post.json()["senderRole"], "worker")

                # Tampered token rejected, cross-swarm rejected (403), force claim takeover rejected (403)
                tampered_hdr = {"Authorization": f"Bearer {cap_tok[:-4]}zzzz"}
                self.assertIn(client.post("/internal/board/read", headers=tampered_hdr, json={"swarmId": sid}).status_code, (401, 403))
                self.assertEqual(client.post("/internal/board/read", headers=cap_hdr, json={"swarmId": sid_other}).status_code, 403)
                self.assertEqual(
                    client.post("/internal/board/claim", headers=cap_hdr, json={"swarmId": sid, "scope": "src/owned.py", "force": True}).status_code,
                    403,
                )

                # After kill_member, claims are released, conv binding deactivated, and ALL /internal/* routes return 403
                kill_res = mgr.board_service.kill_member("w-scoped", swarm_id=sid)
                self.assertTrue(kill_res["killed"])
                self.assertIn("src/scoped.py", kill_res["releasedScopes"])
                self.assertIsNone(mgr.store.resolve_swarm_for_conversation("conv-w-scoped"))

                for method, path, payload in (
                    ("GET", f"/internal/board/read?swarmId={sid}", None),
                    ("POST", "/internal/board/read", {"swarmId": sid}),
                    ("POST", "/internal/board/read", {"swarmId": sid, "status": True}),
                    ("POST", "/internal/board/post", {"swarmId": sid, "summary": "zombie"}),
                    ("POST", "/internal/board/claim", {"swarmId": sid, "scope": "src/new.py"}),
                    ("POST", "/internal/board/release", {"swarmId": sid, "scope": "src/new.py"}),
                    ("POST", "/internal/board/channel", {"swarmId": sid, "op": "list"}),
                    ("GET", f"/internal/deliveries/wait?swarm={sid}&member=w-scoped&timeout=1", None),
                    ("POST", "/internal/deliveries/claim", {"swarmId": sid, "member": "w-scoped"}),
                    ("POST", "/internal/deliveries/ack", {"swarmId": sid, "member": "w-scoped", "deliveryIds": [1]}),
                ):
                    resp = client.get(path, headers=cap_hdr) if method == "GET" else client.post(path, headers=cap_hdr, json=payload)
                    self.assertEqual(resp.status_code, 403, f"Expected 403 on {method} {path} after kill, got {resp.status_code}")
            finally:
                asyncio.run(mgr.shutdown())

    def test_strict_conversation_isolation_local_resume_and_env_allowlist(self) -> None:
        brain_root = self.tmp_root / "app_data" / "brain"
        prim_a = "b1000001-1111-4111-8111-111111111111"
        prim_b = "b2000002-2222-4222-8222-222222222222"
        for cid in (prim_a, prim_b):
            (brain_root / cid / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)

        env = {"HERMES_A2A_STATE_DIR": str(self.state_dir), "ANTIGRAVITY_APP_DATA_DIR": str(self.tmp_root / "app_data")}
        with isolated_env(env), isolated_mcp_context(self.state_dir) as (mgr, _):
            # 1) Parallel conversations sharing ONE workspace remain strictly isolated on HTTP
            sid_a = store.derive_swarm_id(conversation_id=prim_a)
            sid_b = store.derive_swarm_id(conversation_id=prim_b)
            mgr.store.upsert_meta(sid_a, title="Swarm A", workspace=str(self.repo_dir), primary_conversation_id=prim_a)
            mgr.store.upsert_meta(sid_b, title="Swarm B", workspace=str(self.repo_dir), primary_conversation_id=prim_b)
            mgr.board_service.post_message(sender="w-a", summary="Only in A", swarm_id=sid_a)
            mgr.board_service.post_message(sender="w-b", summary="Only in B", swarm_id=sid_b)

            app = http_server.create_a2a_app(mgr)
            client = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {app.state.bearer_token}"})

            # ?swarm= without conversationId returns swarm: null; ?swarm= override ignored when conversationId present
            self.assertIsNone(client.get(f"/board?swarm={sid_a}").json()["swarm"])
            snap_a = client.get(f"/board?conversationId={prim_a}&swarm={sid_b}").json()
            self.assertEqual(snap_a["swarm"], sid_a)
            self.assertEqual([m["summary"] for m in snap_a["messages"]], ["Only in A"])

            # 2) No `local-*` resume hijack in SwarmRuntime
            rt_a = mgr.get_runtime(sid_a)
            self.assertIsNone(rt_a._resolve_resume_target("local-session-99"))
            self.assertIsNone(rt_a._resolve_resume_target("local-anything"))

            # 3) Strict conversationId validation rejects path traversal and unknown/spliced UUIDs
            ok_trav, _ = transcripts.validate_coordinator_conversation_id("../escape", prim_a)
            self.assertFalse(ok_trav)
            ok_unk, _ = transcripts.validate_coordinator_conversation_id("00000000-0000-4000-8000-000000000000", prim_a)
            self.assertFalse(ok_unk)
            with self.assertRaises(ValueError):
                asyncio.run(mcp_srv.swarm_manage(
                    "register_member",
                    swarm_id=sid_a,
                    name="bad-arch",
                    role="architect",
                    member_conversation_id="00000000-0000-4000-8000-000000000000",
                ))

        # 4) Worker subprocess env allowlist strips bridge tokens, IDE secrets, and API keys
        sanitized = win_launcher.build_worker_subprocess_env(
            base_env={
                "PATH": "/usr/bin",
                "HERMES_A2A_HTTP_TOKEN": "super-secret-http-tok",
                "HERMES_SWARM_HTTP_TOKEN": "super-secret-swarm-tok",
                "ANTIGRAVITY_API_SECRET": "ide-secret",
                "MCP_INTERNAL_KEY": "mcp-secret",
                "OPENAI_API_KEY": "provider-key",
                "DB_PASSWORD": "pw",
                "HERMES_HOME": str(self.tmp_root / "hermes"),
            }
        )
        self.assertEqual(sanitized["PATH"], "/usr/bin")
        self.assertEqual(sanitized["HERMES_HOME"], str(self.tmp_root / "hermes"))
        for forbidden in (
            "HERMES_A2A_HTTP_TOKEN",
            "HERMES_SWARM_HTTP_TOKEN",
            "ANTIGRAVITY_API_SECRET",
            "MCP_INTERNAL_KEY",
            "OPENAI_API_KEY",
            "DB_PASSWORD",
        ):
            self.assertNotIn(forbidden, sanitized)

    def test_preresolve_unsafe_paths_and_swarm_scoped_worktree_containment(self) -> None:
        # 1) Pre-resolve rejection of UNC, remote file://, NTFS ADS, NUL bytes, and Windows device names
        for bad_path in (
            r"\\evil-server\share\repo",
            "//evil-server/share/repo",
            "file://evil-server/share/repo",
            "C:/safe/file.txt:hidden_stream",
            "C:/safe/nul_byte\x00.txt",
            "C:/safe/CON/file.txt",
            "C:/safe/NUL",
            "C:/safe/COM1.log",
            "C:/safe/LPT1",
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_path!r}"):
                store.assert_safe_local_path(bad_path)
        for reserved in ("CON", "nul", "PRN", "AUX", "COM1", "LPT1"):
            self.assertEqual(store.sanitize_swarm_id(reserved), "")

        # 2) Swarm-scoped worktree containment, sibling isolation, and zero rmtree on git remove failure
        async def _run_wt() -> None:
            wt_a = await worktree_mod.create_worktree(self.repo_dir, "impl-a", swarm_id="sw-sec-a")
            wt_b = await worktree_mod.create_worktree(self.repo_dir, "impl-b", swarm_id="sw-sec-b")
            self.assertEqual(wt_a.branch, "swarm/sw-sec-a/impl-a")
            self.assertEqual(wt_b.branch, "swarm/sw-sec-b/impl-b")
            self.assertTrue(Path(wt_a.worktree_path).is_dir())
            self.assertTrue(Path(wt_b.worktree_path).is_dir())

            # Escape targets rejected before running git
            with self.assertRaises(ValueError):
                await worktree_mod.remove_worktree(self.repo_dir, self.repo_dir, swarm_id="sw-sec-a")
            with self.assertRaises(ValueError):
                await worktree_mod.remove_worktree(self.repo_dir, self.repo_dir / ".worktrees" / "sw-sec-a", swarm_id="sw-sec-a")
            with self.assertRaises(ValueError):
                await worktree_mod.remove_worktree(self.repo_dir, wt_b.worktree_path, swarm_id="sw-sec-a")

            # Simulated git worktree remove failure MUST NEVER call rmtree and MUST preserve non-empty files
            marker = Path(wt_a.worktree_path) / "precious.txt"
            marker.write_text("do not delete on git failure", encoding="utf-8")
            orig_git = worktree_mod._run_git

            async def _fail_remove(cwd: str | Path, *git_args: str, timeout: float = 20.0) -> tuple[int, bytes, bytes]:
                if len(git_args) >= 2 and git_args[0] == "worktree" and git_args[1] == "remove":
                    return (128, b"", b"simulated lock")
                return await orig_git(cwd, *git_args, timeout=timeout)

            with patch.object(worktree_mod, "_run_git", side_effect=_fail_remove):
                fail_res = await worktree_mod.remove_worktree(self.repo_dir, wt_a.worktree_path, swarm_id="sw-sec-a")
            self.assertFalse(fail_res["ok"])
            self.assertTrue(marker.is_file())

            # Prune sw-sec-a cleanly without touching sibling sw-sec-b
            pruned = await worktree_mod.prune_worktrees(self.repo_dir, active_ids=set(), swarm_id="sw-sec-a")
            self.assertTrue(pruned["ok"])
            self.assertFalse(Path(wt_a.worktree_path).exists())
            self.assertTrue(Path(wt_b.worktree_path).is_dir())

            # Clean up sibling sw-sec-b
            ok_b = await worktree_mod.remove_worktree(self.repo_dir, wt_b.worktree_path, swarm_id="sw-sec-b", branch=wt_b.branch)
            self.assertTrue(ok_b["ok"])
            self.assertFalse(Path(wt_b.worktree_path).exists())

        asyncio.run(_run_wt())


if __name__ == "__main__":
    unittest.main(verbosity=2)
