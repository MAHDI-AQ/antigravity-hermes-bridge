"""antigravity-hermes-bridge plugin entry point: unconditionally registers tools, hooks, prompt section, and RPCs."""

from __future__ import annotations

import logging
from typing import Any, Mapping

from . import swarm_tools

logger = logging.getLogger(__name__)

TOOLSET = "antigravity-hermes-bridge"
PROMPT_SECTION_ID = "antigravity-hermes-bridge.worker"
PROMPT_SECTION_MAX_CHARS = swarm_tools.PROMPT_SECTION_MAX_CHARS


def _render_worker_prompt(session_info: Mapping[str, Any] | None = None) -> str:
    info = session_info or {}
    if info.get("platform") == "subagent":
        return ""
    sid = str(info.get("session_id") or "").strip() or None
    return swarm_tools.render_prompt_brief(sid)


def _on_post_compaction(**kwargs: Any) -> None:
    try:
        swarm_tools.migrate_compaction_binding(
            session_id=str(kwargs.get("session_id") or ""),
            old_session_id=str(kwargs.get("old_session_id") or ""),
            kind=kwargs.get("kind"),
            reason=kwargs.get("reason"),
        )
    except Exception:
        logger.debug("antigravity-hermes-bridge: post_compaction hook error", exc_info=True)


def _on_pre_llm_call(**kwargs: Any) -> None:
    try:
        sid = str(kwargs.get("session_id") or "").strip()
        if not sid:
            return None
        return swarm_tools.pre_llm_call_check(sid)
    except Exception:
        logger.debug("antigravity-hermes-bridge: pre_llm_call hook error", exc_info=True)
        return None


def _on_pre_verify(**kwargs: Any) -> None:
    try:
        attempt = int(kwargs.get("attempt") or 0)
        sid = str(kwargs.get("session_id") or "").strip()
        if not sid:
            return None
        claims = swarm_tools.get_unreleased_claims(sid)
        if not claims:
            return None
        return {
            "action": "continue",
            "message": (
                "Swarm Bridge warning: unreleased scope claim(s) still held ("
                + ", ".join(claims)
                + "). Call swarm_release before finishing if your edits are complete."
            ),
        }
    except Exception:
        logger.debug("antigravity-hermes-bridge: pre_verify hook error", exc_info=True)
        return None


def _rpc_bind_session(params: Mapping[str, Any] | None = None, *, session_id: str | None = None) -> dict[str, Any]:
    return swarm_tools.bind_session_rpc(params, session_id=session_id)


def _rpc_unbind_session(params: Mapping[str, Any] | None = None, *, session_id: str | None = None) -> dict[str, Any]:
    return swarm_tools.unbind_session_rpc(params, session_id=session_id)


def register(ctx: Any) -> None:
    """Unconditionally register all tools, hooks, prompt section, and session-binding RPCs."""
    if hasattr(ctx, "state"):
        swarm_tools.attach_state(ctx.state)

    for name in swarm_tools.SPECS:
        tool_schema = swarm_tools.schema(name)
        ctx.register_tool(
            name=name,
            toolset=TOOLSET,
            schema=tool_schema,
            handler=swarm_tools.handler(name),
            description=tool_schema["description"],
        )

    ctx.register_system_prompt_section(
        PROMPT_SECTION_ID,
        _render_worker_prompt,
        position="after_memory",
        max_chars=PROMPT_SECTION_MAX_CHARS,
    )

    ctx.register_hook("post_compaction", _on_post_compaction)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("pre_verify", _on_pre_verify)

    ctx.register_rpc("bind_session", _rpc_bind_session)
    ctx.register_rpc("unbind_session", _rpc_unbind_session)
