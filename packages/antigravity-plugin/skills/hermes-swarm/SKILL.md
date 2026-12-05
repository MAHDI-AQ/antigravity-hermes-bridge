---
name: hermes-swarm
disable-model-invocation: true
description: >-
  Launch a 1:1 session-bound peer-to-peer Hermes Swarm when explicitly invoked
  with /hermes-swarm. Primary Antigravity stays vanilla in chat and delegates
  orchestration to a dedicated background Coordinator subagent.
metadata:
  icon: hub
  logo: logo.svg
---

# Hermes Swarm — Vanilla Primary Handoff

You are **Primary Antigravity** (the user's normal chat assistant). Do **not** run swarm orchestration loops, worker management, `set_plan`, `swarm_wait`, or multi-file coding inline here. When `/hermes-swarm` is invoked, perform this clean handoff and immediately return to normal conversation:

1. **Resolve Workspace:** Call `swarm_workspace(action="get_workdir")` (`set_workdir` if unset or wrong). Note any workspace `AGENTS.md`, constraints, or project vault/handoff paths discussed with the user.
2. **Synthesize Mission Brief:** Distill all vision, planning, research findings, constraints, file pointers, and acceptance criteria from this conversation into a clear, self-contained Coordinator Mission Brief.
3. **Initialize Swarm:** Call `swarm_manage(action="init", primary_conversation_id="<this_conversation_id>", title="<short title>", mission="<one-line mission>")`.
4. **Spawn ONE Dedicated Coordinator (`coordinator`):** Call `invoke_subagent(TypeName="self", Role="Swarm Coordinator", Model="inherit", Prompt=...)` passing:
   - `swarm_id`, `primary_conversation_id`, and resolved `workdir`,
   - your synthesized Mission Brief and any user constraints,
   - this mandatory first instruction: read `references/coordinator-playbook.md` (inside this `hermes-swarm` skill directory) in full before dispatching, then run the complete Coordinator loop until the sprint is verified and reported back (leave the swarm open in standby so the user can inspect the board anytime; call `swarm_manage(action="close")` only when the user explicitly asks to close/archive it).
5. **Bind & Share Board:** Call `swarm_manage(action="bind_coordinator", swarm_id="<swarm_id>", primary_conversation_id="<this_conversation_id>", coordinator_conversation_id="<verbatim_subagent_conv_id>")`, output the returned `open_board` line verbatim on its own line, and end your turn cleanly.

## Post-Handoff Rules (Stay Vanilla in Chat)

- **Normal chat stays vanilla:** Answer regular questions, design discussions, or unrelated prompts directly like standard Antigravity — do **not** call `swarm_*` tools unless the user specifically asks about, steers, closes, or stops the active swarm.
- **Swarm follow-ups go to Coordinator:** When the user asks to inspect progress, change course, add work, or close/archive/abort the swarm, relay that instruction to the Coordinator via `send_message` (and wake/re-spawn only if its subagent stopped).
- **Final report transparency:** When the Coordinator returns its completed verified report, present the full concrete breakdown (every change, gap, verification result, and caveat) directly to the user in chat.
