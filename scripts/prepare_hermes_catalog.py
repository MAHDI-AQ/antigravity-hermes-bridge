#!/usr/bin/env python3
"""Prepare and strictly verify a NousResearch/hermes-agent plugin-catalog entry.

Enforces metadata parity between `packages/hermes-bridge/plugin.yaml` and the
catalog YAML, runs `hermes_cli.plugin_validate.validate_plugin_dir` under BOTH
clean env and `HERMES_SWARM_ID=probe` (requiring 0 errors, 0 warnings, and
`isolation.verdict == "host"`), and runs upstream `scan_plugin_payloads.py` and
`validate_plugin_catalog.py`. Fails closed if any validation check fails or
cannot run (unless `--allow-missing-hermes` is passed explicitly).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_DIR = REPO_ROOT / "packages" / "hermes-bridge"
MANIFEST_YAML = BRIDGE_DIR / "plugin.yaml"
AFTER_INSTALL_MD = BRIDGE_DIR / "after-install.md"
DEFAULT_CATALOG_YAML = REPO_ROOT / "docs" / "marketplace" / "antigravity-hermes-bridge.yaml"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PLACEHOLDER_MAINTAINERS = frozenset({"hermes-swarm-contributors", "contributors", "unknown", "tbd", "todo"})


def _load_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig")
    try:
        import yaml  # type: ignore[import-not-found]

        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError(f"{path} did not parse to a YAML mapping")
        return data
    except ImportError:
        pass
    try:
        from ruamel.yaml import YAML  # type: ignore[import-not-found]

        loader = YAML(typ="safe")
        data = loader.load(text)
        if not isinstance(data, dict):
            raise ValueError(f"{path} did not parse to a YAML mapping")
        return data
    except ImportError as exc:
        raise RuntimeError("PyYAML or ruamel.yaml is required to validate catalog/manifest parity") from exc


def _find_hermes_repo(explicit: str | None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        candidates.append(Path(env_home).expanduser() / "hermes-agent")
    candidates.extend([
        Path.home() / "AppData" / "Local" / "hermes" / "hermes-agent",
        Path.home() / ".hermes" / "hermes-agent",
    ])
    for cand in candidates:
        if (cand / "hermes_cli" / "plugin_validate.py").is_file():
            return cand
    return None


def _hermes_venv_python(hermes_repo: Path) -> str:
    for rel in ("venv/Scripts/python.exe", "venv/bin/python"):
        py = hermes_repo / rel
        if py.is_file():
            return str(py)
    return sys.executable


def _run(cmd: list[str], *, cwd: Path = REPO_ROOT, env: dict[str, str] | None = None, timeout: int = 90) -> int:
    print(f"+ {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, timeout=timeout, check=False)
    return int(proc.returncode)


def check_metadata_parity(manifest_path: Path, catalog_path: Path, *, require_head: bool = False) -> list[str]:
    """Verify strict field parity between plugin.yaml and the marketplace catalog YAML."""
    errors: list[str] = []
    if not manifest_path.is_file():
        return [f"Missing plugin manifest: {manifest_path}"]
    if not catalog_path.is_file():
        return [f"Missing catalog YAML: {catalog_path}"]
    if not AFTER_INSTALL_MD.is_file() or not AFTER_INSTALL_MD.read_text(encoding="utf-8").strip():
        errors.append(f"Missing or empty after-install.md at {AFTER_INSTALL_MD}")

    manifest = _load_yaml(manifest_path)
    catalog = _load_yaml(catalog_path)

    if str(catalog.get("name") or "") != str(manifest.get("name") or ""):
        errors.append(f"name mismatch: catalog={catalog.get('name')!r} vs plugin.yaml={manifest.get('name')!r}")
    if str(catalog.get("version") or "") != str(manifest.get("version") or ""):
        errors.append(f"version mismatch: catalog={catalog.get('version')!r} vs plugin.yaml={manifest.get('version')!r}")
    if str(catalog.get("requires_hermes") or "") != str(manifest.get("requires_hermes") or ""):
        errors.append(
            f"requires_hermes mismatch: catalog={catalog.get('requires_hermes')!r} vs plugin.yaml={manifest.get('requires_hermes')!r}"
        )
    if str(catalog.get("subdir") or "") != "packages/hermes-bridge":
        errors.append(f"subdir must be 'packages/hermes-bridge', got {catalog.get('subdir')!r}")
    if int(manifest.get("manifest_version") or 0) != 2 or int(manifest.get("api_version") or 0) != 1:
        errors.append("plugin.yaml must declare manifest_version: 2 and api_version: 1")

    maintainer = str(catalog.get("maintainer") or "").strip()
    if not maintainer or maintainer.lower() in PLACEHOLDER_MAINTAINERS:
        errors.append(f"maintainer must be a real GitHub handle, got {maintainer!r}")

    sha = str(catalog.get("sha") or "").strip()
    if not SHA_RE.fullmatch(sha):
        errors.append(f"catalog sha must be 40 lowercase hex chars, got {sha!r}")
    elif require_head:
        proc = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=15, check=False)
        head = (proc.stdout or "").strip()
        if proc.returncode == 0 and head and sha != head:
            errors.append(f"catalog sha {sha} != git HEAD {head}")

    known_issues = catalog.get("known_issues")
    if not isinstance(known_issues, list) or not any(isinstance(x, str) and x.strip() for x in known_issues):
        errors.append("catalog YAML must include a non-empty known_issues list")

    caps = catalog.get("capabilities") if isinstance(catalog.get("capabilities"), dict) else {}
    for key in ("provides_tools", "provides_hooks", "provides_middleware"):
        cat_vals = sorted(str(x) for x in (caps.get(key) or []))
        man_vals = sorted(str(x) for x in (manifest.get(key) or []))
        if cat_vals != man_vals:
            errors.append(f"capabilities.{key} mismatch: catalog={cat_vals} vs plugin.yaml={man_vals}")

    return errors


def _run_validate_plugin_dir(hermes_repo: Path, *, env_extra: dict[str, str], label: str) -> list[str]:
    py = _hermes_venv_python(hermes_repo)
    env = dict(os.environ)
    env.pop("HERMES_SWARM_ID", None)
    env.update(env_extra)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(hermes_repo), env.get("PYTHONPATH", "")) if p)
    code = (
        "import json, sys; from pathlib import Path; "
        "from hermes_cli.plugin_validate import validate_plugin_dir; "
        "r = validate_plugin_dir(Path(sys.argv[1])); "
        "print(json.dumps(r.to_dict()))"
    )
    print(f"+ validate_plugin_dir [{label}] ({BRIDGE_DIR})")
    proc = subprocess.run(
        [py, "-c", code, str(BRIDGE_DIR)],
        cwd=str(hermes_repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    if proc.returncode != 0:
        return [f"validate_plugin_dir [{label}] crashed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}"]
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return [f"validate_plugin_dir [{label}] produced no output"]
    try:
        report = json.loads(lines[-1])
    except ValueError as exc:
        return [f"validate_plugin_dir [{label}] returned invalid JSON: {exc}"]

    errs: list[str] = []
    if not report.get("ok"):
        failed = [c for c in (report.get("checks") or []) if not c.get("ok")]
        errs.append(f"validate_plugin_dir [{label}] failed checks: {failed}")
    warnings = list(report.get("warnings") or [])
    if warnings:
        errs.append(f"validate_plugin_dir [{label}] emitted warnings: {warnings}")
    iso = report.get("isolation") if isinstance(report.get("isolation"), dict) else {}
    if iso.get("verdict") != "host" or not iso.get("host_ready"):
        errs.append(f"validate_plugin_dir [{label}] isolation not host-ready: {iso}")
    return errs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare and strictly validate Hermes Marketplace catalog entry.")
    parser.add_argument("--sha", default="", help="40-character lowercase hex commit SHA to pin")
    parser.add_argument("--maintainer", default="", help="Maintainer GitHub handle to stamp")
    parser.add_argument("--out", default="", help="Output path for stamped YAML")
    parser.add_argument("--hermes-repo", default="", help="Path to local NousResearch/hermes-agent checkout")
    parser.add_argument("--check-only", action="store_true", help="Run all validators without writing files")
    parser.add_argument("--require-head", action="store_true", help="Fail if catalog sha does not equal git HEAD")
    parser.add_argument(
        "--allow-missing-hermes",
        action="store_true",
        help="Allow skipping hermes-agent validators when no local checkout exists (e.g. standalone CI)",
    )
    args = parser.parse_args(argv)

    catalog_path = DEFAULT_CATALOG_YAML
    if not catalog_path.is_file():
        print(f"ERROR: missing catalog template at {catalog_path}", file=sys.stderr)
        return 1

    text = catalog_path.read_text(encoding="utf-8")
    target_yaml = catalog_path

    if args.sha:
        sha = args.sha.strip().lower()
        if not SHA_RE.fullmatch(sha):
            print(f"ERROR: --sha must be 40 lowercase hex characters, got {args.sha!r}", file=sys.stderr)
            return 2
        text = re.sub(r'(?m)^sha:\s*"?[0-9a-f]{40}"?\s*$', f'sha: "{sha}"', text)
        text = re.sub(
            r'(?m)^(docs_url:\s*https://github\.com/[^/]+/[^/]+/blob/)[0-9a-f]{40}(/.*)$',
            rf"\g<1>{sha}\g<2>",
            text,
        )

    if args.maintainer:
        maint = args.maintainer.strip()
        text = re.sub(r"(?m)^maintainer:\s*.+$", f"maintainer: {maint}", text)

    if args.out and not args.check_only:
        out_path = Path(args.out).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        target_yaml = out_path
        print(f"Wrote stamped catalog entry -> {out_path}")
    elif (args.sha or args.maintainer) and not args.check_only:
        catalog_path.write_text(text, encoding="utf-8")
        print(f"Updated catalog entry -> {catalog_path}")

    parity_errors = check_metadata_parity(MANIFEST_YAML, target_yaml, require_head=args.require_head)
    if parity_errors:
        for msg in parity_errors:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1
    print("OK: plugin.yaml <-> catalog metadata parity verified")

    hermes_repo = _find_hermes_repo(args.hermes_repo or None)
    if hermes_repo is None:
        if args.allow_missing_hermes:
            print("WARN: no local hermes-agent checkout found; skipped upstream validators (--allow-missing-hermes)")
            return 0
        print("ERROR: local hermes-agent checkout not found (fail-closed; pass --hermes-repo or --allow-missing-hermes)", file=sys.stderr)
        return 1

    val_errors = _run_validate_plugin_dir(hermes_repo, env_extra={}, label="clean-env")
    val_errors.extend(_run_validate_plugin_dir(hermes_repo, env_extra={"HERMES_SWARM_ID": "probe"}, label="HERMES_SWARM_ID=probe"))
    if val_errors:
        for msg in val_errors:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1
    print("OK: validate_plugin_dir passed under clean-env AND HERMES_SWARM_ID=probe (0 errors, 0 warnings, isolation=host)")

    py = _hermes_venv_python(hermes_repo)
    scanner = hermes_repo / "scripts" / "scan_plugin_payloads.py"
    if not scanner.is_file():
        print(f"ERROR: missing upstream scanner {scanner}", file=sys.stderr)
        return 1
    rc = _run([py, str(scanner), str(BRIDGE_DIR)])
    if rc != 0:
        return rc

    cat_validator = hermes_repo / "scripts" / "validate_plugin_catalog.py"
    if not cat_validator.is_file():
        print(f"ERROR: missing upstream catalog validator {cat_validator}", file=sys.stderr)
        return 1
    rc = _run([py, str(cat_validator), str(target_yaml)])
    if rc != 0:
        return rc

    print("ALL HERMES MARKETPLACE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
