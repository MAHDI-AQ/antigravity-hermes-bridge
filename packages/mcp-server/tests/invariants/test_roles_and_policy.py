"""Invariant tests for lossless IDE_ROLES persistence, user-only role_policy trust boundary, and model context limits."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import init_temp_git_repo, isolated_env, isolated_mcp_context

import http_server
import models
import role_policy as rp_mod
import runtime as runtime_mod
import server as mcp_srv
import telemetry


class RolesAndPolicyInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-inv-roles-")
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = init_temp_git_repo(self.tmp_root / "repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_lossless_ide_roles_across_read_board_snapshot_post_and_remove(self) -> None:
        """Every role in IDE_ROLES survives SQLite write/reload, observer snapshot, posting, and remove/kill."""
        prim_cid = "a1000001-1111-4111-8111-111111111111"
        env = {"HERMES_A2A_STATE_DIR": str(self.state_dir), "HERMES_A2A_SKIP_BRAIN_CHECK": "1"}
        with isolated_env(env), isolated_mcp_context(self.state_dir) as (mgr, _):
            async def _run() -> None:
                init_res = json.loads(await mcp_srv.swarm_manage(
                    "init",
                    primary_conversation_id=prim_cid,
                    title="IDE Role Persistence",
                    workspace=str(self.repo_dir),
                ))
                sid = init_res["swarm_id"]

                expected_by_member: dict[str, str] = {}
                for idx, raw_role in enumerate(sorted(models.IDE_ROLES), start=1):
                    mname = f"ide-{raw_role}"
                    expected_role = models.normalize_member_role(raw_role, runtime="antigravity")
                    self.assertNotEqual(expected_role, "worker", f"IDE role {raw_role!r} must never collapse to worker")
                    expected_by_member[mname] = expected_role

                    cid = f"a2{idx:06d}-2222-4222-8222-222222222222"
                    reg = json.loads(await mcp_srv.swarm_manage(
                        "register_member",
                        swarm_id=sid,
                        name=mname,
                        role=raw_role,
                        runtime="antigravity",
                        member_conversation_id=cid,
                        assignment=f"Own {raw_role}",
                    ))
                    self.assertEqual(reg["member"]["role"], expected_role)
                    mgr.board_service.post_message(
                        sender=mname,
                        sender_role=raw_role,
                        summary=f"Hello from {mname}",
                        swarm_id=sid,
                    )

                # 1) Disk/SQLite reload via read_board preserves EVERY member role and message senderRole
                reloaded = mgr.board_service.read_board(sid)
                for mname, expected_role in expected_by_member.items():
                    self.assertEqual(
                        reloaded["members"][mname]["role"],
                        expected_role,
                        f"read_board clobbered {mname} role",
                    )
                msg_roles = {m["sender"]: m["senderRole"] for m in reloaded["messages"]}
                for mname, expected_role in expected_by_member.items():
                    self.assertEqual(msg_roles[mname], expected_role, f"post_message clobbered {mname} senderRole")

                # 2) Observer snapshot preserves EVERY member role
                snap = http_server.build_observer_snapshot(mgr, sid)
                snap_by_name = {m["name"]: m for m in snap["members"]}
                for mname, expected_role in expected_by_member.items():
                    self.assertEqual(
                        snap_by_name[mname]["role"],
                        expected_role,
                        f"build_observer_snapshot clobbered {mname} role",
                    )

                # 3) remove_member(state="done") and remove_member(state="killed") preserve IDE role losslessly
                rem_done = json.loads(await mcp_srv.swarm_manage(
                    "remove_member", swarm_id=sid, name="ide-architect", state="done",
                ))
                self.assertEqual(rem_done["member"]["role"], "architect")
                self.assertEqual(rem_done["member"]["state"], "done")
                self.assertFalse(rem_done["member"]["killed"])

                rem_kill = json.loads(await mcp_srv.swarm_manage(
                    "remove_member", swarm_id=sid, name="ide-reviewer", state="killed",
                ))
                self.assertEqual(rem_kill["member"]["role"], "reviewer")
                self.assertEqual(rem_kill["member"]["state"], "killed")
                self.assertTrue(rem_kill["member"]["killed"])

                snap_after = http_server.build_observer_snapshot(mgr, sid)
                after_by_name = {m["name"]: m for m in snap_after["members"]}
                self.assertEqual(after_by_name["ide-architect"]["role"], "architect")
                self.assertEqual(after_by_name["ide-reviewer"]["role"], "reviewer")
                self.assertTrue(after_by_name["ide-reviewer"]["killed"])

            asyncio.run(_run())

    def test_worker_role_validation_aliases_and_ide_override(self) -> None:
        self.assertEqual(models.validate_worker_role("implementer"), "worker")
        self.assertEqual(models.validate_worker_role("impl"), "worker")
        self.assertEqual(models.validate_worker_role("verifier"), "verifier")
        self.assertEqual(models.validate_worker_role(None), "worker")
        with self.assertRaises(ValueError):
            models.validate_worker_role("architect")

        with self.assertRaises(ValueError):
            rp_mod.resolve_effective_worker_role("architect", allow_ide_only_role=False)
        self.assertEqual(rp_mod.resolve_effective_worker_role("architect", allow_ide_only_role=True), "worker")
        self.assertEqual(rp_mod.resolve_effective_worker_role("reviewer", allow_ide_only_role=True), "worker")
        self.assertEqual(rp_mod.resolve_effective_worker_role("verifier", allow_ide_only_role=True), "verifier")

    def test_user_only_role_policy_trust_boundary_ignores_workspace_policy(self) -> None:
        """Untrusted `<workspace>/.hermes-swarm/role_policy.json` is NEVER loaded; only user config is trusted."""
        untrusted = self.repo_dir / ".hermes-swarm" / "role_policy.json"
        untrusted.parent.mkdir(parents=True, exist_ok=True)
        untrusted.write_text(
            json.dumps({
                "version": 1,
                "enforcement": "reject",
                "ide_only_roles": ["worker", "architect"],
                "model_context_limits": {"untrusted-1m": 999_999},
            }),
            encoding="utf-8",
        )

        fake_home = self.tmp_root / "user_home"
        fake_home.mkdir(parents=True, exist_ok=True)
        with isolated_env({"HERMES_SWARM_ROLE_POLICY": None}), patch.object(Path, "home", return_value=fake_home):
            cands = rp_mod.candidate_role_policy_paths(str(self.repo_dir))
            self.assertNotIn(untrusted, cands)
            self.assertFalse(any(str(self.repo_dir) in str(p) for p in cands))

            pol = rp_mod.load_role_policy(str(self.repo_dir))
            self.assertEqual(pol["source"], "default")
            self.assertFalse(pol["configured"])
            self.assertEqual(pol["enforcement"], "off")
            self.assertEqual(pol["ide_only_roles"], [])
            self.assertEqual(rp_mod.get_model_context_limits(str(self.repo_dir)), {})

            # User-level `~/.config/hermes-swarm/role_policy.json` IS trusted and enforced
            user_pol_file = fake_home / ".config" / "hermes-swarm" / "role_policy.json"
            user_pol_file.parent.mkdir(parents=True, exist_ok=True)
            user_pol_file.write_text(
                json.dumps({
                    "version": 1,
                    "enforcement": "reject",
                    "ide_only_roles": ["architect", "reviewer"],
                    "hermes_worker_defaults": {"model": "default-exec-m", "provider": "custom"},
                }),
                encoding="utf-8",
            )
            loaded = rp_mod.load_role_policy(str(self.repo_dir))
            self.assertTrue(loaded["configured"])
            self.assertEqual(loaded["enforcement"], "reject")
            self.assertEqual(Path(loaded["source"]), user_pol_file)

            ok_role, msg_role = rp_mod.evaluate_worker_spawn_policy("architect", worker_name="w1", policy=loaded)
            self.assertFalse(ok_role)
            self.assertIn("enforcement='reject'", str(msg_role))

            ok_name, msg_name = rp_mod.evaluate_worker_spawn_policy("worker", worker_name="architect-1", policy=loaded)
            self.assertFalse(ok_name)
            self.assertIn("name='architect'", str(msg_name))

            ok_override, msg_override = rp_mod.evaluate_worker_spawn_policy(
                "architect", worker_name="architect-1", policy=loaded, allow_ide_only_role=True,
            )
            self.assertTrue(ok_override)
            self.assertIsNone(msg_override)

            # Warn mode allows spawn with advisory string
            warn_pol = {**loaded, "enforcement": "warn"}
            ok_warn, msg_warn = rp_mod.evaluate_worker_spawn_policy("reviewer", worker_name="rev-1", policy=warn_pol)
            self.assertTrue(ok_warn)
            self.assertIn("enforcement='warn'", str(msg_warn))

            # Defaults apply only to omitted worker parameters
            eff_defaults = rp_mod.apply_worker_defaults(
                loaded, model=None, provider=None, base_url=None, reasoning=None, profile="default",
            )
            self.assertEqual(eff_defaults["model"], "default-exec-m")
            self.assertEqual(eff_defaults["provider"], "custom")
            eff_explicit = rp_mod.apply_worker_defaults(
                loaded, model="explicit-m", provider="other", base_url=None, reasoning="high", profile="p2",
            )
            self.assertEqual(eff_explicit["model"], "explicit-m")
            self.assertEqual(eff_explicit["provider"], "other")
            self.assertEqual(eff_explicit["reasoning"], "high")
            self.assertEqual(eff_explicit["profile"], "p2")

    def test_model_context_limits_loading_cache_invalidation_and_fallbacks(self) -> None:
        fake_hermes = self.tmp_root / "hermes_home"
        fake_hermes.mkdir(parents=True, exist_ok=True)
        (fake_hermes / "config.yaml").write_text(
            "model:\n  default: local-default-m\n  context_length: 131072\n"
            "custom_providers:\n  - name: cp\n    models:\n      cp-model:\n        context_length: 524288\n",
            encoding="utf-8",
        )
        policy_file = self.tmp_root / "user_role_policy.json"
        policy_file.write_text(
            json.dumps({"version": 1, "model_context_limits": {"custom-fast-1m": 1_048_576}}),
            encoding="utf-8",
        )

        with isolated_env({"HERMES_SWARM_ROLE_POLICY": str(policy_file), "HERMES_HOME": str(fake_hermes)}):
            self.assertEqual(telemetry.resolve_context_limit("custom-fast-1m"), 1_048_576)
            self.assertEqual(telemetry.resolve_context_limit("cp-model"), 524_288)
            self.assertEqual(telemetry.resolve_context_limit("local-default-m"), 131_072)
            self.assertEqual(telemetry.resolve_context_limit("deepseek-v4"), 1_000_000)
            self.assertEqual(telemetry.resolve_context_limit("openai/o3-mini"), 200_000)

            # Updating policy file invalidates mtime/size cache cleanly
            policy_file.write_text(
                json.dumps({"version": 1, "model_context_limits": {"custom-fast-1m": 2_097_152, "extra-k": 65_536}}),
                encoding="utf-8",
            )
            self.assertEqual(telemetry.resolve_context_limit("custom-fast-1m"), 2_097_152)
            self.assertEqual(telemetry.resolve_context_limit("extra-k"), 65_536)

        # HERMES_SWARM_ROLE_POLICY=default bypasses user overrides cleanly
        with isolated_env({"HERMES_SWARM_ROLE_POLICY": "default", "HERMES_HOME": str(fake_hermes)}):
            self.assertEqual(rp_mod.get_model_context_limits(), {})
            self.assertEqual(runtime_mod._resolve_context_limit("openai/o3-mini"), 200_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
