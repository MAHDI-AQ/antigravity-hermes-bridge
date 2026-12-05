"""Tier-2 worker execution engine: direct `hermes-gateway-v1` WS primary path + minimal subprocess fallback."""

from __future__ import annotations

import asyncio, json, os, re, time
from contextlib import suppress
from pathlib import Path
from typing import Any

import gateway_client as gw_mod, models, store, telemetry, transcripts, win_launcher, worktree as worktree_mod

_SUBPROCESS_STREAM_LIMIT = 8 * 1024 * 1024
QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|quota|\b429\b|exhausted your capacity|rate.?limit", re.I)
_SSH_HOST_CMD_RE = re.compile(r"\bssh\b[^;\n|&]*?\s([A-Za-z0-9._:@-]+)\s", re.I)
_SSH_PGID_MARK_RE = re.compile(r"(?:SWARM_REMOTE_PGID|REMOTE_PGID)\s*=\s*(\d+)")
_PREAMBLE_LINE_RE = re.compile(r"^(?:You\s+are\s+[`'\"*]?[\w-]+[`'\"*]?\s+in\s+(?:this\s+)?(?:Hermes\s+)?swarm\b.*|\[SYSTEM\s*/\s*ROLE\]|\[TASK\]|Ownership(?:\s*&\s*Locks)?\s*:|Rules\s*:|Constraints\s*:|Completion\s*:)\s*$", re.I)
_PREAMBLE_INLINE_RE = re.compile(r"^You\s+are\s+[`'\"*]?[\w-]+[`'\"*]?\s+in\s+(?:this\s+)?(?:Hermes\s+)?swarm\b(?:\s*\([^)]*(?:\)|$))?[.:—–\-\s]*", re.I)
_TASK_HEADER_RE = re.compile(r"^\s*(?:#+\s*)?(?:task|assignment|goal)\s*:\s*(.*)$", re.I)
_SECTION_STOP_RE = re.compile(r"^\s*(?:#+\s*)?(?:ownership(?:\s*&\s*locks)?|completion|rules|constraints)\s*:\s*$", re.I)
_SILENT_BRIDGE_EXEMPT = frozenset({models.Role.NARRATOR.value, models.Role.MONITOR.value, models.Role.SUBAGENT.value})


async def _iter_stream_lines(stream: asyncio.StreamReader, *, max_line_bytes: int = _SUBPROCESS_STREAM_LIMIT, chunk_size: int = 65536):
    buf, draining, trunc = bytearray(), False, b""
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            if draining: yield trunc, True
            elif buf: yield bytes(buf), False
            break
        if draining:
            nl = chunk.find(b"\n")
            if nl != -1: draining = False; yield trunc, True; trunc = b""; buf.extend(chunk[nl + 1 :])
            else: continue
        else:
            buf.extend(chunk)
        while True:
            nl = buf.find(b"\n")
            if nl != -1: line = bytes(buf[:nl]); del buf[: nl + 1]; yield line, False; continue
            if len(buf) > max_line_bytes: trunc = bytes(buf[: min(len(buf), 16384)]); buf.clear(); draining = True
            break


def _is_worktree_subpath(raw_path: str | None) -> bool:
    norm = store.normalize_local_path(str(raw_path)) if raw_path else ""
    return bool(norm) and any(p.lower() == ".worktrees" for p in Path(norm).parts)


def _canonical_workspace_path(raw_path: str | None) -> str | None:
    if not raw_path or not str(raw_path).strip(): return None
    norm = store.normalize_local_path(str(raw_path))
    if not norm: return None
    p = Path(norm); low = [x.lower() for x in p.parts]
    return str(Path(*p.parts[: low.index(".worktrees")])) if (".worktrees" in low and low.index(".worktrees") > 0) else norm


def _extract_task_assignment(prompt_body: str) -> str:
    text = str(prompt_body or "").strip()
    if not text: return ""
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").splitlines()]
    def _clean(s: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"\*\*([^*]+)\*\*", r"\1", re.sub(r"^\s*(?:[-*]|\d+[.)]|#+)\s+", "", s)).replace("`", "").replace("__", "")).strip()
    for i, ln in enumerate(lines):
        m = _TASK_HEADER_RE.match(ln)
        if m:
            if _clean(m.group(1) or ""): return _clean(m.group(1))[:240]
            for sub in lines[i + 1 :]:
                if not sub: continue
                if _SECTION_STOP_RE.match(sub): break
                if _clean(sub): return _clean(sub)[:240]
    ign = False
    for ln in lines:
        if not ln: ign = False; continue
        if _SECTION_STOP_RE.match(ln) or _PREAMBLE_LINE_RE.match(ln): ign = True; continue
        st = _PREAMBLE_INLINE_RE.sub("", ln).strip()
        if not st or (ign and ln.startswith(("-", "*"))): continue
        ign = False
        if _clean(st): return _clean(st)[:240]
    return text[:240]


def _parse_delegate_task_results(raw_output: str) -> list[dict[str, Any]]:
    txt = str(raw_output or "").strip()
    if not txt or not txt.startswith(("{", "[")): return []
    try: p = json.loads(txt)
    except Exception: return []
    if isinstance(p, dict):
        if isinstance(p.get("results"), list): return [x for x in p["results"] if isinstance(x, dict)]
        return [p] if ("status" in p or "task_index" in p) else []
    return [x for x in p if isinstance(x, dict)] if isinstance(p, list) else []


def _extract_remote_ssh_hint(tool_name: str, raw_input: Any, output_text: str = "") -> dict[str, Any] | None:
    if tool_name not in ("terminal", "bash", "shell", "run_command", "ssh"): return None
    cmd = ""
    if isinstance(raw_input, dict):
        cmd = str(raw_input.get("command") or raw_input.get("cmd") or "")
        h, pg = str(raw_input.get("remote_host") or raw_input.get("ssh_host") or "").strip(), raw_input.get("remote_pgid") or raw_input.get("remote_pid")
        if h and pg: return {"host": h, "pgid": int(pg)}
    elif isinstance(raw_input, str): cmd = raw_input
    mp, mh = _SSH_PGID_MARK_RE.search(f"{cmd}\n{output_text}"), _SSH_HOST_CMD_RE.search(cmd)
    return {"host": mh.group(1), "pgid": int(mp.group(1))} if (mp and mh) else None


def _reconcile_turn_tokens(
    raw_tokens: dict[str, Any],
    db_tokens: dict[str, Any],
    *,
    prior_tokens: dict[str, Any] | None = None,
    ctx_limit: int = 0,
) -> dict[str, Any]:
    """Merge turn/stream, Hermes state.db, and prior task tokens monotonically without zeroing cached reads."""
    sources: list[dict[str, Any]] = []
    if raw_tokens and any(v not in (None, 0, False, "") for v in raw_tokens.values()):
        merged = dict(raw_tokens)
        if db_tokens:
            for fk in ("cachedInput", "cacheRead", "cacheWrite", "reasoning", "contextUsed", "contextLimit", "contextPct"):
                if not merged.get(fk) and db_tokens.get(fk):
                    merged[fk] = db_tokens[fk]
            # If a legacy CLI emitted inclusive `input == db_pure + db_cache`, honor authoritative disjoint state.db split
            raw_in = int(raw_tokens.get("input") or raw_tokens.get("input_tokens") or 0)
            db_p, db_c = int(db_tokens.get("pureInput") or 0), int(db_tokens.get("cachedInput") or 0)
            if db_c > 0 and db_p >= 0 and raw_in == (db_p + db_c):
                merged["pureInput"], merged["cachedInput"] = db_p, db_c
        sources.append(telemetry.normalize_tokens_dict(merged, context_limit=ctx_limit))
    if db_tokens and any(v not in (None, 0, False, "") for v in db_tokens.values()):
        sources.append(telemetry.normalize_tokens_dict(db_tokens, context_limit=ctx_limit))
    if prior_tokens and any(v not in (None, 0, False, "") for v in prior_tokens.values()):
        sources.append(telemetry.normalize_tokens_dict(prior_tokens, context_limit=ctx_limit))
    if not sources:
        return telemetry.normalize_tokens_dict({}, context_limit=ctx_limit)
    eff_limit = max([max(0, int(ctx_limit or 0)), *(int(s.get("contextLimit") or 0) for s in sources)])
    return telemetry.normalize_tokens_dict(
        {
            "pureInput": max(int(s.get("pureInput") or 0) for s in sources),
            "cachedInput": max(int(s.get("cachedInput") or 0) for s in sources),
            "cacheWrite": max(int(s.get("cacheWrite") or 0) for s in sources),
            "output": max(int(s.get("output") or 0) for s in sources),
            "reasoning": max(int(s.get("reasoning") or 0) for s in sources),
            "contextUsed": max(int(s.get("contextUsed") or 0) for s in sources),
            "contextLimit": eff_limit,
        },
        context_limit=eff_limit,
    )


class _TurnAccumulator:
    """Shared live stream state accumulator for both Gateway WS and subprocess fallback turns."""

    def __init__(self, rt: Any, task_id: str, worker_name: str, buf: telemetry.LiveStreamBuffer, tracker: telemetry.TurnTelemetryTracker, prior_steps: int, prior_recent: list[Any]) -> None:
        self.rt, self.task_id, self.worker_name, self.buf, self.tracker = rt, task_id, worker_name, buf, tracker
        self.text_chunks: list[str] = []
        self.tool_trace: list[dict[str, Any]] = []
        self.active_tools: dict[str, dict[str, Any]] = {}
        self.recent_entries: list[tuple[str, dict[str, Any]]] = [("", dict(r)) for r in prior_recent if isinstance(r, dict)][-telemetry._RECENT_TOOLS_LIMIT :]
        self.steps_count = max(1, prior_steps + 1)
        self.saw_tool_done, self.last_emit = False, 0.0

    def _sync_cur(self, act: dict[str, Any]) -> None:
        la = list(self.active_tools.values())[-1] if self.active_tools else None
        act["currentTool"] = {"name": la["name"], "preview": la["preview"], "startedAt": la["startedAt"]} if la else None

    def on_text(self, delta: str, now_m: float) -> None:
        if not delta: return
        if self.saw_tool_done: self.steps_count += 1; self.saw_tool_done = False; self.buf.reset_step()
        self.text_chunks.append(delta); self.tracker.on_token_delta(len(delta), now_m=now_m)
        tail = self.buf.append_transcript(delta)
        with self.rt._state_rlock:
            t = self.rt._tasks.get(self.task_id)
            if t:
                act = t["metadata"]["liveActivity"]
                act.update({"lastTextPreview": tail, "lastEventAt": models.now_iso(), "steps": max(int(act.get("steps") or 0), self.steps_count), "streamedChars": self.tracker.streamed_chars})
        if (now_m - self.last_emit) >= 0.4:
            self.last_emit = now_m; self.rt._emit_observer_event("task_progress", {"taskId": self.task_id})

    def on_reasoning(self, delta: str, now_m: float) -> None:
        if not delta: return
        if self.saw_tool_done: self.steps_count += 1; self.saw_tool_done = False; self.buf.reset_step()
        self.tracker.on_token_delta(len(delta), now_m=now_m); self.buf.append_reasoning(delta)
        if (now_m - self.last_emit) >= 0.4:
            self.last_emit = now_m; self.rt._emit_observer_event("task_progress", {"taskId": self.task_id})

    def on_tool_start(self, tc_id: str, name: str, raw_args: Any, now_m: float, *, preview_hint: str = "") -> None:
        self.tracker.on_tool_start(now_m=now_m)
        san = telemetry.sanitize_tool_input(raw_args)
        prev = preview_hint[:80] if preview_hint else telemetry.format_tool_preview(name, san)
        if rem := _extract_remote_ssh_hint(name, raw_args): self.rt.register_worker_remote_ssh(self.worker_name, rem)
        ts = models.now_iso()
        self.active_tools[tc_id] = {"name": name, "preview": prev, "startedAt": ts}
        self.recent_entries.append((tc_id, {"name": name, "preview": prev, "status": "running", "at": ts}))
        self.recent_entries[:] = self.recent_entries[-telemetry._RECENT_TOOLS_LIMIT :]
        ent = {"event": "tool_use", "name": name, "tool_call_id": tc_id, "toolCallId": tc_id, "input": san, "at": ts}
        self.tool_trace.append(ent); self.buf.append_tool_trace(ent)
        with self.rt._state_rlock:
            t = self.rt._tasks.get(self.task_id)
            if t:
                act = t["metadata"]["liveActivity"]
                act.update({"toolCalls": int(act.get("toolCalls") or 0) + 1, "lastTool": name, "lastEventAt": ts, "recentTools": [dict(r) for _, r in self.recent_entries]})
                self._sync_cur(act)
        self.rt._emit_observer_event("task_progress", {"taskId": self.task_id})

    def on_tool_done(self, tc_id: str, name: str, output: str, is_err: bool, dur_ms: int | None, now_m: float, *, raw_args: Any = None) -> None:
        self.tracker.on_tool_end(now_m=now_m)
        if rem := _extract_remote_ssh_hint(name, raw_args, output): self.rt.register_worker_remote_ssh(self.worker_name, rem)
        self.active_tools.pop(tc_id, None); self.saw_tool_done = True
        for i in range(len(self.recent_entries) - 1, -1, -1):
            if (tc_id and self.recent_entries[i][0] == tc_id) or (self.recent_entries[i][1].get("name") == name and self.recent_entries[i][1].get("status") == "running"):
                self.recent_entries[i][1]["status"] = "error" if is_err else "ok"
                if dur_ms is not None: self.recent_entries[i][1]["durationMs"] = dur_ms
                break
        ent = {"event": "tool_result", "name": name, "tool_call_id": tc_id, "toolCallId": tc_id, "is_error": is_err, "duration_ms": dur_ms, "outputPreview": telemetry.sanitize_tool_input(output[:1000]), "at": models.now_iso()}
        self.tool_trace.append(ent); self.buf.append_tool_trace(ent)
        with self.rt._state_rlock:
            t = self.rt._tasks.get(self.task_id)
            if t:
                act = t["metadata"]["liveActivity"]
                act.update({"lastEventAt": models.now_iso(), "recentTools": [dict(r) for _, r in self.recent_entries]})
                self._sync_cur(act)
        self.rt._emit_observer_event("task_progress", {"taskId": self.task_id})


class WorkerExecutor:
    """Executes one worker turn via persistent `hermes-gateway-v1` WS or minimal `win_launcher` fallback."""

    def __init__(self, runtime: Any) -> None:
        self.rt = runtime

    async def execute_turn(self, task_id: str, full_prompt: str, cfg: models.WorkerConfig, resume_session_id: str | None) -> None:
        rt, wname = self.rt, cfg.worker_name or f"{cfg.role}-{task_id[-6:]}"
        wt_path, wt_branch, start_seq = None, None, 0
        with suppress(Exception): start_seq = rt._board.head_seq(await asyncio.to_thread(rt._board.read_board, rt.swarm_id))
        try:
            if cfg.worktree:
                try:
                    wt = await worktree_mod.create_worktree(cfg.workdir or "", wname or task_id)
                    wt_path, wt_branch = wt.worktree_path, wt.branch
                    with rt._state_rlock:
                        if task_id in rt._tasks: rt._tasks[task_id]["metadata"].update({"worktreePath": wt_path, "worktreeBranch": wt_branch})
                    await asyncio.to_thread(rt._board.upsert_member, wname, role=cfg.role, state="working", task_id=task_id, workdir=cfg.workdir, worktree_path=wt_path, worktree_branch=wt_branch, swarm_id=rt.swarm_id)
                    rt._emit_observer_event("task_progress", {"taskId": task_id, "worktreePath": wt_path})
                except Exception as exc:
                    await rt._finalize_failure(task_id, f"Worktree setup failed: {exc}", []); return
            eff_cwd = store.normalize_local_path(wt_path or cfg.workdir) if (wt_path or cfg.workdir) else None
            use_sub = ("_build_hermes_command" in getattr(rt, "__dict__", {})) or (os.environ.get("HERMES_SWARM_FORCE_SUBPROCESS") or "").strip() == "1"
            gwc = None
            if not use_sub and rt._gateway_mgr is not None:
                with suppress(gw_mod.GatewayUnavailableError, gw_mod.GatewayClientError):
                    gwc = await rt._gateway_mgr.get_client(profile=cfg.profile or "default", start=True, timeout=15.0)
            outcome = await (self._run_gateway_turn(gwc, task_id, wname, full_prompt, cfg, resume_session_id, eff_cwd) if gwc is not None else self._run_subprocess_turn(task_id, wname, full_prompt, cfg, resume_session_id, wt_path))
            if outcome is not None:
                await self._finalize_turn(task_id=task_id, worker_name=wname, cfg=cfg, worktree_path=wt_path, worktree_branch=wt_branch, turn_start_seq=start_seq, **outcome)
        except asyncio.CancelledError: raise
        except Exception as exc: await rt._finalize_failure(task_id, f"Failed to run Hermes worker: {exc}", [])
        finally: rt._bg_jobs.pop(task_id, None)

    def _init_turn(self, task_id: str) -> dict[str, Any]:
        with self.rt._state_rlock:
            t = self.rt._tasks.get(task_id) or {}
            md = t.get("metadata") or {}; act = md.get("liveActivity") or {}
            if isinstance(act, dict): act.update({"streamedChars": 0, "turnOutputTokens": 0, "tps": 0.0, "tpsEstimated": False})
            return {"steps": int(act.get("steps") or 0), "recent": list(act.get("recentTools") or []), "out": int((md.get("tokens") or {}).get("output") or 0), "dec_ms": int(act.get("sessionDecodeMs") or act.get("llmActiveMs") or 0), "ctx_lim": int(md.get("contextLimit") or 0), "ctx_id": str(t.get("contextId") or ""), "buf": self.rt._ensure_live_buffer_unlocked(task_id)}

    async def _run_gateway_turn(self, client: gw_mod.GatewayClient, task_id: str, wname: str, full_prompt: str, cfg: models.WorkerConfig, resume_sid: str | None, eff_cwd: str | None) -> dict[str, Any] | None:
        rt, st = self.rt, self._init_turn(task_id)
        tracker = telemetry.TurnTelemetryTracker(prior_output_tokens=st["out"], prior_decode_ms=st["dec_ms"])
        acc = _TurnAccumulator(rt, task_id, wname, st["buf"], tracker, st["steps"], st["recent"])
        ctx_lim = st["ctx_lim"] or telemetry.resolve_context_limit(cfg.model, cfg.provider, cfg.base_url)

        async def _create():
            return await client.create_session(source="cli", safe_mode=False, ignore_user_config=False, cwd=eff_cwd, model=cfg.model, provider=cfg.provider, base_url=cfg.base_url, reasoning=cfg.reasoning, toolsets=cfg.toolsets, skills=cfg.skills, max_turns=cfg.max_turns, run_budget=float(cfg.run_budget_seconds) if cfg.run_budget_seconds else None, yolo=bool(cfg.auto_approve))

        if resume_sid: handle, snap = await client.resume_session(resume_sid, omit_messages=True)
        elif cfg.fork_from and rt.get_worker_gateway_session(cfg.fork_from):
            try:
                br = await client.mutate_session(str(rt.get_worker_gateway_session(cfg.fork_from)), operation="branch", payload={})
                bsid = str(br.get("branched_session_id") or br.get("session_id") or "")
                handle, snap = await (client.resume_session(bsid, omit_messages=True) if bsid else _create())
            except Exception: handle, snap = await _create()
        else: handle, snap = await _create()

        sid, info = handle.session_id, snap.get("info") if isinstance(snap.get("info"), dict) else {}
        im, ip = str(info.get("model") or cfg.model or "").strip() or None, str(info.get("provider") or cfg.provider or "").strip() or None
        if isinstance(info.get("context_length"), int) and info["context_length"] > 0: ctx_lim = int(info["context_length"])
        rt._record_worker_gateway_session(wname, st["ctx_id"], sid, task_id=task_id)

        if rt.http_url:
            smeta = await asyncio.to_thread(store.read_swarm_meta, rt.swarm_id, state_dir=rt._state_dir) or {}
            scid = str(smeta.get("primaryConversationId") or smeta.get("coordinatorConversationId") or "").strip() or None
            try:
                await client.bind_session(sid, swarm_id=rt.swarm_id, agent=wname, role=cfg.role, http_url=rt.http_url, cap_token=rt.mint_worker_cap_token(wname, role=cfg.role), conversation_id=scid, task_id=task_id)
            except gw_mod.GatewayRPCError as exc:
                if not exc.unknown_method: raise

        done_ev, subs, last_u, final_pl = asyncio.Event(), {}, {}, {}

        async def _on_ev(_s: str, ev_type: str, pl: dict[str, Any], _env: dict[str, Any]) -> None:
            nonlocal last_u, final_pl, im, ip, ctx_lim
            now_m = time.monotonic()
            if ev_type == "message.delta": acc.on_text(str(pl.get("text") or ""), now_m)
            elif ev_type in ("reasoning.delta", "thinking.delta", "reasoning.available"): acc.on_reasoning(str(pl.get("text") or ""), now_m)
            elif ev_type == "tool.start": acc.on_tool_start(str(pl.get("tool_id") or models.new_id("tc-")), str(pl.get("name") or "tool"), pl.get("args") if pl.get("args") is not None else pl.get("args_text"), now_m, preview_hint=str(pl.get("preview") or ""))
            elif ev_type == "tool.complete":
                dur = int(round(float(pl["duration_s"]) * 1000.0)) if pl.get("duration_s") is not None else None
                res_s = str(pl.get("result_text") or pl.get("summary") or (json.dumps(pl.get("result")) if isinstance(pl.get("result"), (dict, list)) else (pl.get("result") or "")))
                acc.on_tool_done(str(pl.get("tool_id") or ""), str(pl.get("name") or "tool"), res_s, bool(pl.get("is_error")), dur, now_m, raw_args=pl.get("args"))
            elif ev_type == "session.usage":
                if pl.get("model"): im = str(pl["model"]).strip() or im
                if pl.get("provider"): ip = str(pl["provider"]).strip() or ip
                if isinstance(pl.get("context_length"), int) and pl["context_length"] > 0: ctx_lim = int(pl["context_length"])
                norm = telemetry.normalize_tokens_dict({**pl, **(pl.get("usage") if isinstance(pl.get("usage"), dict) else {})}, context_limit=ctx_lim)
                last_u = norm; met = tracker.compute_metrics(session_output_tokens=norm["output"], now_m=now_m)
                with rt._state_rlock:
                    t = rt._tasks.get(task_id)
                    if t: t["metadata"]["tokens"] = norm; t["metadata"]["contextLimit"] = ctx_lim; t["metadata"]["liveActivity"].update({**met, "lastEventAt": models.now_iso()})
                rt._emit_observer_event("task_progress", {"taskId": task_id})
            elif ev_type.startswith("subagent."): await self._handle_gw_subagent(wname, task_id, cfg, ev_type, pl, subs)
            elif ev_type == "message.complete": tracker.on_turn_end(now_m=now_m); final_pl = dict(pl); done_ev.set()
            elif ev_type == "gateway.disconnected": tracker.on_turn_end(now_m=now_m); final_pl = {"status": "error", "error": str(pl.get("error") or "Gateway disconnected")}; done_ev.set()

        client.register_listener(sid, _on_ev)
        try:
            await client.submit_prompt(sid, full_prompt)
            bgt = float(int(cfg.run_budget_seconds) + 15) if (cfg.run_budget_seconds and int(cfg.run_budget_seconds) > 0) else None
            try: await (asyncio.wait_for(done_ev.wait(), timeout=bgt) if bgt is not None else done_ev.wait())
            except asyncio.TimeoutError:
                await client.abort_and_kill_session(sid, reason="run_budget_exceeded", detach=False, remote_ssh=rt.pop_worker_remote_ssh(wname))
                await rt._finalize_failure(task_id, f"Worker exceeded run_budget_seconds={int(cfg.run_budget_seconds or 0)}s.", []); return None
        finally:
            client.unregister_listener(sid, _on_ev); rt.pop_worker_remote_ssh(wname)

        raw_u = (final_pl.get("usage") if isinstance(final_pl.get("usage"), dict) else {}) or last_u
        if not raw_u:
            with suppress(Exception): raw_u = await client.get_session_stats(sid)
        with rt._state_rlock:
            prior_gw_tokens = dict(((rt._tasks.get(task_id) or {}).get("metadata") or {}).get("tokens") or {})
        toks = _reconcile_turn_tokens(raw_u, last_u if raw_u is not last_u else {}, prior_tokens=prior_gw_tokens, ctx_limit=ctx_lim)
        met = tracker.compute_metrics(session_output_tokens=toks["output"])
        err = str(final_pl.get("error") or final_pl.get("failure_reason") or "")
        rc = 0 if (str(final_pl.get("status") or "complete").lower() == "complete" and not err) else 1
        return {"hermes_session_id": sid, "final_text": str(final_pl.get("text") or "") or "".join(acc.text_chunks), "rc": rc, "err_msg": err, "stderr_lines": [], "tool_trace": acc.tool_trace, "recent_entries": acc.recent_entries, "steps_count": acc.steps_count, "tokens_out": toks, "cost_usd": None, "final_model": im, "final_provider": ip, "ctx_limit": ctx_lim, "metrics": met, "raw_duration_ms": met["elapsedMs"]}

    async def _handle_gw_subagent(self, wname: str, task_id: str, cfg: models.WorkerConfig, ev_type: str, pl: dict[str, Any], subs: dict[str, dict[str, Any]]) -> None:
        sk = str(pl.get("subagent_id") or pl.get("delegation_id") or pl.get("child_session_id") or f"sub-{pl.get('task_index', 0)}")
        sm = pl.get("model") or cfg.model; cl = telemetry.resolve_context_limit(sm, None, None) if sm else 0
        rec = subs.get(sk) or {**models.new_subagent_record(sk, parent_worker=wname, parent_task_id=task_id, label=str(pl.get("goal") or "subagent")[:80], state="working", model=sm), "name": sk, "task": str(pl.get("goal") or "subagent")[:120], "status": "working", "steps": 1, "toolCalls": 0, "recentTools": []}
        if pl.get("child_session_id"): rec["sessionId"] = str(pl["child_session_id"])
        if pl.get("tool_count") is not None: rec["toolCalls"] = max(int(rec.get("toolCalls") or 0), int(pl["tool_count"]))
        if pl.get("tool_name"): rec["recentTools"] = [*list(rec.get("recentTools") or []), {"name": str(pl["tool_name"]), "preview": "", "status": "ok"}][-telemetry._SUBAGENT_RECENT_TOOLS_LIMIT :]
        if any(pl.get(k) is not None for k in ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens")): rec["tokens"] = telemetry.normalize_tokens_dict(pl, context_limit=cl)
        if pl.get("duration_seconds") is not None:
            el = max(0, int(float(pl["duration_seconds"]) * 1000)); rec["elapsedMs"], rec["tps"] = el, telemetry.compute_tps(int((rec.get("tokens") or {}).get("output") or 0), el)
        if ev_type == "subagent.complete":
            rec["state"] = rec["status"] = "failed" if str(pl.get("status") or "completed").lower() in ("failed", "error") else "done"
            rec["summary"] = str(pl.get("summary") or "")[:240]
        rec = telemetry.normalize_subagent_record(rec, context_limit=cl, included_in_parent=False); subs[sk] = rec
        if ev_type in ("subagent.start", "subagent.spawn_requested", "subagent.complete"):
            with suppress(Exception): await asyncio.to_thread(self.rt._board.upsert_subagents, wname, [rec], swarm_id=self.rt.swarm_id)

    async def _run_subprocess_turn(self, task_id: str, wname: str, full_prompt: str, cfg: models.WorkerConfig, resume_sid: str | None, wt_path: str | None) -> dict[str, Any] | None:
        rt, sdir, st = self.rt, self.rt._paths().swarm_dir, self._init_turn(task_id)
        sdir.mkdir(parents=True, exist_ok=True); ppath = sdir / f"prompt-{task_id}.txt"
        prior_out = st["out"]
        if resume_sid:
            pt, _, _ = await asyncio.to_thread(transcripts.query_hermes_session_stats, resume_sid, model=cfg.model, provider=cfg.provider, base_url=cfg.base_url)
            if pt: prior_out = max(prior_out, int(pt.get("output") or 0))
        tracker = telemetry.TurnTelemetryTracker(prior_output_tokens=prior_out, prior_decode_ms=st["dec_ms"])
        acc = _TurnAccumulator(rt, task_id, wname, st["buf"], tracker, st["steps"], st["recent"])
        ctx_lim = st["ctx_lim"] or telemetry.resolve_context_limit(cfg.model, cfg.provider, cfg.base_url)
        await asyncio.to_thread(ppath.write_text, full_prompt, encoding="utf-8")
        cmd, cwd = rt._build_hermes_command(cfg, resume_session_id=resume_sid, query_file=str(ppath), effective_workdir=wt_path)
        smeta = await asyncio.to_thread(store.read_swarm_meta, rt.swarm_id, state_dir=rt._state_dir) or {}
        sconv = str(smeta.get("primaryConversationId") or smeta.get("coordinatorConversationId") or "").strip()
        tf = rt._token_file_provider() if rt._token_file_provider else None
        extra = {"HERMES_A2A_STATE_DIR": str(rt._board.state_dir), "HERMES_A2A_SWARM_ID": rt.swarm_id, "HERMES_A2A_SWARM_BOARD_DIR": str(sdir), "HERMES_A2A_TASK_ID": task_id, "HERMES_A2A_CONTEXT_ID": st["ctx_id"], "HERMES_A2A_WORKER_ROLE": str(cfg.role or "worker"), "HERMES_A2A_WORKER_NAME": wname, "HERMES_SWARM_ID": rt.swarm_id, "HERMES_SWARM_AGENT": wname, "HERMES_SWARM_ROLE": str(cfg.role or "worker"), "HERMES_SWARM_BOARD_DIR": str(sdir), "HERMES_SWARM_CAP_TOKEN": rt.mint_worker_cap_token(wname, role=cfg.role)}
        if rt.http_url: extra["HERMES_A2A_HTTP_URL"] = extra["HERMES_SWARM_HTTP_URL"] = str(rt.http_url)
        if tf is not None: extra["HERMES_A2A_TOKEN_FILE"] = extra["HERMES_SWARM_TOKEN_FILE"] = str(tf)
        if sconv: extra["HERMES_SWARM_CONVERSATION_ID"] = sconv
        if cfg.auto_approve and not resume_sid: extra["HERMES_YOLO_MODE"] = "1"
        env = win_launcher.build_worker_subprocess_env(extra=extra)

        stderr_lines, res_ev, hsid, im, subs, smono, proc = [], None, resume_sid or "", cfg.model or "", {}, {}, None
        try:
            proc = await win_launcher.spawn_hermes_subprocess(cmd, cwd=cwd, env=env, stream_limit=_SUBPROCESS_STREAM_LIMIT)
            rt._procs[task_id] = proc
            async def _rerr():
                nonlocal hsid
                assert proc and proc.stderr
                async for rl, _ in _iter_stream_lines(proc.stderr):
                    ln = rl.decode("utf-8", errors="replace").strip()
                    if not ln: continue
                    stderr_lines.append(ln)
                    if len(stderr_lines) > 60: del stderr_lines[:-60]
                    if ln.startswith(("Session: ", "session_id: ")) and not hsid and ln.split(":", 1)[1].strip():
                        hsid = ln.split(":", 1)[1].strip()
                        with rt._state_rlock:
                            if task_id in rt._tasks: rt._tasks[task_id]["metadata"]["liveActivity"]["hermesSessionId"] = hsid
            async def _rout():
                nonlocal res_ev, hsid, im
                assert proc and proc.stdout
                async for rl, trunc in _iter_stream_lines(proc.stdout):
                    ln = rl.decode("utf-8", errors="replace").strip()
                    if not ln or trunc: continue
                    try: ev = json.loads(ln)
                    except json.JSONDecodeError: acc.text_chunks.append(ln + "\n"); continue
                    if not isinstance(ev, dict): continue
                    et, nm = str(ev.get("type") or ""), time.monotonic()
                    if et == "system" and ev.get("subtype") == "init":
                        hsid, im = str(ev.get("session_id") or hsid), str(ev.get("model") or im)
                        with rt._state_rlock:
                            if task_id in rt._tasks:
                                rt._tasks[task_id]["metadata"]["liveActivity"]["hermesSessionId"] = hsid or None
                                if im: rt._tasks[task_id]["metadata"]["liveActivity"]["model"] = im
                    elif et in ("thinking", "reasoning", "thought"): acc.on_reasoning(str(ev.get("text") or ev.get("thinking") or ev.get("reasoning") or ev.get("thought") or ""), nm)
                    elif et == "text": acc.on_text(str(ev.get("text") or ""), nm)
                    elif et == "tool_use":
                        tn, tid = str(ev.get("name") or "tool"), str(ev.get("tool_call_id") or models.new_id("tc-"))
                        acc.on_tool_start(tid, tn, ev.get("input"), nm)
                        if tn == "delegate_task": await self._rec_deleg_start(wname, task_id, cfg, tid, ev.get("input"), subs, smono)
                    elif et == "tool_result":
                        tn, tid, ie = str(ev.get("name") or "tool"), str(ev.get("tool_call_id") or ""), bool(ev.get("is_error"))
                        dur, out_r = int(ev.get("duration_ms") or 0) or None, str(ev.get("output") or "")
                        acc.on_tool_done(tid, tn, out_r, ie, dur, nm)
                        if tn == "delegate_task": await self._rec_deleg_done(wname, task_id, cfg, tid, out_r, ie, dur or 0, subs, smono)
                    elif et == "result":
                        tracker.on_turn_end(now_m=nm); acc.active_tools.clear(); res_ev = ev; hsid = str(ev.get("session_id") or hsid)
            te, to = asyncio.create_task(_rerr()), asyncio.create_task(_rout())
            try:
                if cfg.run_budget_seconds and int(cfg.run_budget_seconds) > 0:
                    try: await asyncio.wait_for(asyncio.gather(te, to), timeout=float(int(cfg.run_budget_seconds) + 15)); rc = await proc.wait()
                    except asyncio.TimeoutError:
                        await win_launcher.kill_process_tree(proc)
                        await rt._finalize_failure(task_id, f"Worker exceeded run_budget_seconds={int(cfg.run_budget_seconds)}s.", stderr_lines); return None
                else: await asyncio.gather(te, to); rc = await proc.wait()
            finally:
                for p in (te, to):
                    if not p.done(): p.cancel()
                await asyncio.gather(te, to, return_exceptions=True)
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                with suppress(Exception): await win_launcher.kill_process_tree(proc)
            raise
        finally:
            rt._procs.pop(task_id, None)
            with suppress(OSError): ppath.unlink(missing_ok=True)

        db_t, db_c, db_x = (await asyncio.to_thread(transcripts.query_hermes_session_stats, hsid, model=im or cfg.model, provider=cfg.provider, base_url=cfg.base_url)) if hsid else ({}, None, {})
        if hsid and int((db_t or {}).get("cachedInput") or 0) == 0:
            await asyncio.sleep(0.15)
            db_t2, db_c2, db_x2 = await asyncio.to_thread(transcripts.query_hermes_session_stats, hsid, model=im or cfg.model, provider=cfg.provider, base_url=cfg.base_url)
            if db_t2: db_t = db_t2
            if db_c is None and db_c2 is not None: db_c = db_c2
            if db_x2: db_x = db_x2
        fm = str(im or db_x.get("model") or cfg.model or "").strip() or None
        fp = str(db_x.get("billingProvider") or db_x.get("gatewayProvider") or cfg.provider or "").strip() or None
        cf = telemetry.resolve_context_limit(fm, fp, cfg.base_url) or ctx_lim
        with rt._state_rlock:
            prior_sub_tokens = dict(((rt._tasks.get(task_id) or {}).get("metadata") or {}).get("tokens") or {})
        toks = _reconcile_turn_tokens(dict((res_ev or {}).get("tokens") or {}), db_t, prior_tokens=prior_sub_tokens, ctx_limit=cf)
        cost: float | None = None
        for ck in ("cost_usd", "total_cost_usd"):
            if (res_ev or {}).get(ck) is not None:
                with suppress(Exception): cost = round(float((res_ev or {})[ck]), 6); break
        if cost == 0.0 and ((fp or "").lower() == "custom" or db_c is None): cost = None
        cost = cost if cost is not None else db_c
        rd = (res_ev or {}).get("duration_ms")
        met = tracker.compute_metrics(session_output_tokens=toks["output"], elapsed_ms=max(0, int(rd)) if isinstance(rd, (int, float)) else None)
        return {"hermes_session_id": hsid, "final_text": str((res_ev or {}).get("text") or "") or "".join(acc.text_chunks), "rc": int((res_ev or {}).get("exit_code", rc or 0)), "err_msg": str((res_ev or {}).get("error") or ""), "stderr_lines": stderr_lines, "tool_trace": acc.tool_trace, "recent_entries": acc.recent_entries, "steps_count": acc.steps_count, "tokens_out": toks, "cost_usd": cost, "final_model": fm, "final_provider": fp, "ctx_limit": cf, "metrics": met, "raw_duration_ms": rd}

    async def _rec_deleg_start(self, wname: str, tid: str, cfg: models.WorkerConfig, tcid: str, raw_in: Any, subs: dict[str, dict[str, Any]], smono: dict[str, float]) -> None:
        if isinstance(raw_in, dict) and str(raw_in.get("action") or "").strip().lower() in ("list", "status", "check", "cancel"): return
        items = raw_in.get("tasks") if (isinstance(raw_in, dict) and isinstance(raw_in.get("tasks"), list)) else [raw_in if isinstance(raw_in, dict) else {}]
        recs = []
        for idx, it in enumerate(items):
            if not isinstance(it, dict): continue
            sid = tcid if len(items) == 1 else f"{tcid}-{idx + 1}"; g = str(it.get("goal") or it.get("task") or "delegate_task")[:120]
            rec = telemetry.normalize_subagent_record({**models.new_subagent_record(sid, parent_worker=wname, parent_task_id=tid, label=g[:80], state="working", model=it.get("model") or cfg.model), "name": f"subagent-{idx + 1}" if len(items) > 1 else "subagent", "task": g, "status": "working", "steps": 1, "toolCalls": 0, "recentTools": []}, included_in_parent=False)
            subs[sid] = rec; smono[sid] = time.monotonic(); recs.append(rec)
        if recs:
            with suppress(Exception): await asyncio.to_thread(self.rt._board.upsert_subagents, wname, recs, swarm_id=self.rt.swarm_id)

    async def _rec_deleg_done(self, wname: str, tid: str, cfg: models.WorkerConfig, tcid: str, out_raw: str, is_err: bool, dur: int, subs: dict[str, dict[str, Any]], smono: dict[str, float]) -> None:
        matched = [k for k in subs if k == tcid or k.startswith(f"{tcid}-")]
        if not matched: return  # e.g. delegate_task(action="list") creates 0 subagents
        parsed, def_st, upd = _parse_delegate_task_results(out_raw), "failed" if is_err else "done", []
        for idx, sid in enumerate(matched):
            rec, pr = subs[sid], parsed[idx] if idx < len(parsed) else None
            st = "failed" if (pr and str(pr.get("status") or "").lower() in ("failed", "error")) else def_st
            el = max(0, dur or int((time.monotonic() - smono.get(sid, time.monotonic())) * 1000))
            rec.update({"state": st, "status": st, "elapsedMs": max(int(rec.get("elapsedMs") or 0), el), "summary": str((pr or {}).get("summary") or out_raw)[:240], "updatedAt": models.now_iso()})
            if isinstance(pr, dict) and isinstance(pr.get("tokens"), dict): rec["tokens"] = pr["tokens"]
            if isinstance(pr, dict) and pr.get("api_calls"): rec["steps"] = max(int(rec.get("steps") or 0), int(pr["api_calls"]))
            if isinstance(pr, dict) and pr.get("duration_seconds") is not None:
                el_sub = max(0, int(round(float(pr["duration_seconds"]) * 1000.0)))
                rec["elapsedMs"] = el_sub
                rec["tps"] = telemetry.compute_tps(int((rec.get("tokens") or {}).get("output") or 0), el_sub)
            if isinstance(pr, dict) and isinstance(pr.get("tool_trace"), list):
                rec["toolCalls"] = max(int(rec.get("toolCalls") or 0), len(pr["tool_trace"]))
                rec["recentTools"] = [
                    {"name": str(x.get("tool") or x.get("name") or "tool"), "preview": telemetry.format_tool_preview(str(x.get("tool") or ""), x.get("input_summary")), "status": str(x.get("status") or "ok"), "durationMs": int(x.get("duration_ms") or 0)}
                    for x in pr["tool_trace"][-telemetry._SUBAGENT_RECENT_TOOLS_LIMIT :] if isinstance(x, dict)
                ]
            rec = telemetry.normalize_subagent_record(rec, included_in_parent=False); subs[sid] = rec; upd.append(rec)
        if upd:
            with suppress(Exception): await asyncio.to_thread(self.rt._board.upsert_subagents, wname, upd, swarm_id=self.rt.swarm_id)

    async def _finalize_turn(self, *, task_id: str, worker_name: str, cfg: models.WorkerConfig, worktree_path: str | None, worktree_branch: str | None, turn_start_seq: int, hermes_session_id: str, final_text: str, rc: int, err_msg: str, stderr_lines: list[str], tool_trace: list[dict[str, Any]], recent_entries: list[tuple[str, dict[str, Any]]], steps_count: int, tokens_out: dict[str, Any], cost_usd: float | None, final_model: str | None, final_provider: str | None, ctx_limit: int, metrics: dict[str, Any], raw_duration_ms: Any) -> None:
        rt = self.rt
        wt_diff = await worktree_mod.capture_worktree_summary(worktree_path) if worktree_path else {}
        async with rt._async_lock:
            with rt._state_rlock:
                task = rt._tasks.get(task_id)
                if not task: return
                if (task.get("status") or {}).get("state") == models.TaskState.CANCELED.value or rt._is_worker_killed(worker_name):
                    kt = models.now_iso()
                    if (task.get("status") or {}).get("state") not in models.TERMINAL_STATES:
                        task["status"] = {"state": models.TaskState.CANCELED.value, "message": models.new_message("ROLE_AGENT", [models.text_part("Killed by coordinator.")], context_id=task["contextId"], task_id=task_id), "timestamp": kt}
                    act_k = (task.get("metadata") or {}).get("liveActivity")
                    if isinstance(act_k, dict):
                        act_k.update({"currentTool": None, "endedAt": act_k.get("endedAt") or kt, "recentTools": [{**r, "status": "error"} if isinstance(r, dict) and r.get("status") == "running" else r for r in (act_k.get("recentTools") or [])]})
                    rt._last_active_worker_count = rt._count_active_workers_unlocked()
                    ev = rt._events.pop(task_id, None)
                    if ev: ev.set()
                    rt._publish_stream_event(task_id, None); rt._emit_observer_event("task_updated", {"taskId": task_id, "state": models.TaskState.CANCELED.value}); return

                if hermes_session_id: rt._context_sessions[task["contextId"]] = hermes_session_id
                if rc == 3 or any(ln.lstrip().startswith("[INPUT_REQUIRED]") for ln in final_text.splitlines()):
                    state, pmsg = models.TaskState.INPUT_REQUIRED.value, final_text or err_msg or "Hermes worker requested additional input."
                elif rc == 0 and not err_msg: state, pmsg = models.TaskState.COMPLETED.value, "Task completed."
                else:
                    state = models.TaskState.FAILED.value
                    re_err = [l for l in stderr_lines if not l.startswith(("Session: ", "session_id: "))]
                    pmsg = err_msg or "\n".join(re_err[-8:]) or f"Hermes exited with code {rc}."

                tnum = max(1, sum(1 for m in (task.get("history") or []) if isinstance(m, dict) and m.get("role") == "ROLE_USER"))
                pres = []
                for pa in task.get("artifacts") or []:
                    if not isinstance(pa, dict): continue
                    ac, an = dict(pa), str(pa.get("name") or "")
                    if an in ("response", "tool_trace", "usage_and_session", "worktree_diff"):
                        pm = dict(ac.get("metadata") or {}); pt = pm.get("turn") or max(1, tnum - 1)
                        pm.setdefault("originalName", an); pm.setdefault("turn", pt); ac["metadata"], ac["name"] = pm, f"{an}_turn_{pt}"
                    pres.append(ac)
                narts = []
                if final_text: narts.append(models.new_artifact("response", [models.text_part(final_text)], description="Final text output from Hermes worker", metadata={"turn": tnum}))
                if tool_trace: narts.append(models.new_artifact("tool_trace", [models.data_part({"toolCalls": len([x for x in tool_trace if x.get("event") == "tool_use"]), "events": tool_trace})], description="Structured tool trace", metadata={"turn": tnum}))
                if worktree_path and (wt_diff.get("status") or wt_diff.get("diffStat")): narts.append(models.new_artifact("worktree_diff", [models.data_part({"worktreePath": worktree_path, "worktreeBranch": worktree_branch, **wt_diff})], description="Worktree git diff", metadata={"turn": tnum}))
                narts.append(models.new_artifact("usage_and_session", [models.data_part({"hermesSessionId": hermes_session_id or None, "model": final_model, "provider": final_provider, "exitCode": rc, "tokens": tokens_out, "costUsd": cost_usd, "durationMs": raw_duration_ms, "workdir": cfg.workdir, "worktree": cfg.worktree, "worktreePath": worktree_path, "worktreeBranch": worktree_branch, "worktreeDiffStat": wt_diff.get("diffStat") if worktree_path else None, "turn": tnum})], description="Usage and session metadata", metadata={"turn": tnum}))
                md = task["metadata"]
                if final_model: md["resolvedModel"] = final_model; md.setdefault("workerConfig", {})["model"] = md.get("workerConfig", {}).get("model") or final_model
                if final_provider: md["resolvedProvider"] = final_provider; md.setdefault("workerConfig", {})["provider"] = md.get("workerConfig", {}).get("provider") or final_provider
                tokens_out = _reconcile_turn_tokens(tokens_out, {}, prior_tokens=md.get("tokens") if isinstance(md.get("tokens"), dict) else None, ctx_limit=ctx_limit)
                md.update({"contextLimit": ctx_limit, "tokens": tokens_out})
                if cost_usd is not None: md["costUsd"] = cost_usd
                if worktree_path:
                    md.update({"worktreePath": worktree_path, "worktreeBranch": worktree_branch})
                    if wt_diff.get("diffStat"): md["worktreeDiffStat"] = wt_diff["diffStat"]
                dts = models.now_iso()
                task["artifacts"] = [*pres, *narts]
                task.setdefault("history", []).append(models.new_message("ROLE_AGENT", [models.text_part(final_text or pmsg)], context_id=task["contextId"], task_id=task_id))
                task["status"] = {"state": state, "message": models.new_message("ROLE_AGENT", [models.text_part(pmsg if state != models.TaskState.COMPLETED.value else "Completed")], context_id=task["contextId"], task_id=task_id), "timestamp": dts}
                act = md["liveActivity"]; act.update(metrics)
                act.update({"hermesSessionId": hermes_session_id or act.get("hermesSessionId"), "currentTool": None, "steps": max(int(act.get("steps") or 0), steps_count), "recentTools": [{**r, "status": "error" if state == models.TaskState.FAILED.value else "ok"} if r.get("status") == "running" else dict(r) for _, r in recent_entries[-telemetry._RECENT_TOOLS_LIMIT :]]})
                if state in models.TERMINAL_STATES: act["endedAt"] = dts
                if state == models.TaskState.FAILED.value:
                    es = (err_msg or pmsg or "")[:300]; act["lastError"] = es
                    md["failure"] = {"kind": "quota" if (QUOTA_RE.search(es) or any(QUOTA_RE.search(s) for s in stderr_lines[-10:])) else "error", "text": es, "since": dts}
                    if stderr_lines: md["stderrTail"] = stderr_lines[-10:]
                tcopy = dict(task)
            done_ev = rt._events.pop(task_id, None) if state in models.TERMINAL_STATES else rt._events.get(task_id)

        await rt._persist_task_async(tcopy)
        rt._publish_stream_event(task_id, {"statusUpdate": {"taskId": task_id, "contextId": tcopy["contextId"], "status": tcopy["status"]}})
        rt._publish_stream_event(task_id, None)
        try:
            rstate = "input_required" if state == models.TaskState.INPUT_REQUIRED.value else ("waiting" if state == models.TaskState.COMPLETED.value else "failed")
            with suppress(Exception):
                await asyncio.to_thread(rt._board.upsert_member, worker_name, role=cfg.role, state=rstate, task_id=task_id, context_id=tcopy["contextId"], session_id=hermes_session_id or None, model=final_model, provider=final_provider, workdir=cfg.workdir, worktree_path=worktree_path, worktree_branch=worktree_branch, swarm_id=rt.swarm_id)
                if (str(cfg.role or "").strip().lower() == "narrator" or worker_name.lower().startswith("narrator")) and state in (models.TaskState.COMPLETED.value, models.TaskState.INPUT_REQUIRED.value):
                    ch = rt._board.head_seq(await asyncio.to_thread(rt._board.read_board, rt.swarm_id))
                    if ch > 0: await asyncio.to_thread(rt._board.mark_member_read, worker_name, ch, swarm_id=rt.swarm_id)
            rlow = str(cfg.role or "worker").strip().lower()
            if state == models.TaskState.COMPLETED.value and rc == 0 and rlow not in _SILENT_BRIDGE_EXEMPT and not worker_name.lower().startswith(("narrator", "monitor")) and not rt._is_worker_killed(worker_name) and final_text.strip():
                await self._bridge_silent(worker_name, cfg.role, task_id, tcopy["contextId"], turn_start_seq, final_text)
            elif state in (models.TaskState.FAILED.value, models.TaskState.INPUT_REQUIRED.value) and not rt._is_worker_killed(worker_name):
                alert_text = (err_msg or final_text or pmsg or "").strip()
                await rt._post_terminal_alert_if_unposted(
                    task_id=task_id,
                    worker_name=worker_name,
                    worker_role=rlow,
                    state=state,
                    error_text=alert_text,
                    context_id=tcopy["contextId"],
                    turn_start_seq=turn_start_seq,
                )
            if state != models.TaskState.CANCELED.value and not rt._is_worker_killed(worker_name):
                with suppress(Exception): await rt._router.flush_pending_for_worker(rt.swarm_id, worker_name)
            rt._emit_observer_event("task_updated", {"taskId": task_id, "state": state, "worker": worker_name})
            rt._emit_task_wake_if_needed(task_id=task_id, worker_name=worker_name, worker_role=rlow, state=state, error_text=err_msg or (pmsg if state == models.TaskState.FAILED.value else ""))
        finally:
            if done_ev: done_ev.set()

    async def _bridge_silent(self, wname: str, role: str, task_id: str, ctx_id: str, start_seq: int, text: str) -> None:
        with suppress(Exception):
            b = await asyncio.to_thread(self.rt._board.read_board, self.rt.swarm_id)
            if str(b.get("lifecycle") or "active") != "active": return
            if any(isinstance(m, dict) and int(m.get("seq") or 0) > start_seq and not isinstance(m.get("control"), dict) and str(m.get("sender") or "").strip().lower() == wname.lower() for m in (b.get("messages") or [])):
                return
            fl = next((ln.strip() for ln in text.splitlines() if ln.strip()), text.strip())
            await asyncio.to_thread(self.rt._board.post_message, sender=wname, sender_role=role, msg_type="post", summary=f"@coordinator [done] {fl[:180]}", details=text[:4000], task_id=task_id, context_id=ctx_id, swarm_id=self.rt.swarm_id)
