"""Contract tests for repository CLI scripts: install.py, doctor.py, check_privacy.py, and prepare_hermes_catalog.py."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import REPO_ROOT

from scripts import check_privacy, doctor, prepare_hermes_catalog

SCRIPTS_DIR = REPO_ROOT / "scripts"


class ScriptsCliContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-scripts-cli-")
        self.tmp_root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_install_dry_run_copy_and_link_modes_never_mutate_disk(self) -> None:
        for mode in ("copy", "link"):
            target_root = self.tmp_root / f"dry-{mode}"
            mcp_dir = target_root / "mcp"
            ag_cfg = target_root / "ag_config"
            hermes_dir = target_root / "hermes"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "install.py"),
                    "--mode",
                    mode,
                    "--mcp-dir",
                    str(mcp_dir),
                    "--antigravity-config-dir",
                    str(ag_cfg),
                    "--hermes-dir",
                    str(hermes_dir),
                    "--dry-run",
                    "--non-interactive",
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"mode={mode} failed: {proc.stderr or proc.stdout}")
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertTrue(report["dryRun"])
            self.assertEqual(report["mode"], mode)
            self.assertEqual(Path(report["paths"]["mcpDir"]), mcp_dir.resolve())
            self.assertTrue(report["actions"])
            self.assertFalse(target_root.exists(), f"--dry-run mode={mode} must not create target dirs")

    def test_install_copy_and_link_isolated_and_doctor_checks_bundled_ui(self) -> None:
        # 1) Real isolated install (--mode copy --skip-venv) + idempotent mcp_config.json patch
        copy_root = self.tmp_root / "inst-copy"
        mcp_dir = copy_root / "mcp"
        ag_cfg = copy_root / "ag_config"
        hermes_dir = copy_root / "hermes"
        ag_cfg.mkdir(parents=True, exist_ok=True)
        cfg_file = ag_cfg / "mcp_config.json"
        cfg_file.write_text(json.dumps({"mcpServers": {"other": {"command": "echo"}}}), encoding="utf-8")

        for run_idx in range(2):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "install.py"),
                    "--mode",
                    "copy",
                    "--skip-venv",
                    "--non-interactive",
                    "--json",
                    "--mcp-dir",
                    str(mcp_dir),
                    "--antigravity-config-dir",
                    str(ag_cfg),
                    "--hermes-dir",
                    str(hermes_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            report = json.loads(proc.stdout)
            self.assertEqual(report["mode"], "copy")
            self.assertFalse(report["dryRun"])
            self.assertIsInstance(report["doctor"], dict)
            # Only backup on first modifying write, not on unchanged second run
            backups = list(ag_cfg.glob("mcp_config.json.bak.*"))
            self.assertEqual(len(backups), 1, f"Expected single backup across idempotent re-run #{run_idx + 1}")

        cfg_doc = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertIn("other", cfg_doc["mcpServers"])
        self.assertIn("hermes-a2a", cfg_doc["mcpServers"])
        self.assertTrue((ag_cfg / "plugins" / "hermes-swarm" / "sidecars" / "swarm_board" / "ui" / "index.html").is_file())
        self.assertFalse((ag_cfg / "plugins" / "hermes-swarm" / "sidecars" / "swarm_board" / "wakeup_bridge.mjs").exists())
        self.assertTrue((hermes_dir / "plugins" / "antigravity-hermes-bridge" / "plugin.yaml").is_file())

        # 2) doctor.run_doctor checks antigravity_plugin, antigravity_mcp_config, hermes_bridge_plugin, role_policy
        doc_ok = doctor.run_doctor(
            mcp_dir=mcp_dir,
            antigravity_config_dir=ag_cfg,
            gemini_dir=copy_root / "gemini",
            hermes_home=hermes_dir,
        )
        by_name = {c["name"]: c for c in doc_ok["checks"]}
        self.assertTrue(by_name["python"]["ok"])
        self.assertTrue(by_name["antigravity_plugin"]["ok"], msg=by_name["antigravity_plugin"])
        self.assertTrue(by_name["antigravity_mcp_config"]["ok"], msg=by_name["antigravity_mcp_config"])
        self.assertTrue(by_name["hermes_bridge_plugin"]["ok"], msg=by_name["hermes_bridge_plugin"])
        self.assertTrue(by_name["role_policy"]["ok"], msg=by_name["role_policy"])
        # Because --skip-venv was passed, mcp_server venv check fails cleanly rather than false-passing
        self.assertFalse(by_name["mcp_server"]["ok"])

        # Removing bundled ui/index.html causes antigravity_plugin check to fail closed
        (ag_cfg / "plugins" / "hermes-swarm" / "sidecars" / "swarm_board" / "ui" / "index.html").unlink()
        doc_missing = doctor.run_doctor(
            mcp_dir=mcp_dir,
            antigravity_config_dir=ag_cfg,
            gemini_dir=copy_root / "gemini",
            hermes_home=hermes_dir,
        )
        missing_chk = next(c for c in doc_missing["checks"] if c["name"] == "antigravity_plugin")
        self.assertFalse(missing_chk["ok"])
        self.assertIn("ui/index.html", missing_chk["detail"])

        # 3) Real isolated link mode creates directory junctions / symlinks pointing straight into repo
        link_root = self.tmp_root / "inst-link"
        link_mcp = link_root / "mcp"
        link_ag = link_root / "ag_config"
        link_hermes = link_root / "hermes"
        proc_link = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "install.py"),
                "--mode",
                "link",
                "--skip-venv",
                "--non-interactive",
                "--json",
                "--mcp-dir",
                str(link_mcp),
                "--antigravity-config-dir",
                str(link_ag),
                "--hermes-dir",
                str(link_hermes),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        link_rep = json.loads(proc_link.stdout)
        self.assertEqual(link_rep["mode"], "link")
        ag_link = link_ag / "plugins" / "hermes-swarm"
        br_link = link_hermes / "plugins" / "antigravity-hermes-bridge"
        # Antigravity's plugin loader skips symlinks/junctions, so link mode copies antigravity-plugin as a real dir.
        self.assertTrue(ag_link.is_dir())
        self.assertFalse(ag_link.is_symlink())
        self.assertTrue((ag_link / "plugin.json").is_file())
        self.assertTrue((ag_link / "sidecars" / "swarm_board" / "ui" / "index.html").is_file())
        self.assertEqual(br_link.resolve(), (REPO_ROOT / "packages" / "hermes-bridge").resolve())
        # Clean up Windows junction before TemporaryDirectory teardown to avoid traversing into repo
        if sys.platform == "win32":
            br_link.rmdir()
        else:
            br_link.unlink()

    def test_check_privacy_regression_fixtures_and_allowlist(self) -> None:
        # 1) Clean repo fixture passes with 0 findings, respecting public allowlist
        clean_dir = self.tmp_root / "privacy-clean"
        clean_dir.mkdir(parents=True, exist_ok=True)
        (clean_dir / "README.md").write_text(
            "Repo: https://github.com/MAHDI-AQ/hermes-swarm\nmaintainer: MAHDI-AQ\n",
            encoding="utf-8",
        )
        (clean_dir / "code.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        self.assertEqual(check_privacy.scan_repo(clean_dir), [])

        # 2) Dynamically assembled forbidden patterns trigger every rule cleanly
        dirty_dir = self.tmp_root / "privacy-dirty"
        (dirty_dir / "src").mkdir(parents=True, exist_ok=True)
        (dirty_dir / "docs").mkdir(parents=True, exist_ok=True)
        (dirty_dir / "tests").mkdir(parents=True, exist_ok=True)

        # Build test fixture strings dynamically so this test file itself stays 100% clean
        bad_lines = [
            f"author = '{'mah' + 'di'}'",
            f"org = '{'sal' + 'iya'}'",
            f"repo = '{'local-agent' + '-lab'}'",
            f"host = '{'ai-' + 'server'}'",
            f"win = '{'C:/Us' + 'ers/alice/project'}'",
            f"posix = '{'/ho' + 'me/alice/work'}'",
            f"ip = '{'192.' + '168.10.42'}'",
            f"tok = '{'sk-ant-' + 'a' * 24}'",
            f"uuid = '{'2cb6b9ce-' + '2fd7-45f3-ba7a-7955066ece6e'}'",
            f"role = '{'que' + 'en'}'",
        ]
        (dirty_dir / "src" / "leak.py").write_text("\n".join(bad_lines) + "\n", encoding="utf-8")
        # Role vocabulary words in docs/ and tests/ are exempt, while real secrets/PII are NOT
        (dirty_dir / "docs" / "note.md").write_text(f"The {'own' + 'er'} approves.\n", encoding="utf-8")
        (dirty_dir / "tests" / "test_x.py").write_text(f"label = '{'own' + 'er'}'\n", encoding="utf-8")

        findings = check_privacy.scan_repo(dirty_dir)
        rules_hit = {f["rule"] for f in findings}
        for expected_rule in (
            "personal_name",
            "company_name",
            "private_project",
            "private_host_or_user",
            "windows_user_path",
            "posix_home_path",
            "private_lan_ip",
            "secret_token_literal",
            "private_session_uuid",
            "forbidden_role_term",
        ):
            self.assertIn(expected_rule, rules_hit, f"Missing expected privacy rule: {expected_rule}")
        self.assertFalse(any(f["file"].startswith(("docs/", "tests/")) for f in findings))

        # CLI exits non-zero on dirty fixture and 0 on clean fixture
        res_dirty = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_privacy.py"), "--root", str(dirty_dir)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res_dirty.returncode, 1)
        res_clean = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "check_privacy.py"), "--root", str(clean_dir)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res_clean.returncode, 0)

    def test_prepare_hermes_catalog_metadata_parity_and_drift_detection(self) -> None:
        # 1) Repo catalog & plugin.yaml pass strict metadata parity
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "prepare_hermes_catalog.py"),
                "--check-only",
                "--allow-missing-hermes",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        self.assertIn("metadata parity verified", proc.stdout)

        # 2) Drifted catalog YAML fails parity check cleanly
        bad_cat = self.tmp_root / "drifted_catalog.yaml"
        shutil.copy2(prepare_hermes_catalog.DEFAULT_CATALOG_YAML, bad_cat)
        bad_text = bad_cat.read_text(encoding="utf-8")
        bad_text = bad_text.replace("maintainer: MAHDI-AQ", "maintainer: unknown")
        bad_cat.write_text(bad_text, encoding="utf-8")
        errs = prepare_hermes_catalog.check_metadata_parity(prepare_hermes_catalog.MANIFEST_YAML, bad_cat)
        self.assertTrue(any("maintainer" in e for e in errs), msg=errs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
