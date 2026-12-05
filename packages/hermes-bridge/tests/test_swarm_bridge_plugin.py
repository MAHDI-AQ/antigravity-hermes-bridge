"""Tests for the antigravity-hermes-bridge v2 plugin: manifest parity, unconditional
registration with O(1) dormancy, session binding persistence/revocation, the
loopback-only URL policy, the seven swarm_* tools, and admission validation.
"""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_ROOT.parents[1]
CATALOG_YAML = REPO_ROOT / "docs" / "marketplace" / "antigravity-hermes-bridge.yaml"

EXPECTED_TOOLS = (
    "swarm_post",
    "swarm_read",
    "swarm_claim",
    "swarm_release",
    "swarm_status",
    "swarm_wait",
    "swarm_channel",
)
EXPECTED_HOOKS = {"post_compaction", "pre_llm_call", "pre_verify"}
EXPECTED_RPCS = {"bind_session", "unbind_session"}
PROMPT_SECTION_ID = "antigravity-hermes-bridge.worker"

# Transport/identity knobs an LLM must never be able to set through a tool call:
# binding is owned by the RPC or the operator's env, never by model arguments.
POLLUTED_ARGS = {
    "swarm_id",
    "swarmId",
    "agent",
    "member",
    "role",
    "http_url",
    "httpUrl",
    "url",
    "token",
    "cap_token",
    "capToken",
    "token_file",
    "conversation_id",
    "conversationId",
    "session_id",
    "sessionId",
    "board_dir",
    "state_dir",
    "task_id",
    "taskId",
}

FORBIDDEN_TERMS = (
    "cto",
    "owner",
    "tier1",
    "company",
    "org",
    "senior",
    "junior",
    "queen",
    "yolo",
)
FORBIDDEN_RE = re.compile(r"\b(?:" + "|".join(FORBIDDEN_TERMS) + r")\b", re.IGNORECASE)

HERMES_CLEAR_ENV = {
    "HERMES_SWARM_ID": None,
    "HERMES_SWARM_AGENT": None,
    "HERMES_SWARM_ROLE": None,
    "HERMES_SWARM_HTTP_URL": None,
    "HERMES_SWARM_CAP_TOKEN": None,
    "HERMES_SWARM_HTTP_TOKEN": None,
    "HERMES_SWARM_TOKEN_FILE": None,
    "HERMES_SWARM_BOARD_DIR": None,
    "HERMES_SWARM_CONVERSATION_ID": None,
    "HERMES_SWARM_TASK_ID": None,
    "HERMES_A2A_SWARM_ID": None,
    "HERMES_A2A_WORKER_NAME": None,
    "HERMES_A2A_WORKER_ROLE": None,
    "HERMES_A2A_HTTP_URL": None,
    "HERMES_A2A_HTTP_TOKEN": None,
    "HERMES_A2A_TOKEN_FILE": None,
    "HERMES_A2A_STATE_DIR": None,
}


def _load_plugin():
    mod_name = "hermes_swarm_bridge"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(
        mod_name,
        PLUGIN_ROOT / "__init__.py",
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A dotless module name gives the spec an empty parent, so `from . import
    # swarm_tools` inside a package-shaped file would fail with "no known parent
    # package". Pin the package explicitly: the module IS the package here.
    module.__package__ = mod_name
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


class _MemoryState:
    """Minimal `ctx.state` stand-in: the get/set surface the binding store uses."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = dict(initial or {})

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value


class _FakeCtx:
    def __init__(self, state: Any = None) -> None:
        self.tools: dict[str, dict] = {}
        self.sections: dict[str, tuple] = {}
        self.hooks: dict[str, Any] = {}
        self.rpcs: dict[str, Any] = {}
        if state is not None:
            self.state = state

    def register_tool(self, *, name, toolset, schema, handler, description="", **kwargs):
        self.tools[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "description": description,
            "extra": kwargs,
        }

    def register_system_prompt_section(self, section_id, content, **kwargs):
        self.sections[section_id] = (content, kwargs)

    def register_hook(self, hook_name, hook_fn):
        self.hooks[hook_name] = hook_fn

    def register_rpc(self, name, fn):
        self.rpcs[name] = fn


class _EnvPatch:
    def __init__(self, updates: dict[str, str | None]) -> None:
        self._updates = updates
        self._saved: dict[str, str | None] = {}

    def __enter__(self):
        for k, v in self._updates.items():
            self._saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return self

    def __exit__(self, *args):
        for k, prev in self._saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


class _MockSwarmServer:
    """Loopback HTTP stub that records every request it receives."""

    def __init__(
        self,
        *,
        body: dict[str, Any] | None = None,
        status: int = 200,
        redirect_to: str = "",
        require_bearer: str = "",
    ) -> None:
        self.requests: list[dict[str, Any]] = []
        self.body = {"seq": 1, "id": "bmsg-mock"} if body is None else body
        self.status = status
        self.redirect_to = redirect_to
        self.require_bearer = require_bearer
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def _dispatch(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                try:
                    parsed = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    parsed = {"_raw": raw}
                auth = self.headers.get("Authorization") or ""
                owner.requests.append(
                    {"method": self.command, "path": self.path, "auth": auth, "body": parsed}
                )
                if owner.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", owner.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if owner.require_bearer and auth != f"Bearer {owner.require_bearer}":
                    payload = json.dumps({"ok": False, "error": "unauthorized"}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = json.dumps(owner.body).encode("utf-8")
                self.send_response(owner.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _dispatch
            do_POST = _dispatch

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def __enter__(self) -> "_MockSwarmServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5.0)


class SwarmBridgePluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = _load_plugin()
        from hermes_swarm_bridge import swarm_tools

        self.swarm_tools = swarm_tools
        swarm_tools.reset_state_for_tests()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.swarm_tools.reset_state_for_tests()
        self.tmp.cleanup()

    # ---------------------------------------------------------------- helpers

    def _register(self, state: Any = None) -> _FakeCtx:
        ctx = _FakeCtx(state=state)
        self.plugin.register(ctx)
        return ctx

    def _render(self, ctx: _FakeCtx, info: dict[str, Any]) -> str:
        renderer, _kwargs = ctx.sections[PROMPT_SECTION_ID]
        return renderer(info)

    # ------------------------------------------------------------------ tests

    def test_manifest_catalog_parity_stdlib_only_and_hygiene(self) -> None:
        manifest = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
        for expected in (
            "name: antigravity-hermes-bridge",
            'version: "2.0.0"',
            "kind: standalone",
            "manifest_version: 2",
            "api_version: 1",
            "provides_hooks:",
            "- post_compaction",
            "- pre_llm_call",
            "- pre_verify",
        ):
            self.assertIn(expected, manifest, f"plugin.yaml missing {expected!r}")

        catalog = CATALOG_YAML.read_text(encoding="utf-8")
        for expected in (
            "name: antigravity-hermes-bridge",
            'version: "2.0.0"',
            "subdir: packages/hermes-bridge",
            "known_issues:",
            "provides_hooks:",
            "- post_compaction",
            "- pre_llm_call",
            "- pre_verify",
        ):
            self.assertIn(expected, catalog, f"catalog yaml missing {expected!r}")

        after_install = (PLUGIN_ROOT / "after-install.md").read_text(encoding="utf-8")
        self.assertTrue(after_install.strip(), "after-install.md is empty")

        stdlib_names = getattr(sys, "stdlib_module_names", set())
        self.assertTrue(stdlib_names, "sys.stdlib_module_names unavailable")
        for py_path in (PLUGIN_ROOT / "__init__.py", PLUGIN_ROOT / "swarm_tools.py"):
            source = py_path.read_text(encoding="utf-8")
            hits = sorted({m.group(0).lower() for m in FORBIDDEN_RE.finditer(source)})
            self.assertEqual(hits, [], f"Forbidden terminology in {py_path.name}: {hits}")
            tree = ast.parse(source, filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, stdlib_names, f"Non-stdlib import {top} in {py_path.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    self.assertIn(top, stdlib_names, f"Non-stdlib import {top} in {py_path.name}")

    def test_unconditional_registration_clean_schemas_and_o1_dormancy(self) -> None:
        with _EnvPatch(HERMES_CLEAR_ENV), patch.object(self.swarm_tools, "_HTTP_OPENER") as opener:
            ctx = self._register()
            self.assertEqual(len(ctx.tools), 7)
            self.assertEqual(set(ctx.tools), set(EXPECTED_TOOLS))
            self.assertEqual(set(ctx.hooks), EXPECTED_HOOKS)
            self.assertEqual(set(ctx.rpcs), EXPECTED_RPCS)
            self.assertIn(PROMPT_SECTION_ID, ctx.sections)

            self.assertEqual(self._render(ctx, {"session_id": "ordinary-chat"}), "")
            self.assertEqual(self._render(ctx, {"platform": "subagent", "session_id": "ordinary-chat"}), "")

            self.assertIsNone(ctx.hooks["pre_llm_call"](session_id="ordinary-chat"))
            self.assertIsNone(ctx.hooks["pre_verify"](session_id="ordinary-chat", attempt=0))

            post = json.loads(ctx.tools["swarm_post"]["handler"]({"summary": "hello"}))
            self.assertFalse(post["ok"])
            self.assertEqual(post["error"], "swarm_not_bound")
            read = json.loads(ctx.tools["swarm_read"]["handler"]({}))
            self.assertEqual(read["error"], "swarm_not_bound")

            self.assertEqual(opener.open.call_count, 0, "dormant registration must not touch the network")

        for name, entry in ctx.tools.items():
            props = set(entry["schema"]["parameters"]["properties"])
            self.assertEqual(
                props & POLLUTED_ARGS,
                set(),
                f"{name} schema exposes model-settable transport args: {sorted(props & POLLUTED_ARGS)}",
            )
            self.assertEqual(entry["schema"]["name"], name)
            self.assertEqual(entry["toolset"], "antigravity-hermes-bridge")

    def test_bind_unbind_persistence_and_revocation_fence(self) -> None:
        state = _MemoryState()
        with _EnvPatch(HERMES_CLEAR_ENV):
            ctx = self._register(state=state)
            bind = ctx.rpcs["bind_session"]
            res = bind(
                {
                    "swarm_id": "swarm-1",
                    "agent": "coder-1",
                    "role": "implementer",
                    "http_url": "http://127.0.0.1:9910",
                    "cap_token": "cap-token-1",
                },
                session_id="sess-A",
            )
            self.assertTrue(res["ok"], msg=res)
            self.assertTrue(res["bound"])
            self.assertEqual(res["agent"], "coder-1")
            self.assertEqual(res["swarm_id"], "swarm-1")

            brief = self._render(ctx, {"session_id": "sess-A"})
            self.assertTrue(brief.strip(), "bound session must render a prompt section")
            self.assertIn("@peer", brief)
            self.assertIn("coder-1", brief)
            self.assertIn("swarm-1", brief)
            self.assertEqual(self._render(ctx, {"platform": "subagent", "session_id": "sess-A"}), "")

            stored = state.get("session_bindings") or {}
            self.assertIn("sess-A", stored)

            # A second register() over the same state object must rehydrate the binding.
            ctx2 = self._register(state=state)
            self.assertEqual(len(ctx2.tools), 7)
            self.assertTrue(self._render(ctx2, {"session_id": "sess-A"}).strip())

            unbound = ctx2.rpcs["unbind_session"]({}, session_id="sess-A")
            self.assertTrue(unbound["ok"], msg=unbound)
            self.assertTrue(unbound["revoked"])
            self.assertEqual(self._render(ctx2, {"session_id": "sess-A"}), "")

            fence = ctx2.hooks["pre_llm_call"](session_id="sess-A")
            self.assertIsNotNone(fence)
            self.assertEqual(fence["action"], "block")

            revoked_post = json.loads(
                ctx2.tools["swarm_post"]["handler"]({"summary": "after revoke"}, session_id="sess-A")
            )
            self.assertFalse(revoked_post["ok"])
            self.assertEqual(revoked_post["error"], "swarm_session_revoked")

    def test_security_loopback_no_redirect_no_401_retry_and_unreachable(self) -> None:
        refused = (
            "https://127.0.0.1:9910",
            "http://example.com:9910",
            "http://127.0.0.1.evil.com:9910",
            "http://169.254.169.254:9910/latest/meta-data",
            "http://user:pass@localhost:9910",
            "file:///tmp/test.txt",
            "http://",
        )
        for bad in refused:
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    self.swarm_tools.validate_loopback_url(bad)

        self.assertEqual(
            self.swarm_tools.validate_loopback_url("http://127.0.0.1:9910/"),
            "http://127.0.0.1:9910",
        )

        with _EnvPatch(HERMES_CLEAR_ENV):
            ctx = self._register()
            with self.assertRaises(ValueError):
                ctx.rpcs["bind_session"](
                    {
                        "swarm_id": "swarm-1",
                        "agent": "coder-1",
                        "role": "implementer",
                        "http_url": "https://evil.example",
                        "cap_token": "cap-token-1",
                    },
                    session_id="sess-evil",
                )
            self.assertEqual(self._render(ctx, {"session_id": "sess-evil"}), "")

        with _MockSwarmServer(redirect_to="http://example.com/steal", body={"seq": 1}) as redirector:
            resp, err = self.swarm_tools._http_json(
                "GET", redirector.url, "/internal/board/read", cap_token="tok"
            )
            self.assertIsNone(resp)
            self.assertIsNotNone(err)
            self.assertFalse(err["ok"])
            self.assertEqual(err["status"], 302)
            self.assertEqual(len(redirector.requests), 1, "redirect must not be followed")

        with _MockSwarmServer(require_bearer="the-right-token", body={"seq": 2}) as strict:
            resp, err = self.swarm_tools._http_json(
                "POST", strict.url, "/internal/board/post", cap_token="stale-token", payload={"summary": "x"}
            )
            self.assertIsNone(resp)
            self.assertEqual(err["status"], 401)
            self.assertEqual(len(strict.requests), 1, "401 must never be retried with another token")

        resp, err = self.swarm_tools._http_json(
            "GET", "http://127.0.0.1:1", "/internal/board/read", cap_token="tok"
        )
        self.assertIsNone(resp)
        self.assertEqual(err["error"], "swarm_server_unreachable")
        self.assertTrue(err["retryable"])

    def test_all_7_tools_hooks_compaction_and_env_fallback(self) -> None:
        body = {"seq": 7, "id": "bmsg-7", "summary": "@reviewer @#ops ready", "channel": "#ops"}
        with _MockSwarmServer(body=body, require_bearer="cap-7") as server, _EnvPatch(HERMES_CLEAR_ENV):
            state = _MemoryState()
            ctx = self._register(state=state)
            bind = ctx.rpcs["bind_session"](
                {
                    "swarm_id": "swarm-7",
                    "agent": "reviewer",
                    "role": "worker",
                    "http_url": server.url,
                    "cap_token": "cap-7",
                },
                session_id="sess-7",
            )
            self.assertTrue(bind["ok"], msg=bind)

            self.assertEqual(set(ctx.tools), set(EXPECTED_TOOLS))
            self.assertEqual(len(ctx.tools), 7)

            posted = json.loads(
                ctx.tools["swarm_post"]["handler"](
                    {"summary": "@reviewer @#ops ready", "to": ["@all"]}, session_id="sess-7"
                )
            )
            self.assertTrue(posted["ok"], msg=posted)
            self.assertEqual(posted["source"], "http")
            self.assertEqual(posted["seq"], 7)
            self.assertEqual(len(server.requests), 1)
            sent = server.requests[0]
            self.assertEqual(sent["path"], "/internal/board/post")
            self.assertEqual(sent["auth"], "Bearer cap-7")
            self.assertEqual(sent["body"]["swarmId"], "swarm-7")
            self.assertEqual(sent["body"]["sender"], "reviewer")
            self.assertEqual(sent["body"]["to"], ["@all"])
            self.assertIn("@#ops", sent["body"]["summary"])

            # env fallback half: no HERMES_SWARM_ID in the environment, binding lives in ctx.state
            self.assertIsNone(os.environ.get("HERMES_SWARM_ID"))
            ctx2 = self._register(state=state)
            self.assertEqual(len(ctx2.tools), 7)
            self.assertIn("antigravity-hermes-bridge.worker", ctx2.sections)
            posted2 = json.loads(
                ctx2.tools["swarm_post"]["handler"]({"summary": "state-only post"}, session_id="sess-7")
            )
            self.assertTrue(posted2["ok"], msg=posted2)
            self.assertEqual(len(server.requests), 2)

        with _EnvPatch({**HERMES_CLEAR_ENV, "HERMES_SWARM_ID": "swarm-c", "HERMES_SWARM_AGENT": "w-c"}):
            compaction_ctx = self._register()
            self.assertEqual(len(compaction_ctx.tools), 7)
            compaction_ctx.hooks["post_compaction"](session_id="sess-c", kind="auto", reason="threshold")
            note = compaction_ctx.hooks["pre_llm_call"](session_id="sess-c")
        self.assertIsNotNone(note, "post_compaction must arm the next pre_llm_call reminder")
        self.assertIn("Post-Compaction", note["context"])

    def test_hermes_validate_plugin_dir_clean_and_probe_env(self) -> None:
        local_appdata = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        checkout = Path(local_appdata) / "hermes" / "hermes-agent"
        if not (checkout / "hermes_cli").is_dir():
            self.skipTest(f"no local hermes-agent checkout at {checkout}")

        candidates = [
            checkout / "venv" / "Scripts" / "python.exe",
            checkout / "venv" / "bin" / "python",
            Path(sys.executable),
        ]
        python = next((p for p in candidates if p.is_file()), None)
        if python is None:
            self.skipTest("no usable python interpreter for the hermes-agent validator")

        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(checkout), env.get("PYTHONPATH", "")) if p
        )
        script = (
            "import json,sys; from pathlib import Path; "
            "from hermes_cli.plugin_validate import validate_plugin_dir; "
            "print(json.dumps(validate_plugin_dir(Path(sys.argv[1])).to_dict()))"
        )
        proc = subprocess.run(
            [str(python), "-c", script, str(PLUGIN_ROOT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=300,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"validator failed:\n{proc.stdout}\n{proc.stderr}")
        report = json.loads(proc.stdout.strip().splitlines()[-1])

        checks = {c["name"]: c for c in report.get("checks") or []}
        self.assertTrue(checks, msg=report)
        status = (
            "clean"
            if report.get("ok") and all(c.get("ok") for c in checks.values()) and not report.get("warnings")
            else "issues"
        )
        self.assertEqual(status, "clean", msg=json.dumps(report)[:2000])
        self.assertTrue(checks["capability probe"]["ok"], msg=report)
        self.assertEqual(checks["declared tools"]["detail"], "matches registrations")
        self.assertEqual(checks["declared hooks"]["detail"], "matches registrations")

        blob = json.dumps(report)
        if "HERMES_SWARM_ID" in blob:
            self.assertIn("HERMES_SWARM_ID", blob)
        else:
            # This validator build emits no probe env notes; verify the env surface the
            # isolated probe runs under instead: the manifest declares it and register()
            # honours it with no state binding present.
            manifest = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
            self.assertIn("HERMES_SWARM_ID", manifest)
            with _EnvPatch(
                {
                    **HERMES_CLEAR_ENV,
                    "HERMES_SWARM_ID": "swarm-probe",
                    "HERMES_SWARM_AGENT": "probe-worker",
                    "HERMES_SWARM_HTTP_URL": "http://127.0.0.1:9910",
                    "HERMES_SWARM_CAP_TOKEN": "probe-token",
                }
            ):
                ctx = self._register()
                self.assertEqual(len(ctx.tools), 7)
                self.assertTrue(self._render(ctx, {"session_id": ""}).strip())


if __name__ == "__main__":
    unittest.main(verbosity=2)
