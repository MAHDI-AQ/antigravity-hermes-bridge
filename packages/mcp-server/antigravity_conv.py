"""Sanctioned `product.v1.ConversationService` client & model-effort resolver for Antigravity specialists."""
from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
import re
from typing import Any
import urllib.error
import urllib.request

import store

_ALLOWED_METHODS = frozenset({"CreateConversation", "GetConversation", "UpdateConversation", "ListConversations"})
_BANNED_RE = re.compile(r"(?:^|/|-|_)(?:claude|anthropic|opus|sonnet|haiku)(?:$|/|-|_|\d)", re.I)
_DEFAULT_EFFORT = {"neon": "xhigh", "carbon": "high", "hydrogen": "medium", "argon": "medium"}
_VALID_EFFORTS = {
    "neon": {"low", "medium", "high", "xhigh"},
    "carbon": {"low", "medium", "high"},
    "hydrogen": {"low", "medium", "high", "xhigh"},
    "argon": {"low", "medium", "high"},
}


def resolve_specialist_model(model: str | None = None, effort: str | None = None) -> str:
    """Resolve `(model, effort)` into an exact `gemini-4-*` slug while enforcing the permanent Claude/Anthropic ban."""
    raw_m = str(model or "hydrogen").strip().lower()
    raw_e = str(effort or "").strip().lower()
    if _BANNED_RE.search(raw_m) or "claude" in raw_m or "anthropic" in raw_m:
        raise ValueError(f"Banned model family rejected: {model!r} (Anthropic/Claude is permanently banned).")
    if raw_m in _DEFAULT_EFFORT:
        eff = raw_e or _DEFAULT_EFFORT[raw_m]
        if raw_m == "carbon" and eff == "xhigh":
            eff = "high"
        if eff not in _VALID_EFFORTS[raw_m]:
            raise ValueError(f"Unsupported effort {effort!r} for model {raw_m!r}; allowed: {sorted(_VALID_EFFORTS[raw_m])}.")
        return f"gemini-4-{raw_m}-{eff}"
    if raw_e and raw_m.startswith("gemini-4-") and not any(raw_m.endswith(f"-{x}") for x in ("low", "medium", "high", "xhigh")):
        return f"{raw_m}-{raw_e}"
    return raw_m


def _is_pid_alive(pid: int) -> bool:
    """Delegate liveness checks to `store.pid_alive` (safe on Windows where `os.kill(pid, 0)` sends CTRL_C_EVENT)."""
    return store.pid_alive(pid)


def call_conversation_service(
    ls_address: str,
    csrf_token: str,
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Call a documented `product.v1.ConversationService` RPC over Connect HTTP+JSON."""
    if method not in _ALLOWED_METHODS:
        raise ValueError(f"Unsupported ConversationService method: {method!r}")
    addr = str(ls_address or "").strip().removeprefix("http://").removeprefix("https://").rstrip("/")
    if not addr:
        raise ValueError("Antigravity Language Server address is empty.")
    req = urllib.request.Request(
        f"http://{addr}/product.v1.ConversationService/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": str(csrf_token or ""),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"ConversationService/{method} failed ({exc.code}): {body[:300]}") from exc


def discover_ls_endpoint(
    *,
    verify_conv_id: str | None = None,
    daemon_dir: Path | None = None,
) -> tuple[str, str]:
    """Resolve `(ls_address, csrf_token)` from env or live `daemon/hub_*.json`."""
    env_addr = str(os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    env_csrf = str(os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if env_addr and env_csrf:
        return env_addr, env_csrf

    ddir = daemon_dir or (Path.home() / ".gemini" / "antigravity" / "daemon")
    cands: list[tuple[float, str, str]] = []
    if ddir.is_dir():
        for fp in sorted(ddir.glob("hub_*.json")):
            with suppress(Exception):
                doc = json.loads(fp.read_text(encoding="utf-8"))
                pid = int(doc.get("pid") or 0)
                port = int(doc.get("httpPort") or 0)
                csrf = str(doc.get("csrfToken") or "").strip()
                if port > 0 and csrf and _is_pid_alive(pid):
                    cands.append((fp.stat().st_mtime, f"127.0.0.1:{port}", csrf))
    cands.sort(reverse=True)
    if not cands:
        raise RuntimeError("No live Antigravity Language Server found (ANTIGRAVITY_LS_ADDRESS unset and no live hub_*.json).")
    if verify_conv_id and len(cands) > 1:
        for _, addr, csrf in cands:
            with suppress(Exception):
                res = call_conversation_service(addr, csrf, "GetConversation", {"conversationId": verify_conv_id}, timeout=3.0)
                if (res.get("conversation") or {}).get("id"):
                    return addr, csrf
    return cands[0][1], cands[0][2]


def archive_specialist_conversations(
    conv_ids: list[str],
    *,
    ls_address: str | None = None,
    csrf_token: str | None = None,
    daemon_dir: Path | None = None,
) -> list[str]:
    """Best-effort archive of specialist conversations via `UpdateConversation(archived=True)`."""
    clean_ids = [str(c).strip() for c in conv_ids if str(c).strip()]
    if not clean_ids:
        return []
    try:
        addr, csrf = (ls_address, csrf_token) if (ls_address and csrf_token) else discover_ls_endpoint(daemon_dir=daemon_dir)
    except Exception:
        return []
    archived: list[str] = []
    for cid in clean_ids:
        with suppress(Exception):
            call_conversation_service(
                addr,
                csrf,
                "UpdateConversation",
                {"conversationId": cid, "annotations": {"archived": True}},
                timeout=5.0,
            )
            archived.append(cid)
    return archived
