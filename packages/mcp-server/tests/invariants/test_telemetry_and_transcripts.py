"""Invariant tests for O(1) transcript tailing, idle-sleep TPS, disjoint token math, decode/mean TPS, and redaction."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from _helpers import isolated_env

import catalog as catalog_mod
import http_server
import telemetry
import transcripts
import workers


class TelemetryAndTranscriptsInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-inv-tel-")
        self.tmp_root = Path(self._tmp.name)

    def tearDown(self) -> None:
        transcripts.close_pooled_state_dbs()
        self._tmp.cleanup()

    def test_o1_transcript_tailer_idle_sleep_tps_inplace_running_done_and_subagents(self) -> None:
        child_cid = "c1000001-1111-4111-8111-111111111111"
        tfile = self.tmp_root / "transcript_full.jsonl"

        steps = [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-28T00:00:00Z", "content": "Go"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T00:00:02Z",
                "model": "gemini-test",
                "input_tokens": 500,
                "cache_read_tokens": 1000,
                "output_tokens": 100,
                "content": "Spawning specialist",
                "tool_calls": [
                    {
                        "id": "tc-1",
                        "name": "invoke_subagent",
                        "args": {"TypeName": "self", "Role": "Systems Architect", "Model": "pro", "Prompt": "Audit"},
                    }
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-11-28T00:00:03Z",
                "content": json.dumps({"conversationId": child_cid}),
            },
            # 10-minute idle sleep before USER_INPUT must NOT inflate llmActiveMs
            {"step_index": 3, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-28T00:10:03Z", "content": "Resume"},
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T00:10:05Z",
                "model": "gemini-test",
                "input_tokens": 200,
                "cache_read_tokens": 1500,
                "output_tokens": 100,
                "content": "Step 2",
            },
            # 5-minute idle gap before SYSTEM_MESSAGE and ERROR_MESSAGE must ALSO reset prev_ready_ms
            {"step_index": 5, "type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": "2026-11-28T00:15:05Z", "content": "Sys note"},
            {"step_index": 6, "type": "ERROR_MESSAGE", "status": "DONE", "created_at": "2026-11-28T00:20:05Z", "error": "Transient retry"},
            {
                "step_index": 7,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-28T00:20:07Z",
                "model": "gemini-test",
                "input_tokens": 100,
                "cache_read_tokens": 1600,
                "output_tokens": 100,
                "content": "Step 3",
            },
        ]
        tfile.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

        p1 = transcripts._parse_antigravity_transcript(tfile)
        self.assertEqual(p1["llmActiveMs"], 6_000)  # 2s + 2s + 2s (idle gaps excluded!)
        self.assertAlmostEqual(p1["tps"], 50.0)      # 300 out / 6s == 50.0 t/s
        self.assertEqual(len(p1["childSubagents"]), 1)
        self.assertEqual(p1["childSubagents"][0]["conversationId"], child_cid)
        self.assertEqual(p1["childSubagents"][0]["role"], "architect")

        pkey = transcripts._norm_path_key(tfile)
        offset_after_p1 = transcripts._TAIL_STATES[pkey].committed_offset
        self.assertGreater(offset_after_p1, 0)

        # Append a RUNNING step -> liveActive=True while committed_offset stays pinned before RUNNING
        running_step = {
            "step_index": 8,
            "type": "PLANNER_RESPONSE",
            "status": "RUNNING",
            "created_at": "2026-11-28T00:20:08Z",
            "model": "gemini-test",
            "content": "Thinking live...",
        }
        tfile.write_text("\n".join(json.dumps(s) for s in [*steps, running_step]) + "\n", encoding="utf-8")
        p_run = transcripts._parse_antigravity_transcript(tfile)
        self.assertTrue(p_run["liveActive"])
        self.assertEqual(transcripts._TAIL_STATES[pkey].committed_offset, offset_after_p1)

        # Replace RUNNING in-place with DONE + append manage_subagents(kill) -> boundary sig stays valid, offset advances
        done_step = {
            "step_index": 8,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-28T00:20:09Z",
            "model": "gemini-test",
            "input_tokens": 50,
            "cache_read_tokens": 1700,
            "output_tokens": 100,
            "content": "Closing subagent",
            "tool_calls": [
                {"id": "tc-2", "name": "manage_subagents", "args": {"Action": "kill", "ConversationIds": [child_cid]}},
            ],
        }
        kill_res_step = {
            "step_index": 9,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-11-28T00:20:10Z",
            "content": "killed",
        }
        tfile.write_text("\n".join(json.dumps(s) for s in [*steps, done_step, kill_res_step]) + "\n", encoding="utf-8")
        p_done = transcripts._parse_antigravity_transcript(tfile)
        self.assertFalse(p_done["liveActive"])
        self.assertEqual(p_done["tokens"]["output"], 400)
        self.assertGreater(transcripts._TAIL_STATES[pkey].committed_offset, offset_after_p1)
        self.assertTrue(p_done["childSubagents"][0]["killed"])

        # Coordinator state reconciliation: stale RUNNING transitions to waiting while fresh RUNNING stays working
        now_ms = 1_800_000_000_000
        st_fresh, _ = transcripts.reconcile_coordinator_state(
            "working", coord_stats={"liveActive": True, "lastStatus": "RUNNING", "mtimeMs": now_ms - 5_000}, now_ms=now_ms,
        )
        st_stale, _ = transcripts.reconcile_coordinator_state(
            "working", coord_stats={"liveActive": True, "lastStatus": "RUNNING", "mtimeMs": now_ms - 200_000}, now_ms=now_ms,
        )
        self.assertEqual(st_fresh, "working")
        self.assertEqual(st_stale, "waiting")

    def test_disjoint_token_math_no_double_deduction_and_cache_hit_rate_with_cache_write(self) -> None:
        # 1) Disjoint `input` / `pureInput` MUST NEVER subtract `cacheRead` (eliminates 50% double-deduction cliff)
        raw_disjoint = {"input": 100_000, "cacheRead": 95_000, "cacheWrite": 5_000, "output": 500, "contextUsed": 200_000}
        n1 = telemetry.normalize_tokens_dict(raw_disjoint, context_limit=1_000_000)
        self.assertEqual(n1["pureInput"], 100_000)
        self.assertEqual(n1["cachedInput"], 95_000)
        self.assertEqual(n1["cacheWrite"], 5_000)
        self.assertEqual(n1["output"], 500)
        self.assertEqual(n1["total"], 200_500)
        self.assertEqual(n1["new"], 100_500)
        # cacheHitRate includes cacheWrite in denominator: 95_000 / (100_000 + 95_000 + 5_000) == 0.475
        self.assertAlmostEqual(n1["cacheHitRate"], 0.475)
        self.assertAlmostEqual(n1["contextPct"], 20.0)

        # Idempotent on repeated normalization
        n2 = telemetry.normalize_tokens_dict(n1, context_limit=1_000_000)
        self.assertEqual(n2, n1)

        # 2) OpenAI inclusive `prompt_tokens` deducts cacheRead + cacheWrite exactly once
        n_oai = telemetry.normalize_tokens_dict(
            {"prompt_tokens": 100_000, "cacheRead": 80_000, "cacheWrite": 5_000, "output": 1_000},
            context_limit=200_000,
        )
        self.assertEqual(n_oai["pureInput"], 15_000)
        self.assertEqual(n_oai["total"], 101_000)
        self.assertAlmostEqual(n_oai["cacheHitRate"], 0.8)

        # 3) Explicit helper check for compute_cache_hit_rate with cacheWrite
        self.assertAlmostEqual(telemetry.compute_cache_hit_rate(1_000, 8_000, 1_000), 0.8)
        self.assertEqual(telemetry.compute_cache_hit_rate(1_000, 0, 500), 0.0)

    def test_per_turn_decode_tps_vs_cumulative_mean_tps_and_rolling_buffer(self) -> None:
        # O(1) rolling preview stays bounded at 280 chars
        buf = telemetry.LiveStreamBuffer()
        for i in range(1_000):
            buf.append_transcript(f"tok{i:04d}-")
        self.assertEqual(len(buf.tail_preview), 280)
        self.assertTrue(buf.tail_preview.endswith("tok0999-"))

        # Turn 1: 2.0s TTFT + 1.0s decode + 5.0s tool call (excluded!) + 1.0s decode -> 2.0s decode for 100 tokens = 50.0 t/s
        tr1 = telemetry.TurnTelemetryTracker(started_mono=100.0)
        tr1.on_token_delta(40, now_m=102.0)
        tr1.on_tool_start(now_m=103.0)
        tr1.on_tool_end(now_m=108.0)
        tr1.on_token_delta(40, now_m=108.0)
        tr1.on_turn_end(now_m=109.0)
        m1 = tr1.compute_metrics(session_output_tokens=100, now_m=109.0)
        self.assertEqual(m1["turnTtftMs"], 2000)
        self.assertEqual(m1["turnDecodeMs"], 2000)
        self.assertAlmostEqual(m1["tps"], 50.0)
        self.assertAlmostEqual(m1["meanTps"], 50.0)

        # Turn 2: 50 new output tokens in 0.5s decode -> per-turn TPS = 100.0, cumulative mean TPS = 150 / 2.5s = 60.0
        tr2 = telemetry.TurnTelemetryTracker(prior_output_tokens=100, prior_decode_ms=2000, started_mono=200.0)
        tr2.on_token_delta(40, now_m=201.0)
        tr2.on_turn_end(now_m=201.5)
        m2 = tr2.compute_metrics(session_output_tokens=150, now_m=201.5)
        self.assertEqual(m2["turnOutputTokens"], 50)
        self.assertEqual(m2["sessionDecodeMs"], 2500)
        self.assertAlmostEqual(m2["tps"], 100.0)
        self.assertAlmostEqual(m2["meanTps"], 60.0)

    def test_tier3_subagent_propagation_and_secret_redaction(self) -> None:
        # Tier-3 subagent cache/context propagation
        sub = telemetry.normalize_subagent_record(
            {
                "id": "sub-leaf-1",
                "tokens": {"pureInput": 100, "cacheRead": 900, "cacheWrite": 50, "output": 20, "contextUsed": 1050},
            },
            context_limit=10_500,
            included_in_parent=False,
        )
        self.assertEqual(
            (sub["cacheRead"], sub["cacheWrite"], sub["contextUsed"], sub["contextLimit"], sub["contextPct"], sub["includedInParent"]),
            (900, 50, 1050, 10_500, 10.0, False),
        )
        self.assertAlmostEqual(sub["tokens"]["cacheHitRate"], round(900 / 1050, 4))

        # Secret redaction in sanitize_tool_input and format_tool_preview
        san = telemetry.sanitize_tool_input({
            "cmd": "curl -H 'Authorization: Bearer topsecretvalue987654' http://127.0.0.1",
            "cap_token": "cap_v1.abcdef1234567890",
            "nested": {"api_key": "k-secret-999", "password": "pw", "safe": "ok"},
        })
        self.assertEqual(san["cap_token"], "[REDACTED]")
        self.assertEqual(san["nested"]["api_key"], "[REDACTED]")
        self.assertEqual(san["nested"]["password"], "[REDACTED]")
        self.assertEqual(san["nested"]["safe"], "ok")
        self.assertIn("[REDACTED]", san["cmd"])
        self.assertNotIn("topsecretvalue987654", san["cmd"])

        prev = telemetry.format_tool_preview("bash", {"cmd": "echo cap_v1.sensitivepayload12345"})
        self.assertIn("[REDACTED]", prev)
        self.assertNotIn("sensitivepayload12345", prev)

        # Catalog discovery also redacts API keys in custom_providers config.yaml
        fake_hermes = self.tmp_root / "fake_hermes"
        fake_hermes.mkdir(parents=True, exist_ok=True)
        secret_val = "sk-ant-" + "z" * 28
        (fake_hermes / "config.yaml").write_text(
            f"custom_providers:\n  - name: local\n    base_url: http://127.0.0.1:8000\n    api_key: {secret_val}\n",
            encoding="utf-8",
        )
        with isolated_env({"HERMES_HOME": str(fake_hermes)}):
            cat = asyncio.run(catalog_mod.discover_hermes_catalog(query_cli=False))
        dumped = json.dumps(cat)
        self.assertNotIn(secret_val, dumped)

    def test_monotonic_reconcile_whole_swarm_telemetry_and_win_launcher_import(self) -> None:
        # 1) _reconcile_turn_tokens never drops cacheRead when result event reports cacheRead=0
        reconciled = workers._reconcile_turn_tokens(
            {"input": 400_000, "output": 50_000, "cacheRead": 0, "total": 450_000},
            {"pureInput": 400_000, "cachedInput": 12_000_000, "output": 50_000},
            prior_tokens={"pureInput": 100_000, "cachedInput": 12_200_000, "output": 20_000},
            ctx_limit=1_000_000,
        )
        self.assertEqual(reconciled["pureInput"], 400_000)
        self.assertEqual(reconciled["cachedInput"], 12_200_000)
        self.assertEqual(reconciled["output"], 50_000)
        self.assertEqual(reconciled["totalProcessed"], 12_650_000)

        # 2) Worker completing Task 1, starting Task 2 (new hsid), resuming Task 3 (same hsid), or being removed
        t1 = {
            "taskId": "task-1",
            "workerName": "impl-a",
            "hermesSessionId": "hsid-1",
            "steps": 5,
            "toolCalls": 4,
            "elapsedMs": 10_000,
            "llmActiveMs": 5_000,
            "tokens": telemetry.normalize_tokens_dict({"pureInput": 400_000, "cachedInput": 12_000_000, "output": 50_000}),
        }
        t2_new = {
            "taskId": "task-2",
            "workerName": "impl-a",
            "hermesSessionId": "hsid-2",
            "steps": 2,
            "toolCalls": 1,
            "elapsedMs": 2_000,
            "llmActiveMs": 1_000,
            "tokens": telemetry.normalize_tokens_dict({"pureInput": 5_000, "cachedInput": 5_000, "output": 500}),
        }
        t3_resumed = {
            "taskId": "task-3",
            "workerName": "impl-a",
            "hermesSessionId": "hsid-2",
            "steps": 8,
            "toolCalls": 7,
            "elapsedMs": 12_000,
            "llmActiveMs": 6_000,
            "tokens": telemetry.normalize_tokens_dict({"pureInput": 8_000, "cachedInput": 15_000_000, "output": 1_000}),
        }

        m_after_t1 = {
            "name": "impl-a",
            "role": "worker",
            "status": "waiting",
            "killed": False,
            "steps": 5,
            "toolCalls": 4,
            "tokens": http_server._aggregate_tasks_tokens([t1]),
            "subagents": [],
        }
        r1 = http_server.compute_swarm_telemetry([m_after_t1], task_rows=[t1])
        self.assertEqual(r1["totalProcessedTokens"], 12_450_000)

        # New session hsid-2 adds on top of hsid-1 (never resets to 10_500)
        m_after_t2 = {**m_after_t1, "status": "working", "tokens": http_server._aggregate_tasks_tokens([t2_new, t1])}
        r2 = http_server.compute_swarm_telemetry([m_after_t2], task_rows=[t2_new, t1])
        self.assertEqual(r2["totalProcessedTokens"], 12_460_500)

        # Resumed hsid-2 takes max() per session (15_009_000) + hsid-1 (12_450_000) == 27_459_000
        m_after_t3 = {**m_after_t1, "status": "waiting", "tokens": http_server._aggregate_tasks_tokens([t3_resumed, t2_new, t1])}
        r3 = http_server.compute_swarm_telemetry([m_after_t3], task_rows=[t3_resumed, t2_new, t1])
        self.assertEqual(r3["totalProcessedTokens"], 27_459_000)

        # Member removed from members_out while tasks exist still preserves totalProcessedTokens
        r_orphan = http_server.compute_swarm_telemetry([], task_rows=[t3_resumed, t2_new, t1])
        self.assertEqual(r_orphan["totalProcessedTokens"], 27_459_000)

        # 3) win_launcher.py imports cleanly in isolated mode (-I) from a foreign CWD
        wl_path = Path(workers.__file__).resolve().with_name("win_launcher.py")
        probe_code = (
            "import importlib.util, pathlib; "
            f"p = pathlib.Path(r'{wl_path}'); "
            "s = importlib.util.spec_from_file_location('wl_probe', p); "
            "m = importlib.util.module_from_spec(s); "
            "s.loader.exec_module(m); "
            "print('WIN_LAUNCHER_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", probe_code],
            cwd=str(self.tmp_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
        self.assertIn("WIN_LAUNCHER_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
