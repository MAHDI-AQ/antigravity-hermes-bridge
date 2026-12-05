"""O(1) incremental byte-offset Antigravity transcript tailer and shared read-only SQLite state.db reader."""

from __future__ import annotations

import atexit, bisect, json, math, os, re, sqlite3, tempfile, threading, time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import board as board_mod, models, store, telemetry

COORDINATOR_STALE_MS, COORDINATOR_RUNNING_STALE_MS = 60_000, 120_000
_TRANSCRIPT_CACHE_MAX, _BRAIN_ROOTS_TTL_S, _BOUNDARY_SIG_LEN = 64, 5.0, 64
_TERMINAL_STATUSES = frozenset({"DONE", "COMPLETED", "ERROR", "INVALID", "CANCELED", "CANCELLED", "STOPPED", "FAILED"})
_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_COMP_AT_RE = re.compile(r"^Completed At:\s*(\S+)", re.MULTILINE)
_SUB_CID_RE = re.compile(r'"conversationId"\s*:\s*"([A-Za-z0-9_-]{4,128})"')
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")

_TRANSCRIPT_CACHE_LOCK, _BRAIN_ROOTS_LOCK = threading.Lock(), threading.Lock()
_TRANSCRIPT_PARSE_CACHE: OrderedDict[tuple[str, int, int, int], dict[str, Any]] = OrderedDict()
_TRANSCRIPT_SUMMARY_CACHE: OrderedDict[tuple[str, int, int, int], dict[str, Any]] = OrderedDict()
_TRANSCRIPT_PATH_KEYS: dict[str, tuple[str, int, int, int]] = {}
_TAIL_STATES: OrderedDict[str, "_TranscriptTailState"] = OrderedDict()
_BRAIN_ROOTS_CACHE: tuple[tuple[str, str], float, list[Path]] | None = None
_SQLITE_SCHEMA_CACHE: OrderedDict[tuple[str, str], tuple[int, set[str]]] = OrderedDict()
_SQLITE_SCHEMA_CACHE_LOCK = threading.Lock()
_COMMITTED_TC_CACHE: OrderedDict[tuple[str, str, int], tuple[int, int, set[str], set[str]]] = OrderedDict()
_COMMITTED_TC_CACHE_LOCK = threading.Lock()
_RO_POOL_LOCK, _RO_DB_TLS, _ALL_POOLED_CONS = threading.Lock(), threading.local(), []


def _norm_path_key(p: Path) -> str:
    try: return os.path.normcase(str(p.resolve()))
    except OSError: return os.path.normcase(str(p))


def _safe_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)): return raw
    if not isinstance(raw, str) or not raw.strip(): return default
    try: p = json.loads(raw); return p if isinstance(p, type(default)) else default
    except Exception: return default


def _normalize_epoch_ms(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool): return None
    if isinstance(raw, (int, float)):
        v = float(raw); return (int(round(v * 1000.0)) if v < 1e11 else int(round(v))) if (math.isfinite(v) and v > 0.0) else None
    if isinstance(raw, str) and (s := raw.strip()):
        try:
            v = float(s)
            if math.isfinite(v) and v > 0.0: return int(round(v * 1000.0)) if v < 1e11 else int(round(v))
        except ValueError: pass
        try:
            e = datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
            return int(round(e * 1000.0)) if (math.isfinite(e) and e > 0.0) else None
        except Exception: return None
    return None


def _normalize_member_history_state(raw_state: Any, *, killed: bool = False, task_state: Any = None) -> str:
    if killed: return "killed"
    def _n(val: Any) -> str:
        s = str(val or "").strip().lower()
        if not s: return ""
        if s == "killed": return "killed"
        if s in ("working", "running", "active", "submitted", "task_state_working", "task_state_submitted"): return "working"
        if s in ("failed", "error", "rejected", "canceled", "cancelled", "task_state_failed", "task_state_rejected", "task_state_canceled", "task_state_cancelled"): return "failed"
        return "waiting"
    ms, ts = _n(raw_state), _n(task_state)
    if ms == "killed" or ts == "killed": return "killed"
    if ts == "working": return "working"
    return ts if (ts in ("failed", "waiting") and ms == "working") else (ms or ts or "waiting")


def resolve_antigravity_brain_roots() -> list[Path]:
    global _BRAIN_ROOTS_CACHE
    esig, now_m = ((os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip(), (os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR") or "").strip()), time.monotonic()
    with _BRAIN_ROOTS_LOCK:
        if _BRAIN_ROOTS_CACHE is not None and _BRAIN_ROOTS_CACHE[0] == esig and (now_m - _BRAIN_ROOTS_CACHE[1]) < _BRAIN_ROOTS_TTL_S: return list(_BRAIN_ROOTS_CACHE[2])
    cands: list[Path] = []
    if esig[0] and (ab := Path(store.normalize_local_path(esig[0])) / "brain").is_dir():
        with _BRAIN_ROOTS_LOCK: _BRAIN_ROOTS_CACHE = (esig, now_m, [ab])
        return [ab]
    if esig[1]:
        for par in [cur := Path(store.normalize_local_path(esig[1])), *cur.parents]:
            if par.name == "sidecar_data": cands.append(par.parent / "brain"); break
    groot = Path.home() / ".gemini"; cands.append(groot / "antigravity" / "brain")
    if groot.is_dir():
        try: cands.extend(ch / "brain" for ch in sorted(groot.iterdir()) if ch.is_dir() and (ch / "brain") not in cands)
        except OSError: pass
    dedup, seen = [], set()
    for c in cands:
        if (k := _norm_path_key(c)) not in seen: seen.add(k); dedup.append(c)
    with _BRAIN_ROOTS_LOCK: _BRAIN_ROOTS_CACHE = (esig, now_m, list(dedup))
    return dedup


def _discover_coordinator_subagent_candidates(primary_cid: str | None) -> list[str]:
    pcid = str(primary_cid or "").strip()
    if not pcid or not _CONV_ID_RE.match(pcid): return []
    found: list[str] = []
    for root in resolve_antigravity_brain_roots():
        if (sd := root / pcid / ".system_generated" / "subagents").is_dir():
            try:
                for f in sorted(sd.glob("*.json")):
                    cid = str(_safe_json(f.read_text(encoding="utf-8", errors="replace"), {}).get("conversationId") or f.stem).strip()
                    if cid and cid not in found: found.append(cid)
            except OSError: pass
    return found


def validate_coordinator_conversation_id(ccid: str, primary_cid: str | None = None) -> tuple[bool, str | None]:
    c = str(ccid or "").strip()
    if not c: return False, "`coordinator_conversation_id` is required for action='bind_coordinator'."
    if ".." in c or "/" in c or "\\" in c or not _CONV_ID_RE.match(c): return False, f"Invalid `coordinator_conversation_id` {c!r}."
    if (os.environ.get("HERMES_A2A_SKIP_BRAIN_CHECK") or "").strip() == "1" or not (roots := [r for r in resolve_antigravity_brain_roots() if r.is_dir()]): return True, None
    cp = str(primary_cid or "").strip() or None
    for root in roots:
        if (store.is_path_within(root / c, [root]) and (root / c).is_dir()) or (cp and _CONV_ID_RE.match(cp) and store.is_path_within(sf := root / cp / ".system_generated" / "subagents" / f"{c}.json", [root]) and sf.is_file()):
            return True, None
    if not (cp and _CONV_ID_RE.match(cp) and any((r / cp).is_dir() for r in roots)): return True, None
    cands = _discover_coordinator_subagent_candidates(cp)
    return False, f"Coordinator conversationId '{c}' was not found in local Antigravity brain directory ({roots[0]})." + (f" Valid subagent conversationIds for {cp}: {cands}." if cands else "")


def resolve_or_heal_antigravity_conversation_id(cid: str, parent_cid: str | None = None, *, allow_single_candidate: bool = True) -> tuple[bool, str, str | None, str | None]:
    c = str(cid or "").strip(); ok, err = validate_coordinator_conversation_id(c, parent_cid)
    if ok: return True, c, None, None
    cp = str(parent_cid or "").strip() or None
    if cp and _CONV_ID_RE.match(c):
        cands = list(dict.fromkeys([*_discover_coordinator_subagent_candidates(cp), *(str(ch.get("conversationId") or "").strip() for ch in discover_antigravity_child_members(cp) if str(ch.get("conversationId") or "").strip())]))
        if cands:
            li, blen, bmatch = c.lower(), 0, []
            for cand in cands:
                pref = 0
                for a, b in zip(li, cand.lower()):
                    if a != b: break
                    pref += 1
                if pref >= 8:
                    if pref > blen: blen, bmatch = pref, [cand]
                    elif pref == blen: bmatch.append(cand)
            if len(bmatch) == 1: return True, bmatch[0], c, None
            if allow_single_candidate and len(cands) == 1: return True, cands[0], c, None
    return False, c, None, err


def _resolve_antigravity_transcript_file(conv_ids: list[str], *, primary_cid: str | None = None) -> tuple[str | None, Path | None]:
    if not (roots := [r for r in resolve_antigravity_brain_roots() if r.is_dir()]): return None, None
    cands = list(dict.fromkeys(cs for c in conv_ids if (cs := str(c or "").strip()) and _CONV_ID_RE.match(cs)))
    for cid in [*cands, *(c for c in _discover_coordinator_subagent_candidates(primary_cid) if c not in cands and _CONV_ID_RE.match(c))]:
        for root in roots:
            for fn in ("transcript_full.jsonl", "transcript.jsonl"):
                if store.is_path_within(fp := root / cid / ".system_generated" / "logs" / fn, [root]) and fp.is_file(): return cid, fp
    return None, None


def _empty_parsed_transcript() -> dict[str, Any]:
    return {"messages": [], "childSubagents": [], "model": None, "provider": None, "tokens": {}, "tps": 0.0, "steps": 0, "toolCalls": 0, "elapsedMs": 0, "llmActiveMs": 0, "lastStatus": "", "lastStepType": "", "pendingToolCalls": 0, "hasPendingTools": False, "tailPlannerHasToolCalls": False, "liveActive": False, "mtimeMs": 0, "lastTimestampMs": None, "live": {"active": False, "transcript": "", "reasoning": "", "toolCalls": [], "toolTrace": [], "currentTool": None, "recentTools": []}}


def _parse_ag_args(raw: Any) -> dict[str, Any]:
    obj = _safe_json(raw, {}) if isinstance(raw, str) else raw
    if not isinstance(obj, dict): return {}
    out = {}
    for k, v in obj.items():
        if isinstance(v, str) and len(v.strip()) >= 2 and v.strip()[0] in '"[{':
            try: out[k] = json.loads(v.strip()); continue
            except Exception: pass
        out[k] = v
    return out


def _derive_slug(title: str, used: set[str]) -> str:
    chosen, cur = [], 0
    for w in (w for w in _NON_SLUG_RE.split(str(title or "").strip().lower()) if w):
        if cur + len(w) + (1 if chosen else 0) <= 24: chosen.append(w); cur += len(w) + (1 if len(chosen) > 1 else 0)
        elif not chosen: chosen.append(w[:24].strip("-")); break
        else: break
    base = "-".join(chosen).strip("-") or "ide-agent"
    if base in ("coordinator", "primary", "all") or base.startswith("coordinator-"): base = f"ide-{base}"[:24].rstrip("-")
    cand, idx = base, 2
    while cand.lower() in used: cand = f"{base[:max(1, 24 - len(f'-{idx}'))].rstrip('-')}-{idx}"; idx += 1
    used.add(cand.lower()); return cand


def _build_transcript_summary_from_parsed(p: dict[str, Any]) -> dict[str, Any]:
    lb = p.get("live") if isinstance(p.get("live"), dict) else {}; ct = lb.get("currentTool")
    return {"model": p.get("model"), "provider": p.get("provider"), "tokens": dict(p.get("tokens") or {}), "tps": float(p.get("tps") or 0.0), "steps": int(p.get("steps") or 0), "toolCalls": int(p.get("toolCalls") or 0), "elapsedMs": int(p.get("elapsedMs") or 0), "llmActiveMs": int(p.get("llmActiveMs") or 0), "lastStatus": str(p.get("lastStatus") or ""), "lastStepType": str(p.get("lastStepType") or ""), "pendingToolCalls": int(p.get("pendingToolCalls") or 0), "hasPendingTools": bool(p.get("hasPendingTools")), "tailPlannerHasToolCalls": bool(p.get("tailPlannerHasToolCalls")), "liveActive": bool(p.get("liveActive") or lb.get("active")), "mtimeMs": int(p.get("mtimeMs") or 0), "lastTimestampMs": p.get("lastTimestampMs"), "currentTool": dict(ct) if isinstance(ct, dict) else None, "childSubagents": [dict(c) for c in (p.get("childSubagents") or []) if isinstance(c, dict)]}


def _mk_msg(mid: int, role: str, ts: Any, ts_ms: int | None, content: Any, **extra: Any) -> dict[str, Any]:
    return {"id": mid, "role": role, "timestamp": ts, "timestampMs": ts_ms, "content": content, "reasoning": None, "reasoningTokens": 0, "toolCalls": [], "toolName": None, "toolCallId": None, "compacted": False, **extra}


@dataclass
class _TranscriptTailState:
    inode: int = 0
    committed_offset: int = 0
    boundary_sig: bytes = b""
    line_idx: int = 0
    last_id: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    msg_ids: list[int] = field(default_factory=list)
    pending_tools: deque[tuple[str, str, dict[str, Any]]] = field(default_factory=deque)
    child_subagents: list[dict[str, Any]] = field(default_factory=list)
    seen_child_cids: set[str] = field(default_factory=set)
    used_slugs: set[str] = field(default_factory=lambda: {"coordinator", "primary", "all"})
    model_name: str | None = None
    pure_in_sum: int = 0
    cached_in_sum: int = 0
    out_sum: int = 0
    last_ctx_used: int = 0
    planner_steps: int = 0
    tool_calls_count: int = 0
    first_ts_ms: int | None = None
    last_ts_ms: int | None = None
    prev_ready_ms: int | None = None
    llm_active_ms: int = 0
    last_step_status: str = ""
    last_step_type: str = ""
    tail_planner_has_tools: bool = False
    live_active: bool = False
    live_transcript: str = ""
    live_reasoning: str = ""
    live_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    live_tool_trace: list[dict[str, Any]] = field(default_factory=list)
    live_current_tool: dict[str, Any] | None = None
    live_recent_tools: list[str] = field(default_factory=list)

    def clear_live(self) -> None:
        self.live_active, self.live_transcript, self.live_reasoning, self.live_tool_calls, self.live_tool_trace, self.live_current_tool = False, "", "", [], [], None

    def _push_msg(self, step_idx: int, role: str, ts: Any, ts_ms: int | None, content: Any, **extra: Any) -> None:
        mid = max(self.last_id + 1, step_idx + 1); self.last_id = mid; self.msg_ids.append(mid)
        self.messages.append(_mk_msg(mid, role, ts, ts_ms, content, **extra))

    def fold_step(self, step: dict[str, Any]) -> bool:
        try: si = int(step["step_index"]) if step.get("step_index") is not None else self.line_idx
        except (TypeError, ValueError): si = self.line_idx
        st, ss = str(step.get("type") or "").strip().upper(), str(step.get("status") or "").strip().upper()
        self.last_step_type, self.last_step_status = st, ss
        cat, tms = step.get("created_at"), _normalize_epoch_ms(step.get("created_at"))
        if str(step.get("model") or "").strip(): self.model_name = str(step["model"]).strip()
        def _tcs() -> list[dict[str, Any]]:
            return [{"id": str(tc.get("id") or tc.get("tool_call_id") or f"s{si}-tc{i}"), "toolCallId": str(tc.get("id") or tc.get("tool_call_id") or f"s{si}-tc{i}"), "name": str(tc.get("name") or "tool"), "arguments": tc.get("args") if "args" in tc else (tc.get("arguments") or {})} for i, tc in enumerate(step.get("tool_calls") or ()) if isinstance(tc, dict)]
        if ss == "RUNNING":
            if tms is not None and (self.last_ts_ms is None or tms > self.last_ts_ms): self.last_ts_ms = tms
            if st == "PLANNER_RESPONSE":
                tcs = _tcs(); self.live_active, self.tail_planner_has_tools = True, bool(tcs)
                self.live_transcript, self.live_reasoning, self.live_tool_calls = str(step.get("content") or ""), str(step.get("thinking") or step.get("reasoning") or ""), tcs
                self.live_tool_trace = [{"event": "tool_use", "name": tc["name"], "tool_call_id": tc["id"], "toolCallId": tc["id"], "arguments": tc["arguments"]} for tc in tcs]
                self.live_current_tool = {"name": tcs[-1]["name"], "preview": telemetry.format_tool_preview(tcs[-1]["name"], tcs[-1]["arguments"]), "startedAt": cat} if tcs else None
                for tc in tcs:
                    if tc["name"] and (not self.live_recent_tools or self.live_recent_tools[-1] != tc["name"]): self.live_recent_tools.append(tc["name"])
                self.live_recent_tools = self.live_recent_tools[-8:]
            elif st == "GENERIC":
                tid, tn, _ = self.pending_tools[0] if self.pending_tools else (f"s{si}-tool", "tool", {})
                self.live_active, self.live_current_tool = True, {"name": tn, "preview": "", "startedAt": cat}
                if not any((x.get("toolCallId") or x.get("id")) == tid for x in self.live_tool_trace): self.live_tool_trace.append({"event": "tool_use", "name": tn, "tool_call_id": tid, "toolCallId": tid, "arguments": ""})
            return False

        self.line_idx += 1
        if tms is not None:
            self.first_ts_ms = tms if (self.first_ts_ms is None or tms < self.first_ts_ms) else self.first_ts_ms
            self.last_ts_ms = tms if (self.last_ts_ms is None or tms > self.last_ts_ms) else self.last_ts_ms
            if self.prev_ready_ms is None: self.prev_ready_ms = tms
        if st in ("SYSTEM_MESSAGE", "USER_INPUT"):
            self.clear_live()
            if tms is not None: self.prev_ready_ms = tms  # Idle-sleep TPS fix
            if st == "USER_INPUT": self.pending_tools.clear(); self.tail_planner_has_tools = False
            self._push_msg(si, "system" if st == "SYSTEM_MESSAGE" else "user", cat, tms, step.get("content") or "")
        elif st == "PLANNER_RESPONSE":
            self.clear_live(); tcs = _tcs()
            is_err, ed = ss in ("ERROR", "INVALID", "CANCELED", "CANCELLED", "STOPPED", "FAILED") or bool(step.get("error")), str(step.get("error") or "").strip()
            content, rsn = step.get("content") or ("" if not ed else (ed if ed.lower().startswith("error") else f"Error: {ed}")), step.get("thinking") or step.get("reasoning") or None
            if is_err:
                self.pending_tools.clear(); self.tail_planner_has_tools = False
                if not str(content).strip() and not rsn and not tcs: return True
            self.planner_steps += 1
            if tms is not None and self.prev_ready_ms is not None and tms >= self.prev_ready_ms: self.llm_active_ms += tms - self.prev_ready_ms
            if tms is not None: self.prev_ready_ms = tms
            si_t, sc_t, so_t = max(0, int(step.get("input_tokens") or 0)), max(0, int(step.get("cache_read_tokens") or 0)), max(0, int(step.get("output_tokens") or 0))
            self.pure_in_sum += si_t; self.cached_in_sum += sc_t; self.out_sum += so_t
            if (si_t + sc_t + so_t) > 0: self.last_ctx_used = si_t + sc_t + so_t
            if not is_err:
                self.tail_planner_has_tools = bool(tcs)
                for tc in tcs:
                    self.pending_tools.append((tc["id"], tc["name"], _parse_ag_args(tc["arguments"]) if tc["name"] in ("invoke_subagent", "manage_subagents") else {})); self.tool_calls_count += 1
                    if tc["name"] and (not self.live_recent_tools or self.live_recent_tools[-1] != tc["name"]): self.live_recent_tools.append(tc["name"])
                self.live_recent_tools = self.live_recent_tools[-8:]
                if not tcs: self.pending_tools.clear()
            self._push_msg(si, "assistant", cat, tms, content, reasoning=rsn, toolCalls=tcs, **({"status": "error", "isError": True} if is_err else {}))
        elif st == "GENERIC":
            tid, tn, targs = self.pending_tools.popleft() if self.pending_tools else (f"s{si}-tool", "tool", {})
            rc = str(step.get("content") or ""); mc = _COMP_AT_RE.search(rc[:300]); cms = _normalize_epoch_ms(mc.group(1)) if mc else None; ems = cms or tms
            if ems is not None:
                if cms is not None and (self.last_ts_ms is None or cms > self.last_ts_ms): self.last_ts_ms = cms
                self.prev_ready_ms = max(self.prev_ready_ms or 0, ems)
            is_err = ss in ("ERROR", "INVALID") or bool(step.get("error"))
            if not is_err and tn == "invoke_subagent" and (m := _SUB_CID_RE.search(rc)) and _CONV_ID_RE.match(ccid := m.group(1).strip()) and ccid not in self.seen_child_cids:
                self.seen_child_cids.add(ccid)
                rt, rm = str(targs.get("Role") or targs.get("role") or targs.get("TypeName") or "IDE Agent").strip() or "IDE Agent", str(targs.get("Model") or targs.get("model") or "").strip()
                ptxt = str(targs.get("Prompt") or targs.get("prompt") or "")
                pm = re.search(r"@([a-z0-9][a-z0-9_-]{1,23})", ptxt.lower())
                slug_src = pm.group(1) if (pm and pm.group(1) not in ("coordinator", "primary", "all")) else rt
                self.child_subagents.append({"name": _derive_slug(slug_src, self.used_slugs), "role": models.normalize_member_role(rt, runtime="antigravity"), "roleTitle": rt, "assignment": rt, "conversationId": ccid, "requestedModel": None if (not rm or rm.lower() == "inherit") else rm, "typeName": str(targs.get("TypeName") or targs.get("typeName") or "self").strip(), "killed": False, "createdAt": cat})
            elif not is_err and tn == "manage_subagents":
                act = str(targs.get("Action") or targs.get("action") or "").strip().lower()
                if act == "kill_all":
                    for cs in self.child_subagents: cs["killed"] = True
                elif act == "kill":
                    kids = targs.get("ConversationIds") or targs.get("conversationIds") or []
                    kset = {str(x).strip() for x in ([kids] if isinstance(kids, str) else kids) if str(x).strip()}
                    for cs in self.child_subagents:
                        if cs.get("conversationId") in kset: cs["killed"] = True
            self._push_msg(si, "tool", cat, ems, step.get("error") or rc, toolName=tn, toolCallId=tid, status="error" if is_err else "ok")
        elif st == "ERROR_MESSAGE":
            self.clear_live(); self.pending_tools.clear(); self.tail_planner_has_tools = False
            if tms is not None: self.prev_ready_ms = tms  # Idle-sleep TPS fix
            ed = str(step.get("error") or "").strip()
            if eraw := (str(step.get("content") or "").strip() or (ed if ed.lower().startswith("error") else (f"Error: {ed}" if ed else ""))):
                self._push_msg(si, "assistant", cat, tms, eraw, status="error", isError=True, stepType="ERROR_MESSAGE")
        return True

    def to_entry(self, mtime_ms: int) -> dict[str, Any]:
        el = max(0, self.last_ts_ms - self.first_ts_ms) if (self.first_ts_ms is not None and self.last_ts_ms is not None) else 0
        toks = telemetry.normalize_tokens_dict({"pureInput": self.pure_in_sum, "cachedInput": self.cached_in_sum, "output": self.out_sum}, context_used=self.last_ctx_used, context_limit=telemetry.resolve_context_limit(self.model_name, None, None))
        return {"messages": self.messages, "childSubagents": self.child_subagents, "model": self.model_name, "provider": "antigravity" if self.model_name else None, "tokens": toks, "tps": telemetry.compute_tps(self.out_sum, self.llm_active_ms if self.llm_active_ms >= 250 else el), "steps": self.planner_steps, "toolCalls": self.tool_calls_count, "elapsedMs": el, "llmActiveMs": self.llm_active_ms, "lastStatus": self.last_step_status, "lastStepType": self.last_step_type, "pendingToolCalls": len(self.pending_tools), "hasPendingTools": bool(self.pending_tools) or bool(self.live_tool_calls) or (self.live_current_tool is not None), "tailPlannerHasToolCalls": self.tail_planner_has_tools, "liveActive": self.live_active, "mtimeMs": mtime_ms, "lastTimestampMs": self.last_ts_ms, "_msg_ids": self.msg_ids, "live": {"active": self.live_active, "transcript": self.live_transcript, "reasoning": self.live_reasoning, "toolCalls": self.live_tool_calls, "toolTrace": self.live_tool_trace, "currentTool": self.live_current_tool, "recentTools": self.live_recent_tools}}


def _parse_antigravity_transcript_cached_entry(log_path: Path) -> tuple[dict[str, Any], list[int]]:
    """O(1) incremental byte-offset tailer with boundary signature check for in-place RUNNING->DONE updates."""
    try:
        rlog = log_path.resolve(); pkey = _norm_path_key(rlog); st = rlog.stat()
        mns, size, ino, mms = int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)), int(st.st_mtime * 1000)
        ckey = (pkey, mns, size, ino)
    except OSError: return _empty_parsed_transcript(), []
    with _TRANSCRIPT_CACHE_LOCK:
        if (hit := _TRANSCRIPT_PARSE_CACHE.get(ckey)) is not None: _TRANSCRIPT_PARSE_CACHE.move_to_end(ckey); return hit, hit["_msg_ids"]
        prev = _TAIL_STATES.get(pkey)
    state = prev if (prev is not None and prev.inode == ino and prev.committed_offset <= size) else _TranscriptTailState(inode=ino)
    start_off = state.committed_offset
    try:
        with open(rlog, "rb") as fh:
            if start_off > 0:
                fh.seek(max(0, start_off - len(state.boundary_sig)))
                if fh.read(len(state.boundary_sig)) != state.boundary_sig: state, start_off = _TranscriptTailState(inode=ino), 0; fh.seek(0)
            chunk = fh.read()
    except OSError: return _empty_parsed_transcript(), []
    state.clear_live(); cur_off, new_c, saw_run = start_off, start_off, False
    for rln in chunk.splitlines(keepends=True):
        s = rln.decode("utf-8", errors="replace").strip(); cur_off += len(rln)
        if not s:
            if not saw_run and rln.endswith(b"\n"): new_c = cur_off
            continue
        try: step = json.loads(s)
        except ValueError: saw_run = True; continue
        if isinstance(step, dict):
            if not state.fold_step(step): saw_run = True
            elif not saw_run and rln.endswith(b"\n"): new_c = cur_off
    if new_c > start_off:
        state.committed_offset = new_c; re_end = new_c - start_off
        state.boundary_sig = chunk[re_end - _BOUNDARY_SIG_LEN : re_end] if re_end >= _BOUNDARY_SIG_LEN else (state.boundary_sig + chunk[:re_end])[-_BOUNDARY_SIG_LEN:]
    entry = state.to_entry(mms); summary = _build_transcript_summary_from_parsed(entry)
    try: sa = rlog.stat(); ka = (pkey, int(sa.st_mtime_ns), int(sa.st_size), int(getattr(sa, "st_ino", 0)))
    except OSError: ka = None
    if ka == ckey:
        with _TRANSCRIPT_CACHE_LOCK:
            pk = _TRANSCRIPT_PATH_KEYS.get(pkey)
            if pk is None or pk == ckey or (mns, size) >= (pk[1], pk[2]):
                if pk is not None and pk != ckey: _TRANSCRIPT_PARSE_CACHE.pop(pk, None); _TRANSCRIPT_SUMMARY_CACHE.pop(pk, None)
                _TRANSCRIPT_PARSE_CACHE[ckey] = entry; _TRANSCRIPT_PARSE_CACHE.move_to_end(ckey)
                _TRANSCRIPT_SUMMARY_CACHE[ckey] = summary; _TRANSCRIPT_SUMMARY_CACHE.move_to_end(ckey)
                _TRANSCRIPT_PATH_KEYS[pkey] = ckey; _TAIL_STATES[pkey] = state; _TAIL_STATES.move_to_end(pkey)
                for cm in (_TRANSCRIPT_PARSE_CACHE, _TRANSCRIPT_SUMMARY_CACHE, _TAIL_STATES):
                    while len(cm) > _TRANSCRIPT_CACHE_MAX:
                        ek, _ = cm.popitem(last=False)
                        if isinstance(ek, tuple) and _TRANSCRIPT_PATH_KEYS.get(ek[0]) == ek: _TRANSCRIPT_PATH_KEYS.pop(ek[0], None)
    return entry, entry["_msg_ids"]


def _parse_antigravity_transcript(log_path: Path) -> dict[str, Any]:
    e, _ = _parse_antigravity_transcript_cached_entry(log_path)
    lb = e.get("live") if isinstance(e.get("live"), dict) else {}
    return {**{k: v for k, v in e.items() if k != "_msg_ids"}, "messages": list(e.get("messages") or []), "childSubagents": [dict(c) for c in (e.get("childSubagents") or []) if isinstance(c, dict)], "tokens": dict(e.get("tokens") or {}), "live": {**lb, "toolCalls": list(lb.get("toolCalls") or []), "toolTrace": list(lb.get("toolTrace") or []), "recentTools": list(lb.get("recentTools") or []), "currentTool": dict(lb["currentTool"]) if isinstance(lb.get("currentTool"), dict) else None}}


def extract_antigravity_transcript_summary(conv_ids: list[str], *, primary_cid: str | None = None) -> dict[str, Any]:
    rcid, lp = _resolve_antigravity_transcript_file(conv_ids, primary_cid=primary_cid)
    if lp is None: return {}
    try: rl = lp.resolve(); st = rl.stat(); ck = (_norm_path_key(rl), int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
    except OSError: return {}
    with _TRANSCRIPT_CACHE_LOCK:
        if (hit := _TRANSCRIPT_SUMMARY_CACHE.get(ck)) is not None:
            _TRANSCRIPT_SUMMARY_CACHE.move_to_end(ck)
            return {**hit, "tokens": dict(hit.get("tokens") or {}), "currentTool": dict(hit["currentTool"]) if isinstance(hit.get("currentTool"), dict) else None, "conversationId": rcid}
    return {**_build_transcript_summary_from_parsed(_parse_antigravity_transcript_cached_entry(rl)[0]), "conversationId": rcid}


def discover_antigravity_child_members(coordinator_cid: str | None, *, primary_cid: str | None = None) -> list[dict[str, Any]]:
    cids = [str(coordinator_cid).strip()] if coordinator_cid and str(coordinator_cid).strip() else []
    return [dict(c) for c in (extract_antigravity_transcript_summary(cids, primary_cid=primary_cid).get("childSubagents") or []) if isinstance(c, dict) and c.get("conversationId")] if (cids or (primary_cid and str(primary_cid).strip())) else []


def _compute_coordinator_updated_ms(mrec: dict[str, Any] | None, meta: dict[str, Any] | None, *, last_post_ts_ms: int = 0, board_messages: list[Any] | None = None, coord_name: str = "coordinator") -> int:
    lp = max(0, int(last_post_ts_ms or 0))
    if lp <= 0 and isinstance(board_messages, list):
        cl, mp, mc = str(coord_name or "coordinator").strip().lower(), 0, 0
        for m in board_messages:
            if isinstance(m, dict) and (str(m.get("sender") or m.get("agent") or "").strip().lower() == cl or str(m.get("senderRole") or "").strip().lower() == "coordinator"):
                ts = _normalize_epoch_ms(m.get("createdAt") or m.get("time")) or 0
                if isinstance(m.get("control"), dict): mc = max(mc, ts)
                else: mp = max(mp, ts)
        lp = mp or mc
    mr, sm = mrec or {}, meta or {}
    return max(_normalize_epoch_ms(mr.get("lastHeartbeatAt")) or 0, _normalize_epoch_ms(mr.get("updatedAt")) or 0, lp, _normalize_epoch_ms(sm.get("updatedAt")) or 0)


def reconcile_coordinator_state(raw_ui_status: str, *, killed: bool = False, coord_stats: dict[str, Any] | None = None, active_worker_count: int = 0, member_updated_ms: int = 0, now_ms: int | None = None) -> tuple[str, int | None]:
    if killed or raw_ui_status == "killed": return "killed", None
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if isinstance(s := coord_stats, dict) and s:
        ls, lt = str(s.get("lastStatus") or "").strip().upper(), str(s.get("lastStepType") or "").strip().upper()
        ttools, tms = bool(s.get("tailPlannerHasToolCalls")), int(s.get("mtimeMs") or 0) or int(s.get("lastTimestampMs") or 0)
        if bool(s.get("liveActive") or (s.get("live") or {}).get("active")) or ls == "RUNNING" or bool(s.get("hasPendingTools")) or int(s.get("pendingToolCalls") or 0) > 0:
            ref = tms or member_updated_ms
            return (("waiting", None) if (now - ref) >= COORDINATOR_RUNNING_STALE_MS else ("working", ref + COORDINATOR_RUNNING_STALE_MS)) if ref > 0 else ("working", None)
        is_err = ls in ("ERROR", "INVALID", "CANCELED", "CANCELLED", "STOPPED", "FAILED")
        if (lt == "PLANNER_RESPONSE" and ls in _TERMINAL_STATUSES and (is_err or not ttools)) or (lt == "ERROR_MESSAGE" and ls != "RUNNING") or (not lt and ls in _TERMINAL_STATUSES): return "waiting", None
        is_mid, ref = (lt in ("GENERIC", "USER_INPUT") or (lt == "PLANNER_RESPONSE" and ttools)), max(tms, member_updated_ms)
        if active_worker_count == 0 and ref > 0:
            if (now - ref) >= COORDINATOR_STALE_MS: return "waiting", None
            return ("working", ref + COORDINATOR_STALE_MS) if (is_mid or raw_ui_status == "working") else (raw_ui_status, None)
        return ("working", tms + COORDINATOR_STALE_MS) if (is_mid and tms > 0 and (now - tms) < COORDINATOR_STALE_MS) else (raw_ui_status, None)
    if raw_ui_status == "working" and active_worker_count == 0 and member_updated_ms > 0:
        return ("waiting", None) if (now - member_updated_ms) >= COORDINATOR_STALE_MS else ("working", member_updated_ms + COORDINATOR_STALE_MS)
    return raw_ui_status, None


def close_pooled_state_dbs() -> None:
    if pool := getattr(_RO_DB_TLS, "pool", None):
        for c in list(pool.values()):
            try: c.close()
            except Exception: pass
        pool.clear()
    with _RO_POOL_LOCK:
        for c in _ALL_POOLED_CONS:
            try: c.close()
            except Exception: pass
        _ALL_POOLED_CONS.clear()


atexit.register(close_pooled_state_dbs)


def _open_ro_sqlite(res: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{res.as_uri()}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row; con.execute("PRAGMA busy_timeout = 2000"); con.execute("PRAGMA query_only = ON")
    return con


@contextmanager
def _ro_state_db(db_path: Path, existing: sqlite3.Connection | None = None) -> Iterator[tuple[sqlite3.Connection | None, int]]:
    if existing is not None:
        try: ino = int(getattr(db_path.resolve().stat(), "st_ino", 0))
        except OSError: ino = 0
        yield existing, ino; return
    try: res = db_path.resolve(); ino = int(getattr(res.stat(), "st_ino", 0)); key = (_norm_path_key(res), ino)
    except OSError: yield None, 0; return
    if _norm_path_key(res).startswith(_norm_path_key(Path(tempfile.gettempdir()))):
        con = None
        try: con = _open_ro_sqlite(res); yield con, ino
        except (sqlite3.Error, OSError): yield None, 0
        finally:
            if con is not None:
                try: con.close()
                except Exception: pass
        return
    pool = getattr(_RO_DB_TLS, "pool", None)
    if pool is None: pool = {}; _RO_DB_TLS.pool = pool
    if (con := pool.get(key)) is not None:
        try: con.execute("SELECT 1"); yield con, ino; return
        except sqlite3.Error:
            try: con.close()
            except Exception: pass
            pool.pop(key, None)
    for ok in [k for k in pool if k[0] == key[0]]:
        try: pool.pop(ok).close()
        except Exception: pass
    try:
        con = _open_ro_sqlite(res)
        if len(pool) >= 8:
            try: pool.pop(next(iter(pool))).close()
            except Exception: pass
        pool[key] = con
        with _RO_POOL_LOCK: _ALL_POOLED_CONS.append(con)
        yield con, ino
    except (sqlite3.Error, OSError): yield None, 0


def _sqlite_cols(con: sqlite3.Connection, table: str, db_path: Path | None = None, sv: int | None = None) -> set[str]:
    if not (clean := re.sub(r"[^A-Za-z0-9_]", "", str(table or ""))): return set()
    ck = (_norm_path_key(db_path), clean) if db_path is not None else None
    if ck is not None:
        if sv is None:
            try: sv = int((con.execute("PRAGMA schema_version").fetchone() or [-1])[0])
            except sqlite3.Error: sv = -1
        with _SQLITE_SCHEMA_CACHE_LOCK:
            if (hit := _SQLITE_SCHEMA_CACHE.get(ck)) is not None and hit[0] == sv and hit[1]: _SQLITE_SCHEMA_CACHE.move_to_end(ck); return set(hit[1])
    try:
        cols = {str(r[1]) for r in con.execute(f"PRAGMA table_info({clean})").fetchall() if len(r) > 1}
        if ck is not None and cols:
            with _SQLITE_SCHEMA_CACHE_LOCK:
                _SQLITE_SCHEMA_CACHE[ck] = (sv if sv is not None else -1, set(cols)); _SQLITE_SCHEMA_CACHE.move_to_end(ck)
                while len(_SQLITE_SCHEMA_CACHE) > 64: _SQLITE_SCHEMA_CACHE.popitem(last=False)
        return cols
    except sqlite3.Error: return set()


def _anchor_ctx(mc: Any) -> int:
    a = mc.get("_usage_anchor") if isinstance(mc, dict) else None
    return (int(a.get("prompt_tokens") or 0) + int(a.get("completion_tokens") or 0)) if isinstance(a, dict) else 0


def query_hermes_session_stats(session_id: str, *, model: str | None = None, provider: str | None = None, base_url: str | None = None, con: sqlite3.Connection | None = None) -> tuple[dict[str, Any], float | None, dict[str, Any]]:
    if not session_id: return {}, None, {}
    dbp = store.default_hermes_home() / "state.db"
    with _ro_state_db(dbp, existing=con) as (conn, _):
        if conn is None or "id" not in (cols := _sqlite_cols(conn, "sessions", dbp)): return {}, None, {}
        try:
            w = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "estimated_cost_usd", "actual_cost_usd", "model", "model_config", "message_count", "tool_call_count", "started_at", "ended_at", "billing_provider", "billing_base_url")
            row = conn.execute(f"SELECT {', '.join(c if c in cols else f'NULL AS {c}' for c in w)} FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None: return {}, None, {}
            d, mc = dict(row), _safe_json(row["model_config"], {})
            gwp = str(((mc.get("gateway_runtime") or {}) if isinstance(mc, dict) else {}).get("provider") or "").strip()
            em, ep, eb = str(d.get("model") or model or "").strip() or None, str(d.get("billing_provider") or gwp or provider or "").strip() or None, str(d.get("billing_base_url") or base_url or "").strip() or None
            toks = telemetry.normalize_tokens_dict({"pureInput": int(d.get("input_tokens") or 0), "output": int(d.get("output_tokens") or 0), "cachedInput": int(d.get("cache_read_tokens") or 0), "cacheWrite": int(d.get("cache_write_tokens") or 0), "reasoning": int(d.get("reasoning_tokens") or 0)}, context_used=_anchor_ctx(mc), context_limit=telemetry.resolve_context_limit(em, ep, eb))
            af = float(d["actual_cost_usd"]) if d.get("actual_cost_usd") is not None else None
            ef = float(d["estimated_cost_usd"]) if d.get("estimated_cost_usd") is not None else None
            cost = round(af, 6) if (af is not None and af > 0.0) else (round(ef, 6) if (ef is not None and ef > 0.0) else (None if (ep or "").lower() == "custom" else (round(af, 6) if af is not None else None)))
            return toks, cost, {"model": em, "billingProvider": ep, "gatewayProvider": gwp or None, "messageCount": int(d.get("message_count") or 0), "toolCallCount": int(d.get("tool_call_count") or 0), "startedAtEpoch": d.get("started_at"), "endedAtEpoch": d.get("ended_at")}
        except Exception: return {}, None, {}


def query_hermes_subagent_sessions(parent_session_id: str, *, con: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    if not parent_session_id: return []
    dbp = store.default_hermes_home() / "state.db"
    with _ro_state_db(dbp, existing=con) as (conn, _):
        if conn is None or not {"id", "parent_session_id", "source"}.issubset(cols := _sqlite_cols(conn, "sessions", dbp)): return []
        try:
            w = ("id", "model", "title", "started_at", "ended_at", "message_count", "tool_call_count", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "model_config")
            rows = conn.execute(f"SELECT {', '.join(c if c in cols else f'NULL AS {c}' for c in w)} FROM sessions WHERE parent_session_id = ? AND source = 'subagent'", (parent_session_id,)).fetchall()
            now_s, out = time.time(), []
            for r in rows:
                d, mc = dict(r), _safe_json(r["model_config"], {})
                st, en, mn = float(d.get("started_at") or now_s), float(d.get("ended_at") or now_s), d.get("model")
                el, cl = max(0, int((en - st) * 1000)), telemetry.resolve_context_limit(mn, None, None)
                toks = telemetry.normalize_tokens_dict({"pureInput": int(d.get("input_tokens") or 0), "output": int(d.get("output_tokens") or 0), "cachedInput": int(d.get("cache_read_tokens") or 0), "cacheWrite": int(d.get("cache_write_tokens") or 0), "reasoning": int(d.get("reasoning_tokens") or 0)}, context_used=_anchor_ctx(mc), context_limit=cl)
                mcnt, tcnt = int(d.get("message_count") or 0), int(d.get("tool_call_count") or 0)
                out.append(telemetry.normalize_subagent_record({"sessionId": d.get("id"), "subagentId": str((mc if isinstance(mc, dict) else {}).get("_subagent_id") or ""), "title": d.get("title"), "model": mn, "toolCalls": tcnt, "steps": max(1 if (mcnt or tcnt) else 0, (mcnt + 1) // 3), "tokens": toks, "elapsedMs": el, "tps": telemetry.compute_tps(toks["output"], el), "done": d.get("ended_at") is not None, "startedAt": st, "includedInParent": False}, context_limit=cl))
            out.sort(key=lambda i: float(i.get("startedAt") or 0.0)); return out
        except Exception: return []


def _sync_committed_tc(con: sqlite3.Connection, dbp: Path, ino: int, sid: str, cols: set[str], total: int, max_id: int, page: list[dict[str, Any]], since_id: int, has_more: bool) -> tuple[set[str], set[str]]:
    def _fold(tcid: Any, tcs: Any, u: set[str], r: set[str]) -> None:
        if str(tcid or "").strip(): r.add(str(tcid).strip())
        for tc in tcs if isinstance(tcs, list) else ():
            if isinstance(tc, dict) and (cid := str(tc.get("id") or tc.get("tool_call_id") or tc.get("toolCallId") or "").strip()): u.add(cid)
    ck = (_norm_path_key(dbp), sid, ino)
    with _COMMITTED_TC_CACHE_LOCK:
        hit = _COMMITTED_TC_CACHE.get(ck)
        if hit is not None and hasattr(_COMMITTED_TC_CACHE, "move_to_end"): _COMMITTED_TC_CACHE.move_to_end(ck)
    if hit is not None and hit[0] == total and hit[1] == max_id: return set(hit[2]), set(hit[3])
    u, r, sel = set(), set(), ", ".join(c if c in cols else f"NULL AS {c}" for c in ("id", "tool_call_id", "tool_calls"))
    if hit is not None and max_id > hit[1] and total >= hit[0]:
        u.update(hit[2]); r.update(hit[3])
        for dr in con.execute(f"SELECT {sel} FROM messages WHERE session_id = ? AND id > ? ORDER BY id ASC", (sid, hit[1])).fetchall(): _fold(dr["tool_call_id"], _safe_json(dr["tool_calls"], []), u, r)
    elif since_id == 0 and not has_more:
        for m in page: _fold(m.get("toolCallId"), m.get("toolCalls") or [], u, r)
    else:
        for dr in con.execute(f"SELECT {sel} FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 500", (sid,)).fetchall(): _fold(dr["tool_call_id"], _safe_json(dr["tool_calls"], []), u, r)
    with _COMMITTED_TC_CACHE_LOCK:
        _COMMITTED_TC_CACHE[ck] = (total, max_id, set(u), set(r))
        if hasattr(_COMMITTED_TC_CACHE, "move_to_end"):
            _COMMITTED_TC_CACHE.move_to_end(ck)
            while len(_COMMITTED_TC_CACHE) > 128: _COMMITTED_TC_CACHE.popitem(last=False)
    return u, r


def query_member_session_history(state_dir: Path, swarm_id: str, member_name: str, *, after_id: int = 0, before_id: int = 0, limit: int = 100, subagent_session_id: str | None = None, runtime: Any = None) -> dict[str, Any]:
    clamped, since_id, before_val = max(1, min(300, int(limit or 100))), max(0, int(after_id or 0)), max(0, int(before_id or 0))
    sid = store.sanitize_swarm_id(swarm_id) or "default"
    smeta = store.read_swarm_meta(sid, state_dir=state_dir) or models.default_swarm_meta(sid)
    mp, mc = smeta.get("primaryConversationId"), smeta.get("coordinatorConversationId")
    mcids = list(dict.fromkeys(str(c).strip() for c in [*(smeta.get("conversationIds") or []), mp, mc] if isinstance(c, str) and c.strip()))
    board = store.read_board_raw(sid, state_dir=state_dir); members = board.get("members") if isinstance(board, dict) else {}
    canon, mrec = str(member_name or "").strip(), {}
    if isinstance(members, dict) and canon:
        hn, hr = board_mod.find_member_ci(members, canon)
        if hn and isinstance(hr, dict): canon, mrec = hn, hr
    is_coord = canon.lower() == "coordinator" or str(mrec.get("role") or "").strip().lower() == "coordinator"
    is_ag = is_coord or str(mrec.get("runtime") or "").strip().lower() == "antigravity"
    if not mrec and not is_coord and mc and canon:
        for ch in discover_antigravity_child_members(str(mc), primary_cid=mp):
            if str(ch.get("name") or "").strip().lower() == canon.lower():
                canon, is_ag, mrec = str(ch.get("name") or canon), True, {"name": str(ch.get("name") or canon), "role": ch.get("role") or "engineer", "runtime": "antigravity", "state": "killed" if ch.get("killed") else "working", "killed": bool(ch.get("killed")), "conversationId": ch.get("conversationId") or "", "model": ch.get("requestedModel"), "provider": "antigravity"}
                break
    def _env(**kw: Any) -> dict[str, Any]:
        return {"ok": True, "swarm": sid, "swarmId": sid, "primaryConversationId": mp, "coordinatorConversationId": mc, "conversationId": mp or mc, "conversationIds": mcids, "member": canon or member_name or "coordinator", "sessionId": None, "parentSessionId": None, "messages": [], "hasMore": False, "totalCount": 0, "lastId": since_id, "tokens": {}, "tps": 0.0, "tpsEstimated": False, "currentTool": None, "state": "waiting", "model": mrec.get("model"), "provider": mrec.get("provider"), "workspace": smeta.get("workspace"), "workdir": mrec.get("workdir") or smeta.get("workspace"), "worktreePath": None, "worktreeBranch": None, "subagents": [], "live": {"active": False, "transcript": "", "reasoning": "", "currentTool": None, "recentTools": [], "toolTrace": [], "startedAt": None, "elapsedMs": 0}, **kw}
    req_sub = str(subagent_session_id or "").strip()
    if is_ag:
        ag_cid = str((mc or mrec.get("conversationId")) if is_coord else (mrec.get("conversationId") or "")).strip()
        bk = bool(mrec.get("killed")) or str(mrec.get("state") or "").strip().lower() == "killed"
        ws = _normalize_member_history_state(mrec.get("state") or "working", killed=bk)
        if req_sub: return _env(parentSessionId=ag_cid or None, state=ws, subagentRejected=True)
        rcid, lp = _resolve_antigravity_transcript_file([c for c in (ag_cid, str(mrec.get("conversationId") or "").strip()) if c], primary_cid=(mp if is_coord else None))
        parsed, mids = _parse_antigravity_transcript_cached_entry(lp) if lp is not None else (_empty_parsed_transcript(), [])
        amsgs = parsed.get("messages") or []; tot = len(amsgs)
        if before_val > 0: e = bisect.bisect_left(mids, before_val); hm, msgs = e > clamped, [dict(m) for m in amsgs[max(0, e - clamped) : e]]
        elif since_id > 0: s = bisect.bisect_right(mids, since_id); hm, msgs = (tot - s) > clamped, [dict(m) for m in amsgs[s : s + clamped]]
        else: hm, msgs = tot > clamped, [dict(m) for m in amsgs[-clamped:]]
        pl = parsed.get("live") if isinstance(parsed.get("live"), dict) else {}; ct = pl.get("currentTool")
        ws, _ = reconcile_coordinator_state(ws, killed=bk, coord_stats=parsed if lp is not None else None, active_worker_count=runtime.get_active_worker_count() if (is_coord and runtime is not None) else 0, member_updated_ms=_compute_coordinator_updated_ms(mrec, smeta if is_coord else {}, board_messages=board.get("messages") if isinstance(board, dict) else None, coord_name=canon or "coordinator"))
        return _env(coordinatorConversationId=mc if not is_coord else (rcid or mc), conversationId=rcid or ag_cid or mp or mc, runtime="antigravity", sessionId=rcid or ag_cid or None, parentSessionId=rcid or ag_cid or None, messages=msgs, hasMore=hm, totalCount=tot, lastId=max(since_id, int(msgs[-1]["id"])) if msgs else since_id, tokens=dict(parsed.get("tokens") or {}), tps=float(parsed.get("tps") or 0.0), currentTool=dict(ct) if isinstance(ct, dict) else None, state=ws, model=parsed.get("model") or mrec.get("model"), provider=parsed.get("provider") or mrec.get("provider") or "antigravity", live={"active": (ws == "working") and (bool(pl.get("active")) if lp is not None else True), "transcript": str(pl.get("transcript") or ""), "reasoning": str(pl.get("reasoning") or ""), "toolCalls": list(pl.get("toolCalls") or []), "currentTool": dict(ct) if isinstance(ct, dict) else None, "recentTools": list(pl.get("recentTools") or []), "toolTrace": list(pl.get("toolTrace") or []), "startedAt": amsgs[0].get("timestamp") if amsgs else None, "elapsedMs": int(parsed.get("elapsedMs") or 0)})

    ov, trec, csess = (runtime.get_live_worker_overlay(canon or member_name) if runtime is not None else None), (runtime.find_latest_worker_task(canon or member_name) if runtime is not None else None), {}
    if not trec:
        tlist = store.SwarmStore(state_dir).db.list_tasks(sid)
        if not tlist and isinstance(rtd := store.read_json_safe(store.resolve_swarm_paths(sid, state_dir=state_dir).tasks_file, {}), dict):
            tlist, csess = list((rtd.get("tasks") or {}).values()), dict(rtd.get("context_sessions") or {})
        th = str(mrec.get("taskId") or "").strip()
        trec = next((t for t in tlist if isinstance(t, dict) and ((th and t.get("id") == th) or (canon and str(((t.get("metadata") or {}).get("workerConfig") or {}).get("worker_name") or "").strip().lower() == canon.lower()))), None)
    trec = trec or {}; meta = trec.get("metadata") or {}; act, wcfg = meta.get("liveActivity") or {}, meta.get("workerConfig") or {}
    hsid = str((ov or {}).get("hermesSessionId") or act.get("hermesSessionId") or mrec.get("sessionId") or csess.get(str((ov or {}).get("contextId") or trec.get("contextId") or mrec.get("contextId") or "").strip()) or "").strip()
    toks, tps, tps_e = dict((ov or {}).get("tokens") or meta.get("tokens") or {}), float(ov["tps"] if ov and ov.get("tps") is not None else (act.get("tps") or 0.0)), bool(ov["tpsEstimated"] if ov else act.get("tpsEstimated", False))
    isk = bool(mrec.get("killed")) or str(mrec.get("state") or "").strip().lower() == "killed" or bool(ov and ov.get("state") == "killed")
    ws = _normalize_member_history_state(mrec.get("state"), killed=isk, task_state=(ov.get("rawState") or ov.get("state")) if ov else (trec.get("status") or {}).get("state"))
    wm, wp = mrec.get("model") or (ov or {}).get("model") or meta.get("resolvedModel") or wcfg.get("model"), mrec.get("provider") or meta.get("resolvedProvider") or wcfg.get("provider")
    ctool = (ov.get("currentTool") if ov else act.get("currentTool")) if (ws == "working" and not req_sub) else None
    bsubs = {str(s.get("sessionId") or ""): s for s in (mrec.get("subagents") or []) if isinstance(s, dict) and s.get("sessionId")}
    msgs, subs, hm, tot, lid, tsid, srej, cuse, cres, lac, lar = [], [], False, 0, since_id, hsid or None, bool(req_sub and not hsid), set(), set(), "", ""
    dbp = store.default_hermes_home() / "state.db"
    if hsid:
        with _ro_state_db(dbp) as (con, dino):
            if req_sub and con is None: tsid, srej = None, True
            elif con is not None:
                try:
                    sv = int((con.execute("PRAGMA schema_version").fetchone() or [-1])[0])
                    scols, mcols, vsubs = _sqlite_cols(con, "sessions", dbp, sv), _sqlite_cols(con, "messages", dbp, sv), set()
                    for cr in query_hermes_subagent_sessions(hsid, con=con):
                        if s_id := str(cr.get("sessionId") or ""):
                            vsubs.add(s_id); bs = bsubs.get(s_id) or {}; lbl = str(bs.get("label") or cr.get("title") or cr.get("subagentId") or s_id)
                            subs.append({**cr, "label": lbl, "title": str(cr.get("title") or lbl), "state": str(bs.get("state") or ("done" if cr.get("done") else "working"))})
                    fr = list(vsubs)
                    for _ in range(3):
                        if not fr or not {"id", "parent_session_id", "source"}.issubset(scols): break
                        fr = [did for dr in con.execute(f"SELECT id FROM sessions WHERE parent_session_id IN ({','.join('?' for _ in fr)}) AND source = 'subagent'", tuple(fr)).fetchall() if (did := str(dr["id"] or "")) and did not in vsubs and not vsubs.add(did)]
                    if req_sub:
                        if req_sub in vsubs: tsid = req_sub
                        else: tsid, srej = None, True
                    if tsid and {"id", "session_id"}.issubset(mcols):
                        crw = con.execute("SELECT COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS mid FROM messages WHERE session_id = ?", (tsid,)).fetchone()
                        tot, dmax = int(crw["cnt"]), int(crw["mid"])
                        sel = ", ".join(c if c in mcols else f"NULL AS {c}" for c in ("id", "role", "timestamp", "content", "reasoning", "reasoning_content", "display_metadata", "tool_calls", "tool_name", "tool_call_id", "compacted"))
                        if before_val > 0: rows = con.execute(f"SELECT {sel} FROM messages WHERE session_id = ? AND id < ? ORDER BY id DESC LIMIT ?", (tsid, before_val, clamped + 1)).fetchall(); hm, rows = len(rows) > clamped, list(reversed(rows[:clamped]))
                        elif since_id > 0: rows = con.execute(f"SELECT {sel} FROM messages WHERE session_id = ? AND id > ? ORDER BY id ASC LIMIT ?", (tsid, since_id, clamped + 1)).fetchall(); hm, rows = len(rows) > clamped, rows[:clamped]
                        else: rows = con.execute(f"SELECT {sel} FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?", (tsid, clamped + 1)).fetchall(); hm, rows = len(rows) > clamped, list(reversed(rows[:clamped]))
                        for mr in rows:
                            md = dict(mr); dm = _safe_json(md.get("display_metadata"), {})
                            rtok = dm.get("reasoning_tokens") if dm.get("reasoning_tokens") is not None else (dm.get("reasoningTokens") or dm.get("thinking_tokens") or 0)
                            mo = _mk_msg(int(md["id"]), str(md.get("role") or ""), md.get("timestamp"), _normalize_epoch_ms(md.get("timestamp")), md.get("content"), reasoning=md.get("reasoning") or md.get("reasoning_content"), reasoningTokens=max(0, int(rtok)) if not isinstance(rtok, bool) else 0, toolCalls=_safe_json(md.get("tool_calls"), []), toolName=md.get("tool_name"), toolCallId=md.get("tool_call_id"), compacted=bool(md.get("compacted")))
                            msgs.append(mo)
                            if mo["role"] == "assistant": lac, lar = str(mo.get("content") or "").strip(), str(mo.get("reasoning") or "").strip()
                        if msgs: lid = max(lid, msgs[-1]["id"])
                        if ov and ov.get("active") and ws == "working" and not req_sub: cuse, cres = _sync_committed_tc(con, dbp, dino, tsid, mcols, tot, dmax, msgs, since_id, hm)
                    if srej: toks, tps, tps_e, ctool = {}, 0.0, False, None
                    elif req_sub and tsid:
                        stoks, _, sex = query_hermes_session_stats(tsid, model=wm, con=con); msub = next((s for s in subs if s.get("sessionId") == tsid), None)
                        toks, wm, wp, tps, tps_e, ctool = stoks or (dict(msub.get("tokens") or {}) if msub else {}), sex.get("model") or (msub.get("model") if msub else wm), sex.get("billingProvider") or wp, float(msub.get("tps") or 0.0) if msub else 0.0, False, None
                    elif tsid and (not toks or not wm or not wp):
                        dtoks, _, dex = query_hermes_session_stats(tsid, model=wm, provider=wp, con=con)
                        toks, wm, wp = toks or dtoks, wm or dex.get("model"), wp or dex.get("billingProvider")
                except (sqlite3.Error, OSError): pass
    if bool(ov and ov.get("active") and ws == "working" and not req_sub and not srej) and ov:
        ft = [{**dict(it), **({"toolCallId": tc} if tc and not it.get("toolCallId") else {})} for it in (ov.get("toolTrace") or []) if isinstance(it, dict) for tc in [str(it.get("tool_call_id") or it.get("toolCallId") or "").strip()] if not (tc and ((it.get("event") == "tool_use" and (tc in cuse or tc in cres)) or (it.get("event") == "tool_result" and tc in cres)))]
        lt, lr = str(ov.get("transcript") or ""), str(ov.get("reasoning") or "")
        live_pl = {"active": True, "transcript": "" if (lt.strip() and lt.strip() == lac) else lt, "reasoning": "" if (lr.strip() and lr.strip() == lar) else lr, "currentTool": ov.get("currentTool"), "recentTools": list(ov.get("recentTools") or []), "toolTrace": ft, "startedAt": ov.get("startedAt"), "elapsedMs": max(0, int(ov.get("elapsedMs") or 0))}
    else:
        live_pl = {"active": False, "transcript": "", "reasoning": "", "currentTool": None, "recentTools": list((ov or {}).get("recentTools") or act.get("recentTools") or []) if not req_sub else [], "toolTrace": [], "startedAt": ((ov or {}).get("startedAt") or act.get("startedAt")) if not req_sub else None, "elapsedMs": max(0, int((ov or {}).get("elapsedMs") or act.get("elapsedMs") or 0)) if not req_sub else 0}
    return _env(sessionId=tsid, parentSessionId=hsid or None, messages=msgs, hasMore=hm, totalCount=tot, lastId=lid, tokens=toks, tps=tps, tpsEstimated=tps_e, currentTool=ctool, state=ws, model=wm, provider=wp, workdir=mrec.get("workdir") or wcfg.get("workdir") or smeta.get("workspace"), worktreePath=meta.get("worktreePath") or mrec.get("worktreePath"), worktreeBranch=meta.get("worktreeBranch") or mrec.get("worktreeBranch"), subagents=subs, live=live_pl, **({"subagentRejected": True} if srej else {}))


_query_hermes_session_stats, _query_hermes_subagent_sessions = query_hermes_session_stats, query_hermes_subagent_sessions
