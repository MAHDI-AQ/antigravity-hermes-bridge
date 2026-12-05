"""Modular SwarmRuntime & SwarmManager facade over direct `hermes-gateway-v1` WS, SQLite WAL, and O(1) telemetry."""

from __future__ import annotations

import asyncio, atexit, os, re, secrets, threading
from contextlib import suppress
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

import board as board_mod, gateway_client as gw_mod, models, store, telemetry, transcripts
import wakeup as wakeup_mod, win_launcher, workers as workers_mod, worktree as worktree_mod

from gateway_client import (  # noqa: F401
    GatewayClient, GatewayClientError, GatewayClientManager, GatewayRPCError, GatewaySessionHandle, GatewayUnavailableError,
)
from telemetry import (  # noqa: F401
    MAX_PERSISTED_TASKS, LiveStreamBuffer, TurnTelemetryTracker, _LIVE_TRANSCRIPT_MAX_CHARS, _RECENT_TOOLS_LIMIT,
    _SECRET_INPUT_KEYS, _SUBAGENT_RECENT_TOOLS_LIMIT, _TOOL_TRACE_LIMIT, _compute_tps, _duration_seconds, _elapsed_ms,
    _format_tool_preview, _normalize_tokens_dict, _resolve_context_limit, _sanitize_tool_input, compute_cache_hit_rate, normalize_subagent_record,
)
from transcripts import (  # noqa: F401
    COORDINATOR_RUNNING_STALE_MS, COORDINATOR_STALE_MS, _COMMITTED_TC_CACHE, _COMMITTED_TC_CACHE_LOCK, _SQLITE_SCHEMA_CACHE,
    _SQLITE_SCHEMA_CACHE_LOCK, _TRANSCRIPT_CACHE_LOCK, _TRANSCRIPT_PARSE_CACHE, _TRANSCRIPT_PATH_KEYS, _TRANSCRIPT_SUMMARY_CACHE,
    _build_transcript_summary_from_parsed, _compute_coordinator_updated_ms, _empty_parsed_transcript, _normalize_epoch_ms, _normalize_member_history_state,
    _parse_antigravity_transcript, _parse_antigravity_transcript_cached_entry, _query_hermes_session_stats, _query_hermes_subagent_sessions,
    _resolve_antigravity_transcript_file, close_pooled_state_dbs, discover_antigravity_child_members, extract_antigravity_transcript_summary,
    query_member_session_history, reconcile_coordinator_state, resolve_antigravity_brain_roots, resolve_or_heal_antigravity_conversation_id,
    validate_coordinator_conversation_id,
)
from win_launcher import build_worker_preamble  # noqa: F401
from workers import QUOTA_RE, _canonical_workspace_path, _extract_task_assignment, _is_worktree_subpath, _iter_stream_lines, _parse_delegate_task_results  # noqa: F401

_T = TypeVar("_T")


def _enq_nowait(q: asyncio.Queue[Any], item: Any) -> None:
    with suppress(asyncio.QueueFull): q.put_nowait(item)


def _enq_drop(q: asyncio.Queue[Any], item: Any) -> None:
    try: q.put_nowait(item)
    except asyncio.QueueFull:
        with suppress(Exception): q.get_nowait(); q.put_nowait(item)


class SwarmRuntime:
    """Per-swarm worker lifecycle & telemetry coordinator backed by SQLite WAL + direct gateway WS."""

    def __init__(
        self, *, swarm_id: str = "default", board_service: board_mod.BoardService,
        mention_router: wakeup_mod.MentionRouter, state_dir: Path | None = None, http_url: str | None = None,
        token_file_provider: Callable[[], Path | None] | None = None, signing_key_provider: Callable[[], str] | None = None,
        gateway_manager: gw_mod.GatewayClientManager | None = None,
        on_board_event: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_bind_loop: Callable[[asyncio.AbstractEventLoop], None] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.swarm_id = store.sanitize_swarm_id(swarm_id) or "default"
        self._board, self._router, self._state_dir, self.http_url = board_service, mention_router, state_dir, http_url
        self._token_file_provider, self._signing_key_provider = token_file_provider, signing_key_provider
        self._gateway_mgr, self._on_board_event, self._on_bind_loop, self._loop = gateway_manager, on_board_event, on_bind_loop, loop
        self._state_rlock, self._async_lock, self._async_lock_loop = threading.RLock(), asyncio.Lock(), loop
        self._tasks: dict[str, dict[str, Any]] = {}
        self._context_sessions: dict[str, str] = {}
        self._worker_gateway_sessions: dict[str, str] = {}
        self._worker_remote_ssh: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._bg_jobs: dict[str, asyncio.Task[None]] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._subscribers: dict[str, list[tuple[asyncio.Queue[dict[str, Any] | None], asyncio.AbstractEventLoop | None]]] = {}
        self._live_buffers: dict[str, Any] = {}
        self._killed_workers: set[str] = set()
        self._last_active_worker_count, self._suppress_all_finished_wake = 0, False
        self._executor = workers_mod.WorkerExecutor(self)

        self._load_state()
        with suppress(Exception):
            for mn, mr in ((self._board.read_board(self.swarm_id)).get("members") or {}).items():
                if isinstance(mr, dict) and (mr.get("killed") or str(mr.get("state") or "").lower() == "killed"):
                    self._killed_workers.add(str(mn).strip().lower())
        with self._state_rlock: self._last_active_worker_count = self._count_active_workers_unlocked()
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running(): self._router.start_watcher(self._loop)
        atexit.register(self._cleanup_on_exit)

    def _paths(self) -> store.SwarmPaths: return store.resolve_swarm_paths(self.swarm_id, state_dir=self._state_dir)
    def mint_worker_cap_token(self, worker_name: str, *, role: str = "worker") -> str:
        skey = self._signing_key_provider() if self._signing_key_provider else (os.environ.get("HERMES_A2A_HTTP_TOKEN") or "local-fallback-key")
        return self._board.mint_capability_token(worker_name, role=role, signing_key=skey, swarm_id=self.swarm_id)
    def _record_worker_gateway_session(self, wname: str, ctx_id: str, sid: str, *, task_id: str | None = None) -> None:
        wl = str(wname or "").strip().lower()
        with self._state_rlock:
            if wl and sid: self._worker_gateway_sessions[wl] = sid
            if ctx_id and sid: self._context_sessions[ctx_id] = sid
            if task_id and task_id in self._tasks: self._tasks[task_id]["metadata"]["liveActivity"]["hermesSessionId"] = sid
    def get_worker_gateway_session(self, wname: str) -> str | None:
        with self._state_rlock: return self._worker_gateway_sessions.get(str(wname or "").strip().lower())
    def register_worker_remote_ssh(self, wname: str, rem: dict[str, Any]) -> None:
        if (wl := str(wname or "").strip().lower()) and isinstance(rem, dict):
            with self._state_rlock: self._worker_remote_ssh[wl] = dict(rem)
    def pop_worker_remote_ssh(self, wname: str) -> dict[str, Any] | None:
        with self._state_rlock: return self._worker_remote_ssh.pop(str(wname or "").strip().lower(), None)
    def _count_active_workers_unlocked(self) -> int:
        return sum(1 for t in self._tasks.values() if str(((t.get("status") or {}).get("state")) or "") in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value) and str(((t.get("metadata") or {}).get("workerConfig") or {}).get("role") or "").strip().lower() != "subagent" and str(((t.get("metadata") or {}).get("workerConfig") or {}).get("worker_name") or "").strip().lower() not in self._killed_workers)
    def get_active_worker_count(self) -> int:
        with self._state_rlock: return self._count_active_workers_unlocked()
    def bind_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        tgt = loop
        if tgt is None:
            try: tgt = asyncio.get_running_loop()
            except RuntimeError: return
        self._loop = tgt
        if not tgt.is_closed() and tgt.is_running():
            if self._on_bind_loop is not None:
                with suppress(Exception): self._on_bind_loop(tgt)
            self._router.start_watcher(tgt)
    def _ensure_async_lock(self, cur: asyncio.AbstractEventLoop) -> None:
        if self._async_lock_loop is not cur: self._async_lock, self._async_lock_loop = asyncio.Lock(), cur
    async def run_on_loop(self, coro_fn: Callable[..., Awaitable[_T]], *args: Any, **kwargs: Any) -> _T:
        cur = asyncio.get_running_loop()
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running() and self._loop is not cur:
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro_fn(*args, **kwargs), self._loop))
        self.bind_loop(cur); self._ensure_async_lock(cur)
        return await coro_fn(*args, **kwargs)
    def _cleanup_on_exit(self) -> None:
        for proc in list(self._procs.values()):
            if proc.returncode is None and proc.pid: win_launcher.kill_process_tree_sync(proc.pid, timeout=2.0)

    def _load_state(self) -> None:
        tlist = self._board.db.list_tasks(self.swarm_id)
        lctx: dict[str, str] = {}
        if not tlist:
            raw = store.read_json_safe(self._paths().tasks_file, None)
            if isinstance(raw, dict):
                tlist = list((raw.get("tasks") or {}).values()) if isinstance(raw.get("tasks"), dict) else []
                lctx = {str(k): str(v) for k, v in (raw.get("context_sessions") or {}).items()} if isinstance(raw.get("context_sessions"), dict) else {}
        resets: list[str] = []
        with self._state_rlock:
            self._context_sessions.update(lctx)
            for t in tlist[:MAX_PERSISTED_TASKS]:
                if not isinstance(t, dict) or not t.get("id"): continue
                tid, st = str(t["id"]), ((t.get("status") or {}).get("state")) or ""
                if st not in models.TERMINAL_STATES and st not in models.INTERRUPTED_STATES:
                    t["status"] = {"state": models.TaskState.FAILED.value, "message": models.new_message("ROLE_AGENT", [models.text_part("Worker process ended because the server restarted.")], context_id=t.get("contextId"), task_id=tid), "timestamp": models.now_iso()}
                    wn = str(((t.get("metadata") or {}).get("workerConfig") or {}).get("worker_name") or "").strip()
                    if wn and wn not in resets: resets.append(wn)
                hsid = str(((t.get("metadata") or {}).get("liveActivity") or {}).get("hermesSessionId") or "").strip()
                if hsid and t.get("contextId"): self._context_sessions[str(t["contextId"])] = hsid
                self._tasks[tid] = t
        if resets:
            with suppress(Exception):
                mems = (self._board.read_board(self.swarm_id)).get("members") or {}
                for wn in resets:
                    m = mems.get(wn)
                    if isinstance(m, dict) and not m.get("killed") and str(m.get("state") or "").lower() == "working":
                        self._board.upsert_member(wn, role=str(m.get("role") or "worker"), state="stopped", swarm_id=self.swarm_id)

    def _save_state(self) -> None:
        with self._state_rlock: snap = list(self._tasks.values())[:MAX_PERSISTED_TASKS]
        for t in snap:
            with suppress(Exception): self._board.db.upsert_task(self.swarm_id, t)
    async def _persist_task_async(self, task: dict[str, Any]) -> None:
        with suppress(Exception): await asyncio.to_thread(self._board.db.upsert_task, self.swarm_id, task)
    def _emit_observer_event(self, ev_type: str, payload: dict[str, Any]) -> None:
        if self._on_board_event is not None:
            with suppress(Exception): self._on_board_event(self.swarm_id, ev_type, payload)
    def _publish_stream_event(self, task_id: str, event: dict[str, Any] | None) -> None:
        try: cur = asyncio.get_running_loop()
        except RuntimeError: cur = None
        for q, sl in list(self._subscribers.get(task_id) or []):
            if sl is not None and not sl.is_closed() and sl.is_running() and sl is not cur:
                with suppress(RuntimeError): sl.call_soon_threadsafe(_enq_nowait, q, event)
            else: _enq_nowait(q, event)
    def subscribe(self, task_id: str) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=256)
        try: sl: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError: sl = None
        self._subscribers.setdefault(task_id, []).append((q, sl)); return q
    def unsubscribe(self, task_id: str, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        if s := self._subscribers.get(task_id):
            self._subscribers[task_id] = [i for i in s if i[0] is not q]
            if not self._subscribers[task_id]: self._subscribers.pop(task_id, None)
    def _ensure_live_buffer_unlocked(self, task_id: str) -> telemetry.LiveStreamBuffer:
        buf = self._live_buffers.get(task_id)
        if not isinstance(buf, telemetry.LiveStreamBuffer):
            nb = telemetry.LiveStreamBuffer()
            if isinstance(buf, dict):
                if buf.get("liveTranscript"): nb.append_transcript(str(buf["liveTranscript"]))
                if buf.get("liveReasoning"): nb.append_reasoning(str(buf["liveReasoning"]))
                for it in buf.get("liveToolTrace") or ():
                    if isinstance(it, dict): nb.append_tool_trace(dict(it))
            self._live_buffers[task_id] = nb; return nb
        return buf
    def _append_live_transcript(self, task_id: str, delta: str) -> None:
        with self._state_rlock: self._ensure_live_buffer_unlocked(task_id).append_transcript(delta)
    def _append_live_reasoning(self, task_id: str, delta: str) -> None:
        with self._state_rlock: self._ensure_live_buffer_unlocked(task_id).append_reasoning(delta)
    def _reset_live_step_buffers(self, task_id: str) -> None:
        with self._state_rlock: self._ensure_live_buffer_unlocked(task_id).reset_step()
    def _append_live_tool_trace(self, task_id: str, entry: dict[str, Any]) -> None:
        with self._state_rlock: self._ensure_live_buffer_unlocked(task_id).append_tool_trace(entry)
    def _snapshot_live_buffer_unlocked(self, task_id: str) -> dict[str, Any] | None:
        buf = self._live_buffers.get(task_id)
        if isinstance(buf, telemetry.LiveStreamBuffer): return buf.snapshot()
        return {"liveTranscript": str(buf.get("liveTranscript") or ""), "liveReasoning": str(buf.get("liveReasoning") or ""), "liveToolTrace": [dict(x) for x in (buf.get("liveToolTrace") or []) if isinstance(x, dict)]} if isinstance(buf, dict) else None

    def _enrich_view_telemetry_unlocked(self, view: dict[str, Any]) -> None:
        """Pure in-memory telemetry enrichment (ZERO FS/YAML syscalls under `_state_rlock`)."""
        meta = view.setdefault("metadata", {}); act = meta.get("liveActivity")
        if not isinstance(act, dict): return
        st = str((view.get("status") or {}).get("state") or ""); is_term = st in models.TERMINAL_STATES
        ended = act.get("endedAt") or ((view.get("status") or {}).get("timestamp") if is_term else None)
        started = act.get("startedAt") or meta.get("createdAt")
        el_ms = int(act.get("elapsedMs") or 0)
        if not is_term or el_ms <= 0:
            c_ms = _elapsed_ms(started, ended_at=ended)
            if c_ms > 0: el_ms = c_ms
        act.update({"elapsedMs": el_ms, "elapsedSeconds": el_ms // 1000, "idleSinceEventSeconds": _duration_seconds(act.get("lastEventAt") or started, ended_at=ended)})
        if is_term: act["currentTool"] = None
        rtok = meta.get("tokens")
        if isinstance(rtok, dict) and rtok:
            ntok = _normalize_tokens_dict(rtok, context_limit=int(meta.get("contextLimit") or rtok.get("contextLimit") or 0))
            meta["tokens"] = ntok
            td, lm = int(act.get("turnDecodeMs") or 0), int(act.get("llmActiveMs") or 0)
            tps_ms = td if td >= 50 else (lm if lm >= 250 else el_ms)
            tout = act.get("turnOutputTokens")
            ttok = int(tout) if tout is not None else ntok["output"]
            if ttok > 0 and tps_ms > 0: act["tps"], act["tpsEstimated"] = _compute_tps(ttok, tps_ms), False
            elif int(act.get("streamedChars") or 0) > 0 and tps_ms > 200: act["tps"], act["tpsEstimated"] = round(max(1, int(act["streamedChars"]) // 4) / (tps_ms / 1000.0), 1), True
            else: act["tps"] = float(act.get("tps") or 0.0) if act.get("tpsEstimated") else 0.0
        else: act["tps"] = float(act.get("tps") or 0.0)

    def get_task_snapshots(self, *, include_artifacts: bool = True) -> list[dict[str, Any]]:
        with self._state_rlock:
            out = []
            for tid, task in self._tasks.items():
                v = models.format_task_view(task, include_artifacts=include_artifacts)
                if bs := self._snapshot_live_buffer_unlocked(tid): v.setdefault("metadata", {}).update(bs)
                self._enrich_view_telemetry_unlocked(v); out.append(v)
            out.sort(key=lambda t: str(((t.get("status") or {}).get("timestamp")) or ""), reverse=True)
            return out

    def get_observer_state_fingerprint(self) -> tuple[Any, ...]:
        with self._state_rlock:
            sigs = []
            for tid, task in sorted(self._tasks.items()):
                st, md = task.get("status") or {}, task.get("metadata") or {}
                act, wc, tok = md.get("liveActivity") or {}, md.get("workerConfig") or {}, md.get("tokens") or {}
                ct = act.get("currentTool") if isinstance(act.get("currentTool"), dict) else None
                fl = md.get("failure") if isinstance(md.get("failure"), dict) else None
                rs = tuple((str(i.get("name") or ""), str(i.get("preview") or ""), str(i.get("status") or ""), str(i.get("at") or "")) for i in (act.get("recentTools") or ())[-_RECENT_TOOLS_LIMIT:] if isinstance(i, dict))
                pi = int(tok.get("pureInput") if tok.get("pureInput") is not None else (tok.get("uncachedInput") if tok.get("uncachedInput") is not None else (tok.get("input") or 0)))
                ci = int(tok.get("cachedInput") if tok.get("cachedInput") is not None else (tok.get("cacheRead") or 0))
                sigs.append((tid, st.get("state"), st.get("timestamp"), wc.get("worker_name"), wc.get("model") or md.get("resolvedModel") or act.get("model"), wc.get("provider") or md.get("resolvedProvider"), int(act.get("steps") or 0), int(act.get("toolCalls") or 0), act.get("lastTool"), ct.get("name") if ct else None, ct.get("preview") if ct else None, ct.get("startedAt") if ct else None, act.get("lastTextPreview") or "", rs, act.get("lastEventAt"), act.get("hermesSessionId"), md.get("worktreePath"), md.get("worktreeBranch"), pi, ci, int(tok.get("cacheWrite") or 0), int(tok.get("total") or tok.get("totalProcessed") or 0), int(tok.get("output") or 0), int(tok.get("contextUsed") or 0), act.get("endedAt"), act.get("lastError"), fl.get("kind") if fl else None, md.get("costUsd"), len(task.get("artifacts") or ())))
            return (tuple(sorted(self._killed_workers)), tuple(sigs))

    def is_worker_busy(self, worker_name: str) -> bool:
        if not (wl := str(worker_name or "").strip().lower()): return False
        with self._state_rlock:
            return any(str((((t.get("metadata") or {}).get("workerConfig") or {}).get("worker_name") or "")).strip().lower() == wl and str(((t.get("status") or {}).get("state")) or "") in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value) for t in self._tasks.values())
    def find_latest_worker_task(self, worker_name: str) -> dict[str, Any] | None:
        ts = self._find_worker_tasks(worker_name); return ts[0] if ts else None
    def _find_worker_tasks(self, worker_name: str) -> list[dict[str, Any]]:
        if not (wl := str(worker_name or "").strip().lower()): return []
        with self._state_rlock:
            ms = [t for t in self._tasks.values() if str((((t.get("metadata") or {}).get("workerConfig") or {}).get("worker_name") or "")).strip().lower() == wl]
            ms.sort(key=lambda t: str(((t.get("status") or {}).get("timestamp")) or ((t.get("metadata") or {}).get("createdAt")) or ""), reverse=True)
            return [dict(m) for m in ms]
    def get_live_worker_overlay(self, worker_name: str) -> dict[str, Any] | None:
        if not (wl := str(worker_name or "").strip().lower()): return None
        with self._state_rlock:
            ms = [t for t in self._tasks.values() if str((((t.get("metadata") or {}).get("workerConfig") or {}).get("worker_name") or "")).strip().lower() == wl]
            if not ms: return None
            ms.sort(key=lambda t: (1 if str(((t.get("status") or {}).get("state")) or "") in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value) else 0, str(((t.get("status") or {}).get("timestamp")) or "")), reverse=True)
            task = ms[0]; tid = str(task.get("id") or "")
            v = models.format_task_view(task, include_artifacts=False); self._enrich_view_telemetry_unlocked(v)
            md, act, wc, rs = v.get("metadata") or {}, (v.get("metadata") or {}).get("liveActivity") or {}, (v.get("metadata") or {}).get("workerConfig") or {}, str((v.get("status") or {}).get("state") or "")
            isk, isa = wl in self._killed_workers, (wl not in self._killed_workers) and rs in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value)
            buf, cid = self._snapshot_live_buffer_unlocked(tid) or {}, str(v.get("contextId") or "").strip()
            hsid = str(act.get("hermesSessionId") or (self._context_sessions.get(cid) if cid else "") or "").strip() or None
            return {"taskId": tid, "contextId": cid or None, "hermesSessionId": hsid, "state": transcripts._normalize_member_history_state(None, killed=isk, task_state=rs), "rawState": rs, "active": isa, "model": wc.get("model"), "tokens": dict(md.get("tokens") or {}), "tps": float(act.get("tps") or 0.0), "tpsEstimated": bool(act.get("tpsEstimated", False)), "currentTool": dict(act["currentTool"]) if (isa and isinstance(act.get("currentTool"), dict)) else None, "recentTools": [dict(x) for x in (act.get("recentTools") or []) if isinstance(x, dict)], "transcript": str(buf.get("liveTranscript") or ""), "reasoning": str(buf.get("liveReasoning") or ""), "toolTrace": [dict(x) for x in (buf.get("liveToolTrace") or []) if isinstance(x, dict)], "startedAt": act.get("startedAt") or md.get("createdAt"), "endedAt": act.get("endedAt"), "elapsedMs": max(0, int(act.get("elapsedMs") or 0))}
    def _resolve_resume_target(self, context_id: str) -> str | None:
        with self._state_rlock: return self._context_sessions.get(context_id)
    def _build_hermes_command(self, cfg: models.WorkerConfig, *, resume_session_id: str | None = None, query_file: str = "-", effective_workdir: str | None = None) -> tuple[list[str], str | None]:
        args = (["-p", cfg.profile] if cfg.profile and cfg.profile != "default" else []) + ["chat", "--query-file", query_file, "-Q", "--format", "stream-json"]
        if resume_session_id: args.extend(["--resume", resume_session_id])
        else:
            for fl, v in (("-m", cfg.model), ("--provider", cfg.provider), ("--base-url", cfg.base_url), ("--reasoning", cfg.reasoning)):
                if v: args.extend([fl, v])
            if cfg.toolsets: args.extend(["-t", ",".join(cfg.toolsets) if isinstance(cfg.toolsets, list) else str(cfg.toolsets)])
            if cfg.skills: args.extend(["-s", ",".join(cfg.skills) if isinstance(cfg.skills, list) else str(cfg.skills)])
            if cfg.max_turns is not None: args.extend(["--max-turns", str(int(cfg.max_turns))])
        nwd = store.normalize_local_path(effective_workdir or cfg.workdir) if (effective_workdir or cfg.workdir) else None
        if nwd: args.extend(["--in", nwd])
        if cfg.source: args.extend(["--source", cfg.source])
        return win_launcher.build_hermes_worker_argv(args, hermes_home=store.default_hermes_home(), hermes_exe=store.default_hermes_exe()), nwd
    def _build_fork_seed_context(self, fork_from: str) -> str:
        if str(fork_from or "").strip().lower() == "coordinator":
            ch = ["[FORKED CONTEXT FROM @coordinator]"]
            with suppress(Exception):
                m = store.read_swarm_meta(self.swarm_id, state_dir=self._state_dir) or {}
                if m.get("goal"): ch.append(f"Swarm goal: {str(m['goal'])[:500]}")
                cp = [x for x in ((self._board.read_board(self.swarm_id)).get("messages") or []) if isinstance(x, dict) and not isinstance(x.get("control"), dict) and str(x.get("sender") or "").lower() == "coordinator"][-5:]
                if cp: ch.append("Recent @coordinator posts:\n" + "\n".join(f"- #{x.get('seq')}: {str(x.get('summary') or '')[:240]}" for x in cp))
            return "\n".join(ch) if len(ch) > 1 else ""
        if not (src := self.find_latest_worker_task(fork_from)): return ""
        ch = [f"[FORKED CONTEXT FROM @{fork_from} (task={src.get('id')})]"]
        for a in reversed(src.get("artifacts") or []):
            if str(a.get("name") or "").startswith("response"):
                for p in a.get("parts") or []:
                    if isinstance(p, dict) and p.get("text"): ch.append("Latest output:\n" + str(p["text"])[-1500:]); return "\n".join(ch)
        return "\n".join(ch)

    async def send_message(self, *, message_parts: list[dict[str, Any]], context_id: str | None = None, task_id: str | None = None, config: models.WorkerConfig | None = None, config_overrides: dict[str, Any] | None = None, return_immediately: bool = False, wait_seconds: float = 300.0, history_length: int | None = None, preserve_assignment: bool = False, defer_channel_subscribe: bool = False, allow_unkill: bool = False) -> dict[str, Any]:
        cur = asyncio.get_running_loop()
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running() and self._loop is not cur:
            return await self.run_on_loop(self.send_message, message_parts=message_parts, context_id=context_id, task_id=task_id, config=config, config_overrides=config_overrides, return_immediately=return_immediately, wait_seconds=wait_seconds, history_length=history_length, preserve_assignment=preserve_assignment, defer_channel_subscribe=defer_channel_subscribe, allow_unkill=allow_unkill)
        self.bind_loop(cur); self._ensure_async_lock(cur)
        body = models.extract_text_from_parts(message_parts).strip()
        if not body: raise ValueError("Message parts produced an empty prompt.")
        async with self._async_lock:
            tid, dev, snap = await self._send_message_locked(message_parts=message_parts, prompt_body=body, context_id=context_id, task_id=task_id, config=config, config_overrides=config_overrides, preserve_assignment=preserve_assignment, defer_channel_subscribe=defer_channel_subscribe, allow_unkill=allow_unkill)
        await self._persist_task_async(snap)
        if not return_immediately:
            with suppress(asyncio.TimeoutError): await asyncio.wait_for(dev.wait(), timeout=max(1.0, float(wait_seconds)))
        return await self.get_task(tid, history_length=history_length, include_artifacts=True)

    async def _send_message_locked(self, *, message_parts: list[dict[str, Any]], prompt_body: str, context_id: str | None = None, task_id: str | None = None, config: models.WorkerConfig | None = None, config_overrides: dict[str, Any] | None = None, preserve_assignment: bool = False, defer_channel_subscribe: bool = False, allow_unkill: bool = False) -> tuple[str, asyncio.Event, dict[str, Any]]:
        cfg, is_new = config or models.WorkerConfig(), not bool(task_id)
        mdoc = await asyncio.to_thread(store.read_swarm_meta, self.swarm_id, state_dir=self._state_dir) or {}
        ctx_lim = await asyncio.to_thread(_resolve_context_limit, cfg.model, cfg.provider, cfg.base_url)
        with self._state_rlock:
            if task_id:
                ex = self._tasks.get(task_id)
                if not ex: raise KeyError(f"TaskNotFoundError: task '{task_id}' does not exist.")
                cs = (ex.get("status") or {}).get("state")
                if cs in models.TERMINAL_STATES: raise RuntimeError(f"UnsupportedOperationError: task '{task_id}' is already {cs}.")
                if cs not in models.INTERRUPTED_STATES: raise RuntimeError(f"Task '{task_id}' is currently {cs}; wait or cancel first.")
                rcid, task = context_id or ex["contextId"], ex
                pcfg = dict((task.get("metadata") or {}).get("workerConfig") or {})
                ovr = {k: v for k, v in (config_overrides or {}).items() if v is not None} if config_overrides is not None else (config.to_resume_overrides() if config is not None else {})
                cfg = models.WorkerConfig.from_dict({**pcfg, **ovr})
                wc = cfg.worker_name or f"{cfg.role}-{task_id[-6:]}"
                if self._is_worker_killed(wc): raise RuntimeError(f"Worker '{wc}' has been killed and cannot be resumed.")
                task.setdefault("metadata", {})["workerConfig"] = cfg.to_metadata()
            else:
                rcid, task_id = context_id or models.new_id("ctx-"), models.new_id("task-")
                wc = cfg.worker_name or f"{cfg.role}-{task_id[-6:]}"
                if self._is_worker_killed(wc):
                    if allow_unkill: self._killed_workers.discard(wc.strip().lower())
                    else: raise RuntimeError(f"Worker '{wc}' has been killed and cannot be messaged.")
                if cfg.workdir: cfg.workdir = store.normalize_local_path(cfg.workdir)
                task = {"id": task_id, "contextId": rcid, "status": {"state": models.TaskState.SUBMITTED.value, "timestamp": models.now_iso()}, "artifacts": [], "history": [], "metadata": {"createdAt": models.now_iso(), "swarmId": self.swarm_id, "workerConfig": cfg.to_metadata(), "contextLimit": ctx_lim, "tokens": _normalize_tokens_dict({}, context_limit=ctx_lim), "liveActivity": {"startedAt": models.now_iso(), "steps": 0, "toolCalls": 0, "lastTool": None, "currentTool": None, "recentTools": [], "lastTextPreview": "", "lastEventAt": models.now_iso(), "streamedChars": 0, "elapsedMs": 0, "tps": 0.0, "hermesSessionId": self._resolve_resume_target(rcid)}}}
                if cfg.parent_task_id: task["metadata"]["parentTaskId"] = cfg.parent_task_id
                if cfg.parent_worker: task["metadata"]["parentWorker"] = cfg.parent_worker
                self._tasks[task_id] = task
            self._live_buffers[task_id] = telemetry.LiveStreamBuffer()
            wname = cfg.worker_name or f"{cfg.role}-{task_id[-6:]}"
            cfg.worker_name = wname; task["metadata"]["workerConfig"] = cfg.to_metadata()
            rsid = self._resolve_resume_target(rcid)
            if not rsid:
                tf = self._token_file_provider() if self._token_file_provider else None
                cid_s = str(mdoc.get("primaryConversationId") or mdoc.get("coordinatorConversationId") or "").strip() or None
                pre = win_launcher.build_worker_preamble(cfg, swarm_id=self.swarm_id, task_id=task_id, context_id=rcid, board_dir=self._paths().swarm_dir, http_url=self.http_url, token_file=tf, conversation_id=cid_s)
                fseed = self._build_fork_seed_context(cfg.fork_from) if (cfg.fork_from and is_new and not self.get_worker_gateway_session(cfg.fork_from)) else ""
                hdrs = [b for b in (pre, (cfg.role_prompt or "").strip(), fseed) if b]
                full_p = ("[SYSTEM / ROLE]\n" + "\n\n".join(hdrs) + f"\n\n[TASK]\n{prompt_body}") if hdrs else prompt_body
            else: full_p = prompt_body
            task.setdefault("history", []).append(models.new_message("ROLE_USER", message_parts, context_id=rcid, task_id=task_id))
            task["status"] = {"state": models.TaskState.WORKING.value, "message": models.new_message("ROLE_AGENT", [models.text_part("Hermes worker started.")], context_id=rcid, task_id=task_id), "timestamp": models.now_iso()}
            dev = asyncio.Event(); self._events[task_id] = dev
            ac = task["metadata"].setdefault("liveActivity", {}); ac.pop("endedAt", None); ac.setdefault("startedAt", models.now_iso()); ac["currentTool"] = None
            if allow_unkill and not preserve_assignment: self._killed_workers.discard(wname.strip().lower())
            self._suppress_all_finished_wake, self._last_active_worker_count, tsnap = False, self._count_active_workers_unlocked(), dict(task)

        cws, ews = _canonical_workspace_path(cfg.workdir), mdoc.get("workspace")
        await asyncio.to_thread(store.upsert_swarm_meta, self.swarm_id, workspace=(cws if cws and (not ews or _is_worktree_subpath(ews)) else None), state_dir=self._state_dir)
        assign = None
        if is_new and not preserve_assignment:
            ea = _extract_task_assignment(prompt_body) or prompt_body[:240]
            try:
                cm = ((await asyncio.to_thread(self._board.read_board, self.swarm_id)).get("members") or {}).get(wname)
                if not (isinstance(cm, dict) and str(cm.get("assignment") or "").strip()): assign = ea
            except Exception: assign = ea
        with suppress(Exception):
            await asyncio.to_thread(self._board.upsert_member, wname, role=cfg.role, tier=2, runtime="hermes", state="working", assignment=assign, channels=None if defer_channel_subscribe else cfg.channels, parent=cfg.parent_worker or "coordinator", parent_task_id=cfg.parent_task_id, task_id=task_id, context_id=rcid, model=cfg.model, provider=cfg.provider, workdir=cfg.workdir, killed=False if (allow_unkill and not preserve_assignment) else None, swarm_id=self.swarm_id)
        self._emit_observer_event("task_created" if is_new else "task_resumed", {"taskId": task_id, "contextId": rcid})
        self._bg_jobs[task_id] = asyncio.create_task(self._execute_worker(task_id, full_p, cfg, rsid))
        return task_id, dev, tsnap

    async def _execute_worker(self, task_id: str, full_prompt: str, cfg: models.WorkerConfig, resume_session_id: str | None) -> None:
        await self._executor.execute_turn(task_id, full_prompt, cfg, resume_session_id)

    async def _post_terminal_alert_if_unposted(
        self,
        *,
        task_id: str,
        worker_name: str,
        worker_role: str,
        state: str,
        error_text: str = "",
        context_id: str | None = None,
        turn_start_seq: int | None = None,
    ) -> None:
        """Post a real board alert when a non-killed worker fails or requests input without posting, waking `swarm_wait`."""
        rlow = str(worker_role or "worker").strip().lower()
        if state not in (models.TaskState.FAILED.value, models.TaskState.INPUT_REQUIRED.value):
            return
        if not worker_name or rlow == "subagent" or self._is_worker_killed(worker_name):
            return
        with suppress(Exception):
            b = await asyncio.to_thread(self._board.read_board, self.swarm_id)
            if str(b.get("lifecycle") or "active") != "active":
                return
            wlow = worker_name.strip().lower()
            for m in (b.get("messages") or []):
                if not isinstance(m, dict) or isinstance(m.get("control"), dict):
                    continue
                if str(m.get("sender") or "").strip().lower() != wlow:
                    continue
                if turn_start_seq is not None and int(m.get("seq") or 0) > turn_start_seq:
                    return
                if turn_start_seq is None and str(m.get("taskId") or "") == task_id:
                    return
            first_ln = next((ln.strip() for ln in (error_text or "").splitlines() if ln.strip()), (error_text or "").strip())
            if state == models.TaskState.FAILED.value:
                tag = "[failed][quota]" if QUOTA_RE.search(error_text or "") else "[failed]"
                mtype = models.MessageType.ESCALATION.value
            else:
                tag = "[input_required]"
                mtype = models.MessageType.QUESTION.value
            summ = f"@coordinator {tag} {worker_name}: {(first_ln or task_id)[:180]}"
            await asyncio.to_thread(
                self._board.post_message,
                sender=worker_name,
                sender_role=rlow,
                msg_type=mtype,
                summary=summ,
                details=(error_text or "")[:4000],
                task_id=task_id,
                context_id=context_id,
                swarm_id=self.swarm_id,
            )

    def _emit_task_wake_if_needed(self, *, task_id: str, worker_name: str, worker_role: str, state: str, error_text: str = "") -> None:
        rlow = str(worker_role or "worker").strip().lower()
        if rlow == "subagent": return
        wl, is_kb, is_can = str(worker_name or "").strip().lower(), self._is_member_killed_on_board(worker_name), state == models.TaskState.CANCELED.value
        with self._state_rlock:
            isk = is_kb or (bool(wl) and wl in self._killed_workers)
            cur = self._count_active_workers_unlocked()
            dropped = (not isk) and (not is_can) and (not self._suppress_all_finished_wake) and self._last_active_worker_count > 0 and cur == 0
            self._last_active_worker_count = cur
            if cur == 0: self._suppress_all_finished_wake = False
        if isk or is_can or (state not in (models.TaskState.FAILED.value, models.TaskState.INPUT_REQUIRED.value) and not dropped): return
        if state == models.TaskState.FAILED.value: kind, summ = "escalation", f"@{worker_name} entered {state} ({task_id})" + (f": {error_text.strip()[:140]}" if error_text.strip() else "")
        elif state == models.TaskState.INPUT_REQUIRED.value: kind, summ = "question", f"@{worker_name} paused in {state} ({task_id})"
        else: kind, summ = "post", f"All active Tier-2 workers in swarm '{self.swarm_id}' finished (latest: @{worker_name} -> {state})."
        pl = {"swarmId": self.swarm_id, "synthetic": True, "seq": 0, "worker": worker_name, "workerRole": rlow, "state": state, "kind": kind, "summary": summ, "task": {"taskId": task_id, "workerName": worker_name, "state": state, "activeWorkerCount": cur}}
        if state == models.TaskState.FAILED.value and QUOTA_RE.search(error_text or ""): pl["reason"] = "quota"
        self._emit_observer_event("coordinator_wake", pl)

    async def _finalize_failure(self, task_id: str, error_text: str, stderr_lines: list[str]) -> None:
        wname, ctx_id, wcfg, tsnap = "", None, {}, None
        async with self._async_lock:
            with self._state_rlock:
                t = self._tasks.get(task_id)
                if not t: return
                wcfg, ctx_id = dict((t.get("metadata") or {}).get("workerConfig") or {}), t.get("contextId")
                wname = str(wcfg.get("worker_name") or "")
                if (t.get("status") or {}).get("state") == models.TaskState.CANCELED.value or self._is_worker_killed(wname):
                    self._last_active_worker_count = self._count_active_workers_unlocked()
                    ev = self._events.pop(task_id, None)
                    if ev: ev.set()
                    self._publish_stream_event(task_id, None); return
                dts = models.now_iso()
                t["status"] = {"state": models.TaskState.FAILED.value, "message": models.new_message("ROLE_AGENT", [models.text_part(error_text)], context_id=ctx_id, task_id=task_id), "timestamp": dts}
                act = t["metadata"].setdefault("liveActivity", {})
                act.update({"endedAt": dts, "currentTool": None, "lastError": error_text[:300], "elapsedMs": _elapsed_ms(act.get("startedAt") or t["metadata"].get("createdAt"), ended_at=dts)})
                t["metadata"]["failure"] = {"kind": "quota" if QUOTA_RE.search(error_text) else "error", "text": error_text[:300], "since": dts}
                if stderr_lines: t["metadata"]["stderrTail"] = stderr_lines[-10:]
                tsnap, ev = dict(t), self._events.pop(task_id, None)
        await self._persist_task_async(tsnap)
        if wname:
            with suppress(Exception): await asyncio.to_thread(self._board.upsert_member, wname, role=str(wcfg.get("role") or "worker"), state="failed", task_id=task_id, context_id=ctx_id, swarm_id=self.swarm_id)
        self._publish_stream_event(task_id, None)
        wrole = str(wcfg.get("role") or "worker")
        await self._post_terminal_alert_if_unposted(
            task_id=task_id,
            worker_name=wname,
            worker_role=wrole,
            state=models.TaskState.FAILED.value,
            error_text=error_text,
            context_id=ctx_id,
        )
        self._emit_observer_event("task_updated", {"taskId": task_id, "state": models.TaskState.FAILED.value, "worker": wname})
        self._emit_task_wake_if_needed(task_id=task_id, worker_name=wname, worker_role=wrole, state=models.TaskState.FAILED.value, error_text=error_text)
        if ev: ev.set()

    async def get_task(self, task_id: str, *, history_length: int | None = None, include_artifacts: bool = True, wait_seconds: float | None = None) -> dict[str, Any]:
        cur = asyncio.get_running_loop()
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running() and self._loop is not cur:
            return await self.run_on_loop(self.get_task, task_id, history_length=history_length, include_artifacts=include_artifacts, wait_seconds=wait_seconds)
        self.bind_loop(cur)
        if wait_seconds and wait_seconds > 0 and (ev := self._events.get(task_id)) and not ev.is_set():
            with suppress(asyncio.TimeoutError): await asyncio.wait_for(ev.wait(), timeout=float(wait_seconds))
        with self._state_rlock:
            t = self._tasks.get(task_id)
            if not t: raise KeyError(f"TaskNotFoundError: task '{task_id}' does not exist.")
            v = models.format_task_view(t, history_length=history_length, include_artifacts=include_artifacts)
            if bs := self._snapshot_live_buffer_unlocked(task_id): v.setdefault("metadata", {}).update(bs)
            self._enrich_view_telemetry_unlocked(v); return v

    async def list_tasks(self, *, context_id: str | None = None, state: str | None = None, include_artifacts: bool = False, history_length: int | None = None, page_size: int = 50, page_token: str = "", include_live: bool = False) -> dict[str, Any]:
        with self._state_rlock:
            its = sorted([t for t in self._tasks.values() if (not context_id or t.get("contextId") == context_id) and (not state or (t.get("status") or {}).get("state") == state)], key=lambda t: ((t.get("status") or {}).get("timestamp") or ""), reverse=True)
            tot, off, lim = len(its), (int(page_token) if page_token.isdigit() else 0), max(1, min(100, int(page_size)))
            vs = []
            for t in its[off : off + lim]:
                v = models.format_task_view(t, history_length=history_length, include_artifacts=include_artifacts)
                if (include_live or ((v.get("status") or {}).get("state") == models.TaskState.WORKING.value)) and (bs := self._snapshot_live_buffer_unlocked(str(v.get("id") or ""))):
                    v.setdefault("metadata", {}).update(bs)
                self._enrich_view_telemetry_unlocked(v); vs.append(v)
            return {"tasks": vs, "nextPageToken": str(off + lim) if (off + lim) < tot else "", "pageSize": lim, "totalSize": tot}

    async def cancel_task(self, task_id: str, reason: str = "Canceled by coordinator.") -> dict[str, Any]:
        cur = asyncio.get_running_loop()
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running() and self._loop is not cur:
            return await self.run_on_loop(self.cancel_task, task_id, reason=reason)
        self.bind_loop(cur); self._ensure_async_lock(cur)
        async with self._async_lock:
            with self._state_rlock:
                t = self._tasks.get(task_id)
                if not t: raise KeyError(f"TaskNotFoundError: task '{task_id}' does not exist.")
                cs = (t.get("status") or {}).get("state")
                if cs in models.TERMINAL_STATES: raise RuntimeError(f"TaskNotCancelableError: task '{task_id}' is already {cs}.")
                dts = models.now_iso()
                t["status"] = {"state": models.TaskState.CANCELED.value, "message": models.new_message("ROLE_AGENT", [models.text_part(reason)], context_id=t["contextId"], task_id=task_id), "timestamp": dts}
                act = (t.get("metadata") or {}).get("liveActivity")
                if isinstance(act, dict):
                    act.update({"endedAt": dts, "currentTool": None, "elapsedMs": _elapsed_ms(act.get("startedAt") or t["metadata"].get("createdAt"), ended_at=dts), "recentTools": [{**r, "status": "error"} if isinstance(r, dict) and r.get("status") == "running" else r for r in (act.get("recentTools") or [])][-_RECENT_TOOLS_LIMIT:]})
                proc, wcfg, cid = self._procs.get(task_id), dict((t.get("metadata") or {}).get("workerConfig") or {}), t.get("contextId")
                hsid = str((act.get("hermesSessionId") if isinstance(act, dict) else "") or self._context_sessions.get(cid or "") or "").strip()
                self._last_active_worker_count, tsnap = self._count_active_workers_unlocked(), dict(t)
        await self._persist_task_async(tsnap)
        wn = str(wcfg.get("worker_name") or "")
        if hsid and self._gateway_mgr is not None and (gw := self._gateway_mgr.get_connected(profile=str(wcfg.get("profile") or "default"))):
            await gw.abort_and_kill_session(hsid, reason="task_canceled", detach=False, remote_ssh=self.pop_worker_remote_ssh(wn))
        if proc: await win_launcher.kill_process_tree(proc)
        self._publish_stream_event(task_id, None)
        if ev := self._events.pop(task_id, None): ev.set()
        if wn:
            with suppress(Exception): await asyncio.to_thread(self._board.upsert_member, wn, role=str(wcfg.get("role") or "worker"), state="canceled", task_id=task_id, context_id=cid, swarm_id=self.swarm_id)
        self._emit_observer_event("task_updated", {"taskId": task_id, "state": models.TaskState.CANCELED.value})
        return await self.get_task(task_id, include_artifacts=True)

    async def spawn_workers(self, *, name: str, prompt: str, role: str = "worker", tasks: list[str] | None = None, n: int | None = None, fork_from: str | None = None, workdir: str | None = None, worktree: bool = False, channels: list[str] | None = None, model: str | None = None, provider: str | None = None, base_url: str | None = None, profile: str = "default", reasoning: str | None = None, toolsets: list[str] | None = None, skills: list[str] | None = None, max_turns: int | None = None, run_budget_seconds: int | None = None, role_prompt: str | None = None, return_immediately: bool = True, wait_seconds: float = 300.0) -> dict[str, Any]:
        cb = store.sanitize_swarm_id(name)
        if not cb or cb in ("coordinator", "primary", "all"): raise ValueError(f"Invalid worker name: {name!r}")
        vr = models.validate_worker_role(role)
        specs = [(f"{cb}-{i}", f"{prompt.strip()}\n\n[ASSIGNED SLICE {i}/{len(tasks)}]\n{str(s).strip()}") for i, s in enumerate(tasks, 1)] if tasks else ([(f"{cb}-{i}", f"{prompt.strip()}\n\n[SHARD INSTANCE {i}/{int(n)}]") for i in range(1, int(n) + 1)] if (n is not None and int(n) > 1) else [(cb, prompt.strip())])
        launched = await asyncio.gather(*(self.send_message(message_parts=[models.text_part(wp)], config=models.WorkerConfig(model=model, provider=provider, base_url=base_url, profile=profile or "default", reasoning=reasoning, workdir=workdir, worktree=bool(worktree), toolsets=toolsets, skills=skills, max_turns=max_turns, run_budget_seconds=run_budget_seconds, role=vr, role_prompt=role_prompt, worker_name=wn, channels=channels or [models.DEFAULT_CHANNEL], parent_worker=fork_from or "coordinator", fork_from=fork_from), return_immediately=return_immediately, wait_seconds=wait_seconds, defer_channel_subscribe=bool(channels), allow_unkill=True) for wn, wp in specs))
        if channels:
            wns = [wn for wn, _ in specs]
            for rch in channels:
                nch = models.normalize_channel_name(rch)
                if nch not in (models.DEFAULT_CHANNEL, "*"):
                    with suppress(Exception): await asyncio.to_thread(self._board.channel_action, "subscribe", channel=nch, members=wns, actor="coordinator", swarm_id=self.swarm_id)
        return {"swarmId": self.swarm_id, "count": len(launched), "workers": [{"name": wn, "role": vr, "taskId": t.get("id"), "contextId": t.get("contextId"), "state": (t.get("status") or {}).get("state"), "worktreePath": (t.get("metadata") or {}).get("worktreePath")} for (wn, _), t in zip(specs, launched)], "tasks": launched}

    def _is_worker_killed(self, worker_name: str) -> bool:
        wl = str(worker_name or "").strip().lower()
        with self._state_rlock:
            if wl and wl in self._killed_workers: return True
        return self._is_member_killed_on_board(worker_name)
    def _is_member_killed_on_board(self, worker_name: str) -> bool:
        try: return self._board.db.is_member_killed(self.swarm_id, worker_name)
        except Exception: return False
    async def steer_worker(self, name: str, text: str, *, urgent: bool = False) -> dict[str, Any]:
        clean = str(name or "").strip().lstrip("@")
        if self._is_worker_killed(clean): return {"delivered": False, "reason": "killed"}
        if not (sid := self.get_worker_gateway_session(clean)) or self._gateway_mgr is None: return {"delivered": False, "reason": "no_gateway_session"}
        prof = str((((self.find_latest_worker_task(clean) or {}).get("metadata") or {}).get("workerConfig") or {}).get("profile") or "default")
        gw = self._gateway_mgr.get_connected(profile=prof)
        return (await gw.steer_or_redirect(sid, text, urgent=urgent)) if gw is not None else {"delivered": False, "reason": "gateway_disconnected"}

    async def resume_worker(self, name: str, prompt: str, *, return_immediately: bool = True, wait_seconds: float = 300.0) -> dict[str, Any]:
        cur = asyncio.get_running_loop()
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running() and self._loop is not cur:
            return await self.run_on_loop(self.resume_worker, name, prompt, return_immediately=return_immediately, wait_seconds=wait_seconds)
        self.bind_loop(cur); self._ensure_async_lock(cur)
        parts = [models.text_part(prompt)]; body = models.extract_text_from_parts(parts).strip()
        if not body: raise ValueError("Message parts produced an empty prompt.")
        async with self._async_lock:
            if self._is_worker_killed(name): raise RuntimeError(f"Worker '{name}' has been killed and cannot be resumed.")
            lat = self.find_latest_worker_task(name)
            if not lat: raise KeyError(f"Worker '{name}' not found in swarm '{self.swarm_id}'.")
            cs = ((lat.get("status") or {}).get("state")) or ""
            if cs in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value): raise RuntimeError(f"Worker '{name}' is already active ({cs}).")
            md = lat.get("metadata") or {}; pcfg = dict(md.get("workerConfig") or {}); wtp = str(md.get("worktreePath") or "").strip()
            if wtp and Path(wtp).is_dir(): pcfg["workdir"], pcfg["worktree"] = wtp, False
            tid, dev, tsnap = await self._send_message_locked(message_parts=parts, prompt_body=body, context_id=lat.get("contextId"), task_id=(lat["id"] if cs in models.INTERRUPTED_STATES else None), config=models.WorkerConfig.from_dict(pcfg), preserve_assignment=True, allow_unkill=False)
        await self._persist_task_async(tsnap)
        if not return_immediately:
            with suppress(asyncio.TimeoutError): await asyncio.wait_for(dev.wait(), timeout=max(1.0, float(wait_seconds)))
        return await self.get_task(tid, include_artifacts=True)

    async def switch_model(self, name: str, *, model: str | None = None, provider: str | None = None, reasoning: str | None = None, prompt: str | None = None, return_immediately: bool = True, wait_seconds: float = 300.0) -> dict[str, Any]:
        """Lossless in-place `session.mutate(model|reasoning)` over gateway WS."""
        clean = str(name or "").strip().lstrip("@")
        if clean.lower() == "coordinator":
            await asyncio.to_thread(self._board.upsert_member, "coordinator", role="coordinator", model=model, provider=provider, swarm_id=self.swarm_id)
            return {"switched": True, "worker": "coordinator", "model": model, "provider": provider, "reasoning": reasoning, "note": "Coordinator model preference updated on board."}
        cur = asyncio.get_running_loop()
        if self._loop is not None and not self._loop.is_closed() and self._loop.is_running() and self._loop is not cur:
            return await self.run_on_loop(self.switch_model, name, model=model, provider=provider, reasoning=reasoning, prompt=prompt, return_immediately=return_immediately, wait_seconds=wait_seconds)
        self.bind_loop(cur); self._ensure_async_lock(cur)
        async with self._async_lock:
            with self._state_rlock:
                if self._is_worker_killed(clean): raise RuntimeError(f"Worker '{clean}' has been killed and cannot switch models.")
                lat = self.find_latest_worker_task(clean)
                if not lat: raise KeyError(f"Worker '{clean}' not found in swarm '{self.swarm_id}'.")
                cs = ((lat.get("status") or {}).get("state")) or ""
                if cs in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value): raise RuntimeError(f"Cannot switch model while worker '{clean}' is {cs}; wait or stop it first.")
                md = lat.get("metadata") or {}; pcfg = dict(md.get("workerConfig") or {})
                om, op, orr = pcfg.get("model"), pcfg.get("provider"), pcfg.get("reasoning")
                if model is not None: pcfg["model"] = model
                if provider is not None: pcfg["provider"] = provider
                if reasoning is not None: pcfg["reasoning"] = reasoning
                wtp = str(md.get("worktreePath") or "").strip()
                if wtp and Path(wtp).is_dir(): pcfg["workdir"], pcfg["worktree"] = wtp, False
                wcfg, cid = models.WorkerConfig.from_dict(pcfg), str(lat.get("contextId") or models.new_id("ctx-"))
                hsid = self._worker_gateway_sessions.get(clean.lower()) or self._context_sessions.get(cid)
            changed, lossless = ((model is not None and model != om) or (provider is not None and provider != op) or (reasoning is not None and reasoning != orr)), False
            if changed and hsid and self._gateway_mgr is not None and (gw := self._gateway_mgr.get_connected(profile=wcfg.profile or "default")):
                try:
                    if model is not None or provider is not None: await gw.mutate_session(hsid, operation="model", payload={k: v for k, v in (("model", wcfg.model), ("provider", wcfg.provider), ("reasoning", wcfg.reasoning)) if v is not None})
                    elif reasoning is not None: await gw.mutate_session(hsid, operation="reasoning", payload={"effort": wcfg.reasoning})
                    lossless = True
                except Exception: lossless = False
            carry = ""
            if changed and not lossless:
                with self._state_rlock: self._context_sessions.pop(cid, None); self._worker_gateway_sessions.pop(clean.lower(), None)
                carry = self._build_fork_seed_context(clean)
            await asyncio.to_thread(self._board.upsert_member, clean, role=wcfg.role, model=wcfg.model, provider=wcfg.provider, context_id=cid, swarm_id=self.swarm_id)
            rmsg = (prompt or "").strip() or f"Your model has been switched to model={wcfg.model or 'default'} (provider={wcfg.provider or 'default'}). Resume your assignment and report on the Swarm Board."
            if carry: rmsg = f"{carry}\n\n{rmsg}"
            tid, dev, tsnap = await self._send_message_locked(message_parts=[models.text_part(rmsg)], prompt_body=rmsg, context_id=cid, task_id=None, config=wcfg, preserve_assignment=True, allow_unkill=False)
        await self._persist_task_async(tsnap)
        if not return_immediately:
            with suppress(asyncio.TimeoutError): await asyncio.wait_for(dev.wait(), timeout=max(1.0, float(wait_seconds)))
        return {"switched": True, "lossless": lossless, "worker": clean, "contextId": cid, "model": wcfg.model, "provider": wcfg.provider, "reasoning": wcfg.reasoning, "task": await self.get_task(tid, include_artifacts=True)}

    async def kill_worker(self, name: str, *, reason: str = "Killed by coordinator.") -> dict[str, Any]:
        clean = str(name or "").strip().lstrip("@"); wl = clean.lower()
        mmap = (await asyncio.to_thread(self._board.read_board, self.swarm_id)).get("members") or {}
        if clean not in mmap and not self._find_worker_tasks(clean) and wl:
            grp = [mn for mn in mmap if mn.lower().startswith(f"{wl}-") and mn[len(wl) + 1 :].isdigit()]
            if grp:
                with self._state_rlock:
                    for gm in grp: self._killed_workers.add(gm.strip().lower())
                    self._suppress_all_finished_wake = True
                res = [await self._kill_single_worker(m, reason=reason) for m in sorted(grp)]
                return {"killed": all(r.get("killed", False) for r in res), "group": clean, "count": len(res), "members": res}
        return await self._kill_single_worker(clean, reason=reason)

    async def _kill_single_worker(self, name: str, *, reason: str = "Killed by coordinator.") -> dict[str, Any]:
        wl = str(name or "").strip().lower()
        with self._state_rlock:
            if wl: self._killed_workers.add(wl)
            self._last_active_worker_count = self._count_active_workers_unlocked()
            if self._last_active_worker_count <= 1: self._suppress_all_finished_wake = True
        all_t = self._find_worker_tasks(name); lat = all_t[0] if all_t else None
        emem = ((await asyncio.to_thread(self._board.read_board, self.swarm_id)).get("members") or {}).get(name)
        rval = (((lat.get("metadata") or {}).get("workerConfig") or {}).get("role") if lat else None) or (emem.get("role") if isinstance(emem, dict) else None) or "worker"
        wtp = ((lat.get("metadata") or {}).get("worktreePath") if lat else None) or (emem.get("worktreePath") if isinstance(emem, dict) else None)
        try: rel_scopes = list((await asyncio.to_thread(self._board.kill_member, name, role=rval, swarm_id=self.swarm_id)).get("releasedScopes") or [])
        except Exception:
            await asyncio.to_thread(self._board.upsert_member, name, role=rval, state="killed", killed=True, swarm_id=self.swarm_id)
            rel_scopes = list((await asyncio.to_thread(self._board.release_scope, holder=name, swarm_id=self.swarm_id)).get("released") or [])
        ctask = None
        for t in all_t:
            tid = str(t.get("id") or "")
            if not tid: continue
            if ((t.get("status") or {}).get("state")) not in models.TERMINAL_STATES:
                with suppress(RuntimeError): ctask = ctask or (await self.cancel_task(tid, reason=reason))
            elif ctask is None: ctask = t
            if (j := self._bg_jobs.get(tid)) is not None and not j.done():
                j.cancel()
                with suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception): await asyncio.wait_for(j, timeout=1.0)
        gerrs, kver, rem, wtids, hsids = [], True, self.pop_worker_remote_ssh(name), [str(t.get("id") or "").strip() for t in all_t if str(t.get("id") or "").strip()], []
        with self._state_rlock:
            if gsid := self._worker_gateway_sessions.pop(wl, None): hsids.append(gsid)
            for t in all_t:
                cid = str(t.get("contextId") or "").strip()
                c = str(((t.get("metadata") or {}).get("liveActivity") or {}).get("hermesSessionId") or (self._context_sessions.get(cid) if cid else "") or "").strip()
                if c and c not in hsids: hsids.append(c)
        if hsids and self._gateway_mgr is not None and (gw := self._gateway_mgr.get_connected(profile=str((((lat or {}).get("metadata") or {}).get("workerConfig") or {}).get("profile") or "default"))):
            for hsid in hsids:
                ar = await gw.abort_and_kill_session(hsid, reason="worker_killed", detach=True, remote_ssh=rem); rem = None
                if not ar.get("killed"): kver = False; gerrs.extend(ar.get("errors") or [f"abort_unverified:{hsid}"])
        if rem is not None:
            rok, rerr = await gw_mod.cancel_remote_ssh_pgid(rem)
            if not rok and rerr: kver = False; gerrs.append(rerr)
        korp = await win_launcher.find_and_kill_orphan_worker_processes(swarm_id=self.swarm_id, worker_name=name, worktree_path=str(wtp) if wtp else None, task_ids=wtids)
        with self._state_rlock: self._last_active_worker_count = self._count_active_workers_unlocked()
        self._emit_observer_event("member_killed", {"worker": name})
        out = {"killed": kver, "worker": name, "swarmId": self.swarm_id, "releasedScopes": rel_scopes, "killedOrphanPids": korp, "task": ctask}
        if gerrs: out["errors"] = gerrs
        return out

    async def diff_worker(self, name_or_task_id: str | None = None, *, include_patch: bool = True, max_bytes: int = 200_000) -> dict[str, Any]:
        tgt = str(name_or_task_id or "").strip()
        if not tgt:
            with self._state_rlock: allt = sorted(self._tasks.values(), key=lambda t: str(((t.get("status") or {}).get("timestamp")) or ""), reverse=True)
            lmap: dict[str, dict[str, Any]] = {}
            for t in allt:
                wn = str((((t.get("metadata") or {}).get("workerConfig") or {}).get("worker_name") or t.get("id") or "")).strip()
                if wn and wn.lower() not in lmap: lmap[wn.lower()] = dict(t)
            if not lmap: return {"workers": [], "count": 0}
            diffs, cache = [], {}
            for k in sorted(lmap):
                t = lmap[k]; md, wc = t.get("metadata") or {}, (t.get("metadata") or {}).get("workerConfig") or {}
                ck = (str(md.get("worktreePath") or wc.get("workdir") or ""), str(md.get("worktreeBranch") or ""))
                if ck not in cache: cache[ck] = await worktree_mod.inspect_git_diff(ck[0], include_patch=include_patch, max_bytes=max_bytes, branch_hint=ck[1] or None)
                diffs.append({"taskId": t.get("id"), "worker": wc.get("worker_name"), **cache[ck]})
            return {"workers": diffs, "count": len(diffs)}
        with self._state_rlock: t = self._tasks.get(tgt)
        t = t or self.find_latest_worker_task(tgt)
        if not t: raise KeyError(f"Worker or task '{tgt}' not found in swarm '{self.swarm_id}'.")
        md, wc = t.get("metadata") or {}, (t.get("metadata") or {}).get("workerConfig") or {}
        return {"taskId": t.get("id"), "worker": wc.get("worker_name"), **(await worktree_mod.inspect_git_diff(md.get("worktreePath") or wc.get("workdir"), include_patch=include_patch, max_bytes=max_bytes, branch_hint=md.get("worktreeBranch")))}

    async def wake_worker_from_board(self, worker_name: str, prompt: str) -> bool:
        if self._is_worker_killed(worker_name): return False
        if self.is_worker_busy(worker_name):
            if self.get_worker_gateway_session(worker_name):
                try: return bool((await self.steer_worker(worker_name, prompt, urgent=True)).get("delivered"))
                except Exception: return False
            return False
        lat = self.find_latest_worker_task(worker_name)
        if not lat or ((lat.get("status") or {}).get("state")) in (models.TaskState.WORKING.value, models.TaskState.SUBMITTED.value): return False
        try: await self.resume_worker(worker_name, prompt, return_immediately=True); return True
        except Exception: return False

    async def clear_finished_tasks(self, *, states: tuple[str, ...] = (models.TaskState.COMPLETED.value, models.TaskState.FAILED.value, models.TaskState.CANCELED.value)) -> dict[str, Any]:
        rem = []
        async with self._async_lock:
            with self._state_rlock:
                for tid, t in list(self._tasks.items()):
                    if str(((t.get("status") or {}).get("state")) or "") in states:
                        for d in (self._tasks, self._live_buffers, self._events, self._bg_jobs, self._subscribers): d.pop(tid, None)
                        rem.append(tid)
        if rem: self._emit_observer_event("tasks_cleared", {"removedTaskIds": rem})
        return {"swarmId": self.swarm_id, "removedCount": len(rem), "removedTaskIds": rem}

    async def shutdown(self) -> None:
        ps = list(self._procs.values())
        if ps: await asyncio.gather(*(win_launcher.kill_process_tree(p, timeout=3.0) for p in ps), return_exceptions=True)
        for j in list(self._bg_jobs.values()):
            if not j.done(): j.cancel()
        self._bg_jobs.clear()


class SwarmManager:
    """Coordinator across per-swarm `SwarmRuntime`, `BoardService`, `MentionRouter`, and `GatewayClientManager`."""

    def __init__(self, *, state_dir: Path | str | None = None, http_url: str | None = None, default_workdir_provider: Callable[[], str | None] | None = None) -> None:
        self._state_dir = Path(store.normalize_local_path(str(state_dir))) if state_dir else None
        self.store, self.board_service, self.gateway_manager = store.SwarmStore(self._state_dir), board_mod.BoardService(self._state_dir), gw_mod.GatewayClientManager()
        self._runtimes: dict[str, SwarmRuntime] = {}
        self._lock, self._host_loop, self.http_url, self._default_workdir_provider = threading.RLock(), None, http_url, default_workdir_provider
        self._board_subscribers: dict[str, list[tuple[asyncio.Queue[dict[str, Any]], asyncio.AbstractEventLoop | None]]] = {}
        self._global_wake_subscribers: list[tuple[asyncio.Queue[dict[str, Any]], asyncio.AbstractEventLoop | None]] = []
        self._wake_history: dict[str, list[dict[str, Any]]] = {}
        self._wake_seq_by_swarm: dict[str, int] = {}
        self._bg_persist_tasks: set[asyncio.Task[Any]] = set()
        self._internal_token: str | None = None
        self._internal_token_file: Path | None = None
        self.mention_router = wakeup_mod.MentionRouter(self.board_service, is_worker_busy=self._is_worker_busy, wake_worker=self._wake_worker, emit_event=self._emit_board_event)
        self.board_service.add_listener(self._on_board_service_event)

    def _is_worker_busy(self, swarm_id: str, worker_name: str) -> bool:
        with self._lock: rt = self._runtimes.get(swarm_id)
        return rt.is_worker_busy(worker_name) if rt is not None else False

    async def _wake_worker(self, swarm_id: str, worker_name: str, prompt: str) -> bool:
        rt = self.get_runtime(swarm_id); return await rt.run_on_loop(rt.wake_worker_from_board, worker_name, prompt)

    async def _maybe_steer_busy_gateway_targets(self, swarm_id: str, msg: dict[str, Any]) -> None:
        with self._lock: rt = self._runtimes.get(swarm_id)
        if rt is None: return
        board = await asyncio.to_thread(self.board_service.read_board, swarm_id)
        for tgt in wakeup_mod.resolve_worker_targets(msg, board):
            if not rt.is_worker_busy(tgt) or not rt.get_worker_gateway_session(tgt): continue
            dels = (await asyncio.to_thread(self.board_service.db.claim_deliveries, swarm_id, tgt, lease_owner=f"steer:{tgt}", lease_seconds=30.0, limit=20, ack=False)).get("deliveries") or []
            if not dels: continue
            dids = [int(d["deliveryId"]) for d in dels]
            msgs = [{**dict(d.get("payload") or {}), "seq": int(d.get("eventSeq") or 0)} for d in dels]
            pr = wakeup_mod.format_wake_prompt(msgs, target_worker=tgt)
            urg = any(str(m.get("type") or m.get("kind") or "").lower() in ("escalation", "blocker", "question") or "[urgent]" in str(m.get("summary") or "").lower() for m in msgs)
            try:
                if (await rt.steer_worker(tgt, pr, urgent=urg)).get("delivered"):
                    await asyncio.to_thread(self.board_service.db.ack_deliveries, swarm_id, tgt, dids)
                    seqs = [int(m.get("seq") or 0) for m in msgs if int(m.get("seq") or 0) > 0]
                    if seqs: await asyncio.to_thread(self.board_service.db.mark_messages_read, swarm_id, tgt, selected_seqs=set(seqs), advance_contiguous=False, min_last_read_seq=max(seqs))
                else: await asyncio.to_thread(self.board_service.db.release_delivery_leases, swarm_id, tgt, dids)
            except Exception: await asyncio.to_thread(self.board_service.db.release_delivery_leases, swarm_id, tgt, dids)

    def _on_board_service_event(self, swarm_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self._emit_board_event(swarm_id, event_type, payload)
        if event_type == "board_post" and isinstance(payload.get("message"), dict):
            msg = payload["message"]
            async def _run(): await self.mention_router.process_message(swarm_id, msg); await self._maybe_steer_busy_gateway_targets(swarm_id, msg)
            loop = self._host_loop
            if loop is not None and not loop.is_closed() and loop.is_running():
                try: cur = asyncio.get_running_loop()
                except RuntimeError: cur = None
                if cur is loop: loop.create_task(_run())
                else: asyncio.run_coroutine_threadsafe(_run(), loop)
            else:
                with suppress(RuntimeError): asyncio.get_running_loop().create_task(_run())

    def get_internal_token(self) -> str:
        et = os.environ.get("HERMES_A2A_HTTP_TOKEN", "").strip()
        if et: return et
        with self._lock:
            if self._internal_token: return self._internal_token
            tf = self.store.state_dir / "internal_token"; tf.parent.mkdir(parents=True, exist_ok=True)
            if tf.is_file() and (ex := tf.read_text(encoding="utf-8", errors="replace").strip()):
                self._internal_token, self._internal_token_file = ex, tf; return ex
            tok = secrets.token_urlsafe(32); store.write_secret_file_atomic(tf, tok)
            self._internal_token, self._internal_token_file = tok, tf; return tok

    def get_internal_token_file(self) -> Path | None:
        self.get_internal_token()
        with self._lock: tf = self._internal_token_file or (self.store.state_dir / "internal_token"); return tf if tf.is_file() else None
    def set_host_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._host_loop = loop
        if loop is not None and not loop.is_closed() and loop.is_running():
            with self._lock:
                for rt in self._runtimes.values(): rt.bind_loop(loop)
            self.mention_router.start_watcher(loop)
    def _ensure_host_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        tgt = loop
        if tgt is None:
            try: tgt = asyncio.get_running_loop()
            except RuntimeError: return
        if not tgt.is_closed() and tgt.is_running() and (self._host_loop is None or self._host_loop.is_closed() or not self._host_loop.is_running()): self.set_host_loop(tgt)
    def set_http_url(self, url: str | None) -> None:
        self.http_url = url
        with self._lock:
            for rt in self._runtimes.values(): rt.http_url = url
    def set_default_workdir_provider(self, provider: Callable[[], str | None] | None) -> None: self._default_workdir_provider = provider
    def get_default_workdir(self, swarm_id: str | None = None) -> str | None:
        if swarm_id and (m := self.store.read_meta(swarm_id)) and m.get("workspace"): return str(m["workspace"])
        if self._default_workdir_provider is not None and (wd := self._default_workdir_provider()): return store.normalize_local_path(wd)
        ed = (os.environ.get("HERMES_A2A_DEFAULT_WORKDIR") or "").strip()
        return store.normalize_local_path(ed) if ed else None
    def get_runtime(self, swarm_id: str | None = None, *, conversation_id: str | None = None) -> SwarmRuntime:
        self._ensure_host_loop(); sid = self.resolve_swarm_id(swarm_id=swarm_id, conversation_id=conversation_id)
        with self._lock:
            rt = self._runtimes.get(sid)
            if rt is None:
                rt = SwarmRuntime(swarm_id=sid, board_service=self.board_service, mention_router=self.mention_router, state_dir=self._state_dir, http_url=self.http_url, token_file_provider=self.get_internal_token_file, signing_key_provider=self.get_internal_token, gateway_manager=self.gateway_manager, on_board_event=self._emit_board_event, on_bind_loop=self._ensure_host_loop, loop=self._host_loop)
                self._runtimes[sid] = rt
            elif self.http_url: rt.http_url = self.http_url
            return rt
    def resolve_swarm_id(self, *, swarm_id: str | None = None, conversation_id: str | None = None, workspace: str | None = None) -> str:
        if ex := store.sanitize_swarm_id(swarm_id): return ex
        if conversation_id and (cc := str(conversation_id).strip()): return self.store.resolve_swarm_for_conversation(cc) or store.derive_swarm_id(conversation_id=cc)
        return self.store.resolve_swarm_id(workspace=workspace)
    def get_all_runtime_tasks(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock: rts = list(self._runtimes.items())
        return {sid: rt.get_task_snapshots() for sid, rt in rts}
    def list_swarms(self, *, include_archived: bool = True, conversation_id: str | None = None, workspace: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_swarms(include_archived=include_archived, current_http_url=self.http_url, runtime_tasks_by_swarm=self.get_all_runtime_tasks(), conversation_id=conversation_id, workspace=workspace)
    def subscribe_board(self, swarm_id: str) -> asyncio.Queue[dict[str, Any]]:
        sid, q = store.sanitize_swarm_id(swarm_id) or "default", asyncio.Queue(maxsize=128)
        try: sl: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError: sl = None
        with self._lock: self._board_subscribers.setdefault(sid, []).append((q, sl))
        return q
    def unsubscribe_board(self, swarm_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        with self._lock:
            if s := self._board_subscribers.get(sid):
                self._board_subscribers[sid] = [i for i in s if i[0] is not q]
                if not self._board_subscribers[sid]: self._board_subscribers.pop(sid, None)
    def subscribe_wake_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        try: sl: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError: sl = None
        with self._lock: self._global_wake_subscribers.append((q, sl))
        return q
    def unsubscribe_wake_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock: self._global_wake_subscribers = [i for i in self._global_wake_subscribers if i[0] is not q]

    def _active_swarm_ids(self) -> list[str]:
        cands: set[str] = set()
        with suppress(Exception):
            for r in self.store.db.list_swarms(include_archived=True):
                if sid := store.sanitize_swarm_id(r.get("swarmId")): cands.add(sid)
        sd = self.store.state_dir / "swarms"
        if sd.is_dir():
            with suppress(OSError):
                for e in sd.iterdir():
                    if e.is_dir() and (sid := store.sanitize_swarm_id(e.name)) and any(f.is_file() for f in (self.store.paths(sid).meta_file, self.store.paths(sid).board_file, self.store.paths(sid).tasks_file)): cands.add(sid)
        with self._lock: cands.update(self._runtimes.keys())
        return sorted(cands)

    def list_active_wake_swarms(self) -> list[dict[str, Any]]:
        out = []
        for sid in self._active_swarm_ids():
            m = self.store.read_meta(sid) or models.default_swarm_meta(sid)
            if m.get("archived") or str(m.get("lifecycle") or "active") != "active": continue
            b = self.board_service.read_board(sid)
            with self._lock: rt, mws = self._runtimes.get(sid), max(0, int(self._wake_seq_by_swarm.get(sid, 0) or 0))
            out.append({"swarmId": sid, "primaryConversationId": m.get("primaryConversationId"), "coordinatorConversationId": m.get("coordinatorConversationId"), "projectId": m.get("projectId"), "head": self.board_service.head_seq(b), "wakeSeq": max(max(0, int(m.get("wakeSeq") or 0)), mws), "activeWorkers": rt.get_active_worker_count() if rt is not None else 0, "updatedAt": m.get("updatedAt")})
        return out

    def reconcile_antigravity_subagents(self, swarm_id: str, *, force: bool = False) -> bool:
        """Discover Antigravity child subagents (Primary/Coordinator/nested) and persist 3-tier bindings to swarm.db."""
        sid = store.sanitize_swarm_id(swarm_id)
        if not sid:
            return False
        meta = self.store.read_meta(sid) or {}
        if not meta or meta.get("archived") or str(meta.get("lifecycle") or "active") != "active":
            return False
        board = self.board_service.read_board(sid)
        members = board.get("members") if isinstance(board.get("members"), dict) else {}

        parent_cids: list[str] = []
        for pcid in (
            meta.get("primaryConversationId"),
            meta.get("coordinatorConversationId"),
            (members.get(models.Role.COORDINATOR.value) or {}).get("conversationId"),
        ):
            clean = str(pcid or "").strip()
            if clean and clean not in parent_cids:
                parent_cids.append(clean)
        for mrec in members.values():
            if isinstance(mrec, dict) and str(mrec.get("runtime") or "").lower() == "antigravity":
                mcid = str(mrec.get("conversationId") or "").strip()
                if mcid and mcid not in parent_cids:
                    parent_cids.append(mcid)
        if not parent_cids:
            return False

        # Mtime cache per swarm so tight poll loops are O(1) when transcripts are unchanged.
        sig_parts: list[tuple[str, int, int]] = []
        for pcid in parent_cids:
            _, lp = _resolve_antigravity_transcript_file([pcid])
            if lp is not None:
                with suppress(OSError):
                    st = lp.stat()
                    sig_parts.append((pcid, int(st.st_mtime_ns), int(st.st_size)))
        sig = (tuple(sig_parts), len(members))
        with self._lock:
            cache = getattr(self, "_ag_reconcile_sig", None)
            if cache is None:
                cache = {}
                self._ag_reconcile_sig = cache
            if not force and cache.get(sid) == sig:
                return False

        discovered: list[dict[str, Any]] = []
        seen_cids: set[str] = set()
        for pcid in parent_cids:
            for ch in discover_antigravity_child_members(pcid):
                ccid = str(ch.get("conversationId") or "").strip()
                if ccid and ccid not in seen_cids:
                    seen_cids.add(ccid)
                    discovered.append(ch)
        if not discovered:
            with self._lock:
                self._ag_reconcile_sig[sid] = sig
            return False

        coord_entry = members.get(models.Role.COORDINATOR.value) or {}
        coord_killed = bool(coord_entry.get("killed")) or str(coord_entry.get("state") or "").strip().lower() == models.MemberState.KILLED.value
        known_meta_cids = {str(x).strip() for x in (meta.get("conversationIds") or []) if str(x).strip()}
        missing_child_cids: list[str] = []
        by_cid: dict[str, str] = {}
        used_names_low: set[str] = set()
        unbound_ag: list[tuple[str, dict[str, Any]]] = []
        for mname, mrec in members.items():
            if not isinstance(mrec, dict):
                continue
            used_names_low.add(mname.lower())
            mcid = str(mrec.get("conversationId") or "").strip()
            if mcid:
                by_cid[mcid] = mname
            elif str(mrec.get("runtime") or "").strip().lower() == "antigravity" and not mrec.get("killed"):
                unbound_ag.append((mname, mrec))

        mutated = False
        for child in discovered:
            ccid = str(child.get("conversationId") or "").strip()
            if not ccid:
                continue
            if ccid not in known_meta_cids and ccid not in missing_child_cids:
                missing_child_cids.append(ccid)
            is_child_killed = bool(child.get("killed") or coord_killed)
            c_state = models.MemberState.KILLED.value if is_child_killed else models.MemberState.WORKING.value
            c_assign = str(child.get("assignment") or "").strip()
            c_model = child.get("requestedModel")

            # Tier 1: Exact conversation_id match
            if (existing_name := by_cid.get(ccid)) and existing_name in members:
                ex = members[existing_name]
                need_upd = (
                    (not ex.get("assignment") and bool(c_assign))
                    or (not ex.get("model") and bool(c_model))
                    or (is_child_killed and not ex.get("killed"))
                )
                if need_upd:
                    self.board_service.upsert_member(
                        existing_name,
                        role=ex.get("role") or child.get("role") or "engineer",
                        runtime="antigravity",
                        state=models.MemberState.KILLED.value if is_child_killed else str(ex.get("state") or models.MemberState.WORKING.value),
                        assignment=ex.get("assignment") or c_assign or None,
                        model=ex.get("model") or c_model,
                        killed=True if is_child_killed else None,
                        swarm_id=sid,
                    )
                    mutated = True
                continue

            # Tier 2: Unbound Antigravity member backfill (same-turn register_member + invoke_subagent race)
            matched_idx: int | None = None
            c_name_low = str(child.get("name") or "").strip().lower()
            c_ts = _normalize_epoch_ms(child.get("createdAt"))
            for idx_u, (uname, urec) in enumerate(unbound_ag):
                ulow = uname.lower()
                uassign = str(urec.get("assignment") or "").strip().lower()
                if ulow == c_name_low or f"@{ulow}" in c_assign.lower() or (uassign and uassign == c_assign.lower()):
                    matched_idx = idx_u
                    break
            if matched_idx is None and len(unbound_ag) == 1 and c_ts is not None:
                uts = _normalize_epoch_ms(unbound_ag[0][1].get("updatedAt") or unbound_ag[0][1].get("createdAt"))
                if uts is not None and abs(c_ts - uts) <= 60_000:
                    matched_idx = 0
            if matched_idx is not None:
                uname, urec = unbound_ag.pop(matched_idx)
                by_cid[ccid] = uname
                self.board_service.upsert_member(
                    uname,
                    role=urec.get("role") or child.get("role") or "engineer",
                    runtime="antigravity",
                    state=models.MemberState.KILLED.value if is_child_killed else str(urec.get("state") or models.MemberState.WORKING.value),
                    assignment=urec.get("assignment") or c_assign or None,
                    model=urec.get("model") or c_model,
                    conversation_id=ccid,
                    killed=True if is_child_killed else None,
                    swarm_id=sid,
                )
                mutated = True
                continue

            # Tier 3: Unregistered child auto-bind
            cand_name = ""
            if m_at := re.search(r"@([a-z0-9][a-z0-9_-]{1,23})", c_assign.lower()):
                if m_at.group(1) not in ("coordinator", "primary", "all"):
                    cand_name = m_at.group(1)
            if not cand_name:
                cand_name = str(child.get("name") or "").strip()
            if not cand_name:
                tname = re.sub(r"[^a-z0-9_-]+", "-", str(child.get("typeName") or "ide").lower()).strip("-") or "ide"
                cand_name = f"{tname[:16]}-{ccid[:6]}"
            cand_name = cand_name[:24].rstrip("-") or f"ide-{ccid[:6]}"
            base_cand = cand_name
            suf_idx = 2
            while cand_name.lower() in used_names_low:
                suf = f"-{suf_idx}"
                cand_name = f"{base_cand[: max(1, 24 - len(suf))].rstrip('-')}{suf}"
                suf_idx += 1
            used_names_low.add(cand_name.lower())
            by_cid[ccid] = cand_name
            self.board_service.upsert_member(
                cand_name,
                role=child.get("role") or "engineer",
                tier=2,
                runtime="antigravity",
                state=c_state,
                assignment=c_assign,
                channels=["*"],
                parent=models.Role.COORDINATOR.value,
                conversation_id=ccid,
                model=c_model,
                provider="antigravity",
                killed=is_child_killed,
                swarm_id=sid,
            )
            mutated = True

        if missing_child_cids:
            with suppress(Exception):
                self.store.upsert_meta(sid, extra_conversation_ids=missing_child_cids)
                mutated = True
        with self._lock:
            self._ag_reconcile_sig[sid] = (tuple(sig_parts), len(members) + (1 if mutated else 0))
        return mutated

    def _build_wake_payload(self, swarm_id: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        m = self.store.read_meta(sid) or models.default_swarm_meta(sid)
        msg = payload.get("message") if isinstance(payload.get("message"), dict) else None
        is_syn = bool(payload.get("synthetic")) or (msg is None)
        with self._lock:
            ws = max(int(self._wake_seq_by_swarm.get(sid, 0) or 0), max(0, int(m.get("wakeSeq") or 0))) + 1
            self._wake_seq_by_swarm[sid] = ws
        self._schedule_wake_seq_persist(sid, ws)
        return {**payload, "type": event_type, "swarmId": sid, "primaryConversationId": m.get("primaryConversationId"), "coordinatorConversationId": m.get("coordinatorConversationId"), "projectId": m.get("projectId"), "synthetic": is_syn, "seq": 0 if is_syn else int((msg or {}).get("seq") or payload.get("seq") or 0), "wakeSeq": ws, "time": models.now_iso()}

    def get_wake_history(self, swarm_id: str, *, since_seq: int = 0, since_wake_seq: int = 0) -> list[dict[str, Any]]:
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        with self._lock: items = [dict(it) for it in self._wake_history.get(sid, [])]
        return [it for it in items if not (since_wake_seq > 0 and int(it.get("wakeSeq") or 0) <= since_wake_seq) and not (since_seq > 0 and not it.get("synthetic") and int(it.get("seq") or 0) <= since_seq)]
    def get_wake_catchup_events(self, since_map: dict[str, dict[str, int]] | None = None) -> list[dict[str, Any]]:
        cursors, events = since_map or {}, []
        for row in self.list_active_wake_swarms():
            sid = row["swarmId"]; cur = cursors.get(sid) or {}
            ls, lws, seen = int(cur.get("seq") or 0), int(cur.get("wakeSeq") or 0), set()
            for it in self.get_wake_history(sid, since_seq=ls, since_wake_seq=lws):
                et = str(it.get("type") or "")
                if et not in ("coordinator_wake", "primary_wake"): continue
                if not it.get("synthetic"): seen.add((et, int(it.get("seq") or 0)))
                events.append(it)
            for m in ((self.board_service.read_board(sid)).get("messages") or []):
                if not isinstance(m, dict) or isinstance(m.get("control"), dict) or int(m.get("seq") or 0) <= ls: continue
                et, mseq = wakeup_mod.classify_wake_event(m), int(m["seq"])
                if et and (et, mseq) not in seen:
                    seen.add((et, mseq))
                    events.append({"type": et, "swarmId": sid, "primaryConversationId": row.get("primaryConversationId"), "coordinatorConversationId": row.get("coordinatorConversationId"), "projectId": row.get("projectId"), "synthetic": False, "seq": mseq, "wakeSeq": row.get("wakeSeq") or 0, "message": m, "time": m.get("time") or models.now_iso()})
        return events

    def _schedule_wake_seq_persist(self, sid: str, ws: int) -> None:
        async def _p():
            with suppress(Exception): await asyncio.to_thread(self.store.upsert_meta, sid, wake_seq=ws)
        try:
            loop = asyncio.get_running_loop()
            if not loop.is_closed() and loop.is_running():
                t = loop.create_task(_p()); self._bg_persist_tasks.add(t); t.add_done_callback(self._bg_persist_tasks.discard); return
        except RuntimeError: pass
        if self._host_loop is not None and not self._host_loop.is_closed() and self._host_loop.is_running():
            with suppress(Exception): asyncio.run_coroutine_threadsafe(_p(), self._host_loop); return
        with suppress(Exception): self.store.upsert_meta(sid, wake_seq=ws)

    def _emit_board_event(self, swarm_id: str, event_type: str, payload: dict[str, Any]) -> None:
        sid = store.sanitize_swarm_id(swarm_id) or "default"
        ev_p = dict(payload)
        if event_type in ("coordinator_wake", "primary_wake"):
            item = self._build_wake_payload(sid, event_type, ev_p)
            with self._lock:
                h = self._wake_history.setdefault(sid, []); h.append(dict(item))
                if len(h) > 200: del h[:-200]
        else:
            item = {"type": event_type, "swarmId": sid, **ev_p}
        try: cur = asyncio.get_running_loop()
        except RuntimeError: cur = None
        with self._lock:
            subs = list(self._board_subscribers.get(sid) or [])
            wsubs = list(self._global_wake_subscribers) if event_type in ("coordinator_wake", "primary_wake") else []
        for q, sl in [*subs, *wsubs]:
            if sl is not None and not sl.is_closed() and sl.is_running() and sl is not cur:
                with suppress(RuntimeError): sl.call_soon_threadsafe(_enq_drop, q, item)
            else: _enq_drop(q, item)

    async def shutdown(self) -> None:
        await self.mention_router.stop_watcher()
        with self._lock: rts = list(self._runtimes.values())
        await asyncio.gather(*(rt.shutdown() for rt in rts), return_exceptions=True)
        await self.gateway_manager.close_all()
        close_pooled_state_dbs()
        for t in list(self._bg_persist_tasks):
            if not t.done(): t.cancel()
        if self._bg_persist_tasks: await asyncio.gather(*self._bg_persist_tasks, return_exceptions=True)
        self._bg_persist_tasks.clear()
