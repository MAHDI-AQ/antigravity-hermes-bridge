"""O(1) live ring buffers, canonical disjoint token economy, decode/mean TPS, and memoized context limits."""

from __future__ import annotations

import json, re, threading, time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import yaml

import role_policy as role_policy_mod, store

MAX_PERSISTED_TASKS = 200
_TOOL_TRACE_LIMIT, _RECENT_TOOLS_LIMIT, _SUBAGENT_RECENT_TOOLS_LIMIT = 80, 12, 5
_LIVE_TRANSCRIPT_MAX_CHARS, _TAIL_PREVIEW_MAX_CHARS, _CONTEXT_MEMO_MAX = 32_768, 280, 256
_SECRET_INPUT_KEYS = frozenset({"token", "secret", "password", "passwd", "api_key", "apikey", "authorization", "auth", "cap_token", "bearer", "credential", "credentials", "private_key", "access_token", "refresh_token", "client_secret"})
_SECRET_SUBS = ("token", "secret", "password", "passwd", "api_key", "apikey", "authorization", "credential", "private_key")
_INLINE_SECRET_RE = re.compile(r"(?i)\b(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}|cap_v1\.[A-Za-z0-9._-]{8,})")
_PREVIEW_KEYS = ("path", "file_path", "target_path", "command", "cmd", "query", "pattern", "url", "goal", "task", "scope", "summary", "action", "name")
_DEFAULT_LIMITS = (("900k", 900_000), ("1m", 1_000_000), ("gpt-6", 272_000), ("gpt-5", 272_000), ("o3", 200_000), ("o4", 200_000), ("claude-", 200_000), ("gemini-", 1_000_000), ("deepseek-v4", 1_000_000), ("deepseek", 131_072), ("kimi", 256_000), ("mistral", 131_072), ("qwen", 131_072), ("llama", 131_072), ("glm", 131_072), ("minimax", 204_800), ("step", 256_000))
_YAML_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
_YAML_LOCK = threading.Lock()
_LIMIT_MEMO: OrderedDict[tuple[Any, ...], int] = OrderedDict()


class _RollingTextRing:
    __slots__ = ("_chunks", "_chars", "_max")

    def __init__(self, max_chars: int = _LIVE_TRANSCRIPT_MAX_CHARS) -> None:
        self._chunks: deque[str] = deque(); self._chars, self._max = 0, max(256, int(max_chars))

    def append(self, delta: str) -> None:
        if not delta: return
        if len(delta) >= self._max:
            self._chunks.clear(); t = delta[-self._max :]; self._chunks.append(t); self._chars = len(t); return
        self._chunks.append(delta); self._chars += len(delta)
        while self._chars > self._max and self._chunks:
            ex, h = self._chars - self._max, self._chunks[0]
            if len(h) <= ex: self._chunks.popleft(); self._chars -= len(h)
            else: self._chunks[0] = h[ex:]; self._chars -= ex; break

    def clear(self) -> None: self._chunks.clear(); self._chars = 0
    def text(self) -> str: return "".join(self._chunks) if self._chunks else ""


class LiveStreamBuffer:
    """Per-task O(1) streaming state (rolling 280-char preview + deque transcript/reasoning/tool trace)."""

    __slots__ = ("_transcript", "_reasoning", "tail_preview", "tool_trace")

    def __init__(self) -> None:
        self._transcript, self._reasoning = _RollingTextRing(), _RollingTextRing()
        self.tail_preview, self.tool_trace = "", deque(maxlen=_TOOL_TRACE_LIMIT)

    def append_transcript(self, delta: str) -> str:
        if delta: self._transcript.append(delta); self.tail_preview = (self.tail_preview + delta)[-_TAIL_PREVIEW_MAX_CHARS:]
        return self.tail_preview

    def append_reasoning(self, delta: str) -> None:
        if delta: self._reasoning.append(delta)

    def reset_step(self) -> None: self._transcript.clear(); self._reasoning.clear()
    def append_tool_trace(self, entry: dict[str, Any]) -> None: self.tool_trace.append(entry)

    def __getitem__(self, key: str) -> Any:
        if key == "liveTranscript": return self._transcript.text()
        if key == "liveReasoning": return self._reasoning.text()
        if key == "liveToolTrace": return list(self.tool_trace)
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key == "liveTranscript": self._transcript.clear(); self.tail_preview = ""; self.append_transcript(str(value or ""))
        elif key == "liveReasoning": self._reasoning.clear(); self.append_reasoning(str(value or ""))
        elif key == "liveToolTrace":
            self.tool_trace.clear()
            for it in value or ():
                if isinstance(it, dict): self.tool_trace.append(dict(it))
        else: raise KeyError(key)

    def snapshot(self) -> dict[str, Any]:
        return {"liveTranscript": self._transcript.text(), "liveReasoning": self._reasoning.text(), "liveToolTrace": [dict(x) for x in self.tool_trace]}


class TurnTelemetryTracker:
    """Separates per-turn decode TPS (post-TTFT) and non-tool LLM active time from cumulative mean TPS."""

    def __init__(self, *, prior_output_tokens: int = 0, prior_decode_ms: int = 0, started_mono: float | None = None) -> None:
        now = time.monotonic() if started_mono is None else started_mono
        self.turn_started_mono, self.prior_output_tokens, self.prior_decode_ms = now, max(0, int(prior_output_tokens)), max(0, int(prior_decode_ms))
        self.first_token_mono: float | None = None
        self.turn_ttft_ms: int | None = None
        self._decode_start: float | None = None
        self._decode_ms_acc, self._llm_span_start, self._llm_active_acc, self._tool_depth, self.streamed_chars = 0.0, now, 0.0, 0, 0

    def on_token_delta(self, chars: int, *, now_m: float | None = None) -> None:
        now = time.monotonic() if now_m is None else now_m
        if chars > 0: self.streamed_chars += int(chars)
        if self.first_token_mono is None: self.first_token_mono, self.turn_ttft_ms = now, max(0, int(round((now - self.turn_started_mono) * 1000.0)))
        if self._decode_start is None: self._decode_start = now
        if self._tool_depth == 0 and self._llm_span_start is None: self._llm_span_start = now

    def on_tool_start(self, *, now_m: float | None = None) -> None:
        now = time.monotonic() if now_m is None else now_m
        if self._decode_start is not None: self._decode_ms_acc += max(0.0, (now - self._decode_start) * 1000.0); self._decode_start = None
        if self._tool_depth == 0 and self._llm_span_start is not None: self._llm_active_acc += max(0.0, (now - self._llm_span_start) * 1000.0); self._llm_span_start = None
        self._tool_depth += 1

    def on_tool_end(self, *, now_m: float | None = None) -> None:
        now = time.monotonic() if now_m is None else now_m
        self._tool_depth = max(0, self._tool_depth - 1)
        if self._tool_depth == 0 and self._llm_span_start is None: self._llm_span_start = now

    def on_turn_end(self, *, now_m: float | None = None) -> None:
        now = time.monotonic() if now_m is None else now_m
        if self._decode_start is not None: self._decode_ms_acc += max(0.0, (now - self._decode_start) * 1000.0); self._decode_start = None
        if self._llm_span_start is not None: self._llm_active_acc += max(0.0, (now - self._llm_span_start) * 1000.0); self._llm_span_start = None
        self._tool_depth = 0

    def compute_metrics(self, *, session_output_tokens: int, elapsed_ms: int | None = None, now_m: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now_m is None else now_m
        el_ms = max(0, int((now - self.turn_started_mono) * 1000)) if elapsed_ms is None else max(0, int(elapsed_ms))
        tdec = max(0, int(round(self._decode_ms_acc + ((now - self._decode_start) * 1000.0 if self._decode_start is not None else 0.0))))
        lms = max(0, int(round(self._llm_active_acc + ((now - self._llm_span_start) * 1000.0 if self._llm_span_start is not None else 0.0))))
        sout = max(0, int(session_output_tokens)); tout = max(0, sout - self.prior_output_tokens)
        eff = tdec if tdec >= 50 else (lms if lms >= 50 else el_ms)
        sdec = self.prior_decode_ms + eff
        if tout > 0 and eff > 0: ttps, est = compute_tps(tout, eff), False
        elif self.streamed_chars > 0 and eff > 200: ttps, est = round(max(1, self.streamed_chars // 4) / (eff / 1000.0), 1), True
        else: ttps, est = 0.0, False
        mtps = compute_tps(sout, sdec) if (sout > 0 and sdec > 0) else ttps
        return {"elapsedMs": el_ms, "turnDecodeMs": tdec, "turnTtftMs": self.turn_ttft_ms, "turnOutputTokens": tout, "sessionDecodeMs": sdec, "sessionOutputTokens": sout, "llmActiveMs": sdec, "tps": ttps, "meanTps": mtps, "tpsEstimated": est, "streamedChars": self.streamed_chars}


def _is_secret_key(key: str) -> bool:
    kl = str(key or "").strip().lower()
    return kl in _SECRET_INPUT_KEYS or any(s in kl for s in _SECRET_SUBS)


def sanitize_tool_input(raw_input: Any, *, _depth: int = 0) -> Any:
    if _depth > 4: return "[nested]"
    if isinstance(raw_input, str):
        c = _INLINE_SECRET_RE.sub("[REDACTED]", raw_input)
        return c[:1500] + ("...[truncated]" if len(c) > 1500 else "")
    if isinstance(raw_input, dict):
        out = {}
        for k, v in list(raw_input.items())[:25]:
            ks = str(k)
            if _is_secret_key(ks): out[ks] = "[REDACTED]"
            elif isinstance(v, str): c = _INLINE_SECRET_RE.sub("[REDACTED]", v); out[ks] = c[:1000] + ("...[truncated]" if len(c) > 1000 else "")
            elif isinstance(v, (dict, list)): out[ks] = sanitize_tool_input(v, _depth=_depth + 1)
            else: out[ks] = v
        return out
    return [sanitize_tool_input(i, _depth=_depth + 1) for i in raw_input[:25]] if isinstance(raw_input, list) else raw_input


def format_tool_preview(tool_name: str, raw_input: Any) -> str:
    if raw_input is None: return ""
    if isinstance(raw_input, dict):
        if isinstance(raw_input.get("targets"), dict) and raw_input["targets"]: raw_input = raw_input["targets"]
        if tool_name == "delegate_task" and isinstance(raw_input.get("tasks"), list):
            ts = raw_input["tasks"]
            fg = str(ts[0].get("goal") or ts[0].get("task") or "").strip() if (ts and isinstance(ts[0], dict)) else ""
            txt = f"{len(ts)} tasks" + (f": {fg}" if fg else "")
            return re.sub(r"\s+", " ", txt)[:77] + ("..." if len(txt) > 80 else "")
        ck, val = next(((k, raw_input[k]) for k in _PREVIEW_KEYS if k in raw_input and raw_input[k] not in (None, "", [], {}) and not _is_secret_key(k)), ("", None))
        if val is None: ck, val = next(((str(k), v) for k, v in raw_input.items() if not _is_secret_key(str(k)) and v not in (None, "", [], {})), ("", None))
        s = re.sub(r"\s+", " ", _INLINE_SECRET_RE.sub("[REDACTED]", json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val or ""))).strip()
        if ck in ("path", "file_path", "target_path") and ("/" in s or "\\" in s):
            ps = [p for p in s.replace("\\", "/").split("/") if p]; s = "/".join(ps[-2:]) if len(ps) >= 2 else (ps[-1] if ps else s)
    else: s = re.sub(r"\s+", " ", _INLINE_SECRET_RE.sub("[REDACTED]", str(raw_input))).strip()
    return s[:77] + "..." if len(s) > 80 else s


def elapsed_ms(start_iso: str | None, *, ended_at: str | None = None) -> int:
    if not start_iso: return 0
    try:
        ds = datetime.fromisoformat(str(start_iso).replace("Z", "+00:00"))
        de = datetime.fromisoformat(str(ended_at).replace("Z", "+00:00")) if ended_at else datetime.now(timezone.utc)
        return max(0, int((de - ds).total_seconds() * 1000))
    except Exception: return 0


def duration_seconds(start_iso: str | None, *, ended_at: str | None = None) -> int | None:
    return elapsed_ms(start_iso, ended_at=ended_at) // 1000 if start_iso else None


def compute_tps(output_tokens: int, elapsed_ms_val: int) -> float:
    return round(float(output_tokens) / (float(elapsed_ms_val) / 1000.0), 1) if (output_tokens > 0 and elapsed_ms_val > 0) else 0.0


def compute_cache_hit_rate(pure_input: int, cached_input: int, cache_write: int = 0) -> float:
    denom = max(0, int(pure_input)) + max(0, int(cached_input)) + max(0, int(cache_write))
    return round(max(0, int(cached_input)) / float(denom), 4) if (denom > 0 and cached_input > 0) else 0.0


def _read_yaml_cached(path: Path) -> tuple[tuple[int, int, int], dict[str, Any]]:
    try: st = path.stat(); sig = (int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
    except OSError: return (0, 0, 0), {}
    with _YAML_LOCK:
        if (hit := _YAML_CACHE.get(str(path))) and hit[0] == sig: return sig, hit[1]
    try: p = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace")); data = p if isinstance(p, dict) else {}
    except Exception: data = {}
    with _YAML_LOCK: _YAML_CACHE[str(path)] = (sig, data)
    return sig, data


def _pos_int(v: Any) -> int:
    try: return max(0, int(v)) if v is not None and not isinstance(v, bool) else 0
    except (TypeError, ValueError): return 0


def resolve_context_limit(model: str | None, provider: str | None = None, base_url: str | None = None) -> int:
    ml, pl, bc, hh = str(model or "").strip().lower(), str(provider or "").strip().lower(), str(base_url or "").strip().rstrip("/").lower(), store.default_hermes_home()
    csig, cdoc = _read_yaml_cached(hh / "context_length_cache.yaml")
    gsig, gdoc = _read_yaml_cached(hh / "config.yaml")
    custom, mkey = role_policy_mod.get_model_context_limits(), (str(hh), ml, pl, bc, csig, gsig)
    if not custom:
        with _YAML_LOCK:
            if mkey in _LIMIT_MEMO: _LIMIT_MEMO.move_to_end(mkey); return _LIMIT_MEMO[mkey]
    res, cmap = 0, cdoc.get("context_lengths") if isinstance(cdoc.get("context_lengths"), dict) else {}
    if ml and cmap:
        if bc: res = next((_pos_int(v) for k, v in cmap.items() if str(k).rstrip("/").lower() == f"{ml}@{bc}" and _pos_int(v)), 0)
        if not res: res = next((_pos_int(v) for k, v in cmap.items() if (str(k).lower().split("@", 1)[0] == ml or str(k).lower().split("@", 1)[0].endswith(f"/{ml}")) and _pos_int(v)), 0)
    if not res and isinstance(gdoc, dict):
        for cp in gdoc.get("custom_providers") or []:
            if isinstance(cp, dict) and isinstance(cp.get("models"), dict) and (r := next((_pos_int(mv.get("context_length")) for mk, mv in cp["models"].items() if str(mk).lower() == ml and isinstance(mv, dict) and _pos_int(mv.get("context_length"))), 0)):
                res = r; break
        if not res and isinstance(ms := gdoc.get("model"), dict):
            mp = ms.get("providers")
            ents = [pv for pv in (mp.values() if isinstance(mp, dict) else (mp if isinstance(mp, list) else [])) if isinstance(pv, dict)]
            if isinstance(mp, dict): res = next((_pos_int(pv.get("context_length")) for pk, pv in mp.items() if str(pk).lower() == ml and isinstance(pv, dict) and _pos_int(pv.get("context_length"))), 0)
            for pv in ents if not res else ():
                if isinstance(pv.get("models"), dict): res = next((_pos_int(mv.get("context_length")) for mk, mv in pv["models"].items() if str(mk).lower() == ml and isinstance(mv, dict) and _pos_int(mv.get("context_length"))), 0)
                if not res and _pos_int(pv.get("context_length")) and str(pv.get("default") or "").strip().lower() == ml: res = _pos_int(pv["context_length"])
                if res: break
            if not res and _pos_int(ms.get("context_length")) and (not ml or not str(ms.get("default") or "").strip() or str(ms.get("default") or "").strip().lower() == ml): res = _pos_int(ms["context_length"])
    if not res and ml: res = custom.get(ml) or next((l for p, l in custom.items() if p in ml), 0) or next((l for p, l in _DEFAULT_LIMITS if p in ml), 0)
    if not custom:
        with _YAML_LOCK:
            _LIMIT_MEMO[mkey] = res; _LIMIT_MEMO.move_to_end(mkey)
            while len(_LIMIT_MEMO) > _CONTEXT_MEMO_MAX: _LIMIT_MEMO.popitem(last=False)
    return res


def normalize_tokens_dict(raw: dict[str, Any] | None, *, context_used: int = 0, context_limit: int = 0) -> dict[str, Any]:
    """Canonical disjoint token schema (deletes broken `raw_inp - cache_read` double-deduction cliff)."""
    src = raw if isinstance(raw, dict) else {}
    def _iof(*ks: str) -> int: return next((_pos_int(src.get(k)) for k in ks if src.get(k) is not None and not isinstance(src.get(k), bool)), 0)
    def _has(*ks: str) -> bool: return any(src.get(k) is not None and not isinstance(src.get(k), bool) for k in ks)
    out = _iof("output", "output_tokens", "completion_tokens")
    cr = _iof("cachedInput", "cacheRead", "cache_read", "cache_read_tokens") or next((_pos_int(src[dk].get("cached_tokens") or src[dk].get("cache_read_tokens")) for dk in ("prompt_tokens_details", "input_tokens_details") if isinstance(src.get(dk), dict) and _pos_int(src[dk].get("cached_tokens") or src[dk].get("cache_read_tokens"))), 0)
    cw = _iof("cacheWrite", "cache_write", "cache_write_tokens")
    rs = _iof("reasoning", "reasoning_tokens") or next((_pos_int(src[dk].get("reasoning_tokens")) for dk in ("completion_tokens_details", "output_tokens_details") if isinstance(src.get(dk), dict) and _pos_int(src[dk].get("reasoning_tokens"))), 0)
    dk = ("pureInput", "pure_input", "uncachedInput", "uncached_input", "uncached_input_tokens", "input", "input_tokens")
    pin = _iof(*dk) if _has(*dk) else (max(0, _iof("prompt_tokens") - cr - cw) if _has("prompt_tokens") else 0)
    tot, cu, cl = pin + cr + cw + out, _iof("contextUsed", "context_used", "context_tokens") or max(0, int(context_used or 0)), _iof("contextLimit", "context_limit", "context_length") or max(0, int(context_limit or 0))
    rp = src.get("contextPct") if src.get("contextPct") is not None else src.get("context_pct")
    if cu > 0 and cl > 0: cpct = round(min(100.0, (cu / cl) * 100.0), 1)
    else:
        try: cpct = round(float(rp), 1) if rp is not None else 0.0
        except (TypeError, ValueError): cpct = 0.0
    return {"input": pin, "pureInput": pin, "uncachedInput": pin, "output": out, "cacheRead": cr, "cachedInput": cr, "cacheWrite": cw, "reasoning": rs, "total": tot, "totalProcessed": tot, "new": pin + out, "cacheHitRate": compute_cache_hit_rate(pin, cr, cw), "contextUsed": cu, "contextLimit": cl, "contextPct": cpct}


def normalize_subagent_record(rec: dict[str, Any], *, context_limit: int = 0, included_in_parent: bool = False) -> dict[str, Any]:
    out = dict(rec); rt = out.get("tokens") if isinstance(out.get("tokens"), dict) else {}
    nt = normalize_tokens_dict(rt, context_used=int(out.get("contextUsed") or rt.get("contextUsed") or 0), context_limit=int(context_limit or out.get("contextLimit") or rt.get("contextLimit") or 0))
    out.update({"tokens": nt, "cacheRead": nt["cacheRead"], "cacheWrite": nt["cacheWrite"], "contextUsed": nt["contextUsed"], "contextLimit": nt["contextLimit"], "contextPct": nt["contextPct"], "includedInParent": bool(out.get("includedInParent", included_in_parent))})
    return out


_sanitize_tool_input, _format_tool_preview = sanitize_tool_input, format_tool_preview
_resolve_context_limit, _normalize_tokens_dict = resolve_context_limit, normalize_tokens_dict
_compute_tps, _elapsed_ms, _duration_seconds = compute_tps, elapsed_ms, duration_seconds
