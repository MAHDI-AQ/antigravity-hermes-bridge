# Hermes Swarm MCP Server (`hermes-a2a`) — Architecture

Package Root: `packages/mcp-server/`  
Python Environment: `.venv` (deps: `mcp`, `httpx`, `pyyaml`, `starlette`, `uvicorn`)

## 1. Module Map

| File | Responsibility |
|---|---|
| `models.py` | Canonical Swarm v2 dataclasses and builders (`TaskState`, `Role`, `MemberState`, `MessageType`, `WorkerConfig`, `TaskView`). |
| `role_policy.py` | Local user/workspace role-and-model policy loader (`~/.config/hermes-swarm/role_policy.json`, `<ws>/.hermes-swarm/role_policy.json`, `HERMES_SWARM_ROLE_POLICY`), separating IDE frontier roles (`invoke_subagent`) from Hermes execution workers (`worker`/`implementer`, `monitor`, `narrator`). |
| `db.py` | SQLite WAL storage engine (`swarm.db`) backing atomic board posts, deliveries/leases, scope claims, member records, capability token verification, and conversation-to-swarm mappings. |
| `store.py` | 1:1 session-bound Swarm v2 store facade over `db.py` + filesystem helpers (`meta.json`, `board_archive.jsonl`, `registry.json`), Windows-safe locks, pre-resolve path validation (`assert_safe_local_path`, `is_path_within`), `resolve_swarm_for_conversation`, and PID-only server registry (`SwarmStore`). |
| `catalog.py` | Secret-free dynamic introspection of Hermes CLI, profiles, providers, models, aliases, toolsets, skills, and git status/diff. |
| `worktree.py` | Swarm-scoped isolated git worktree provisioning, diff inspection, removal, and pruning (`create_worktree`, `inspect_git_diff`, `prune_worktrees`). |
| `win_launcher.py` | Windows/cross-platform worker subprocess launcher fixing stdlib `_fallback_socketpair` ProactorEventLoop deadlocks, secret-stripping env allowlist (`build_worker_subprocess_env`), and hidden-window process-tree termination. |
| `gateway_client.py` | Local Hermes gateway WebSocket RPC client for `plugin.antigravity-hermes-bridge.bind_session`, `plugin.antigravity-hermes-bridge.unbind_session`, and `session.interrupt` during worker lifecycle & kill operations. |
| `board.py` | Unified event-driven Swarm v2 `BoardService`: monotonic `seq`, `@name`/`@#channel`/`@all` extraction, channels (`create`/`subscribe`/`unsubscribe`/`list`/`archive`), scope claims (`holder`), `plan`, `deliveries` leasing/acking, per-worker HMAC `cap_v1.*` token minting, and zero-cost `wait_for_update`. |
| `wakeup.py` | `MentionRouter` + background wakeup dispatcher: routes `@<peer>`, `@#<channel>`, and `@all` mentions into reactive deliveries and resumes sleeping Hermes workers. |
| `telemetry.py` | Billable token economy aggregation (`pureInput`, `cachedInput`, `cacheWrite`, `output`, `totalProcessed`, `cacheHitRate`, turn-delta TPS) and model context-window resolution. |
| `transcripts.py` | Read-only (`?mode=ro`) Hermes `state.db` and local Antigravity conversation transcript readers for Live Agent History Tabs plus conversation ID validation. |
| `workers.py` | Hermes worker spawn/resume/stream-json execution runner, session-binding RPC wiring, and Tier-3 `delegate_task` subagent extraction. |
| `runtime.py` | `SwarmRuntime` and `SwarmManager`: resolves runtimes 1:1 by `conversation_id` or explicit `swarm_id`, orchestrates worker lifecycle (`spawn`, `resume`, `switch_model`, `kill`), and replays pending mentions on turn completion. |
| `http_server.py` | Embedded/standalone Starlette server: mandatory CSPRNG Bearer-gated read-only observer endpoints (`/board*`, `/board/api/*`, `/board/ui` serving bundled sidecar `ui/`), and loopback scoped-capability (`/internal/board/*`, `/internal/deliveries/*`) APIs. |
| `server.py` | MCP stdio entrypoint exposing exactly 7 tools (`swarm_catalog`, `swarm_workspace`, `swarm_manage`, `swarm_worker`, `swarm_board_post`, `swarm_board_read`, `swarm_wait`). |

## 2. 1:1 Session Isolation & Peer-to-Peer Topology

1. **1:1 Conversation-Bound Swarms:** Each Antigravity conversation maps 1:1 to a single swarm (`derive_swarm_id(conversation_id=...)` -> `sanitize_swarm_id(conversation_id)`). There is no global `activeSwarmId`, no `GET /board/swarms` switcher, and no workspace fallback when resolving a conversation. Parallel sessions in the same workspace stay strictly isolated.
2. **Primary IDE Agent (`coordinator`):** Initializes the conversation's swarm (`swarm_manage(action="init", primary_conversation_id=...)`), surfaces `open_board`, publishes `set_plan`, registers IDE Specialists (`register_member`), spawns/manages Hermes Workers (`swarm_worker`), and closes the swarm cleanly (`close`).
3. **Peer-to-Peer Shared Board (IDE Specialists + Hermes Workers):** IDE Specialists (`invoke_subagent`) and Hermes Workers share one SQLite-WAL Swarm Board. Workers communicate via `packages/hermes-bridge` native `swarm_*` tools over loopback HTTP (`/internal/board/*`, `/internal/deliveries/*`) using `@<peer>`, `@#<channel>`, `@all`, or `@coordinator`.
4. **Tier-3 Leaf Subagents (`delegate_task`):** Spawned by Hermes workers; tracked read-only under board subagents and displayed nested under their parent worker in the Observer UI. Leaf subagents never post to the board and never emit wake events.

## 3. Hermes Session-Binding & Scoped Capability Token Invariant

`gateway_client.py` binds each Hermes worker session via `plugin.antigravity-hermes-bridge.bind_session` over local WebSocket RPC, provisioning a per-worker HMAC capability token (`cap_v1.*`) scoped strictly to `(swarm_id, member_name, role)`. Standalone worker subprocesses receive explicit `HERMES_SWARM_*` variables through `win_launcher.build_worker_subprocess_env()` (stripping IDE/provider secrets). `packages/hermes-bridge` speaks strictly over loopback HTTP with zero direct disk board fallback; on `kill`, `unbind_session` + `session.interrupt` revoke the binding and all `/internal/*` routes return `403 Forbidden`.

## 4. Verification

```bash
python -m py_compile *.py
python -m unittest discover -s tests -p "test_*.py" -v
```
