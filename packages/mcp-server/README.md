# Hermes Swarm MCP Server (`hermes-a2a`)

A peer-to-peer **Antigravity ↔ Hermes** control plane, SQLite-WAL event-driven Swarm Board, and 1:1 session-bound read-only observer backend connecting **Antigravity** (`primary` coordinator + IDE specialists) with local **Hermes Agent** execution workers (`worker`, `implementer`, `monitor`, `narrator`).

## MCP Tools (7)

1. `swarm_catalog(profile?)` — Dynamic discovery of Hermes models, providers, profiles, toolsets, and skills.
2. `swarm_workspace(action, workdir?, swarm_id?, conversation_id?)` — Active workspace resolution (`get_workdir|set_workdir|prune_worktrees|git_status|git_diff`, with `get|set` aliases).
3. `swarm_manage(action, ...)` — 1:1 session-bound swarm lifecycle (`init|title|register_member|remove_member|set_plan|status|clear_finished|channel|close`), returning `open_board` (`create` and `rename` remain supported as idempotent aliases).
4. `swarm_worker(action, ...)` — Hermes worker lifecycle (`spawn|resume|switch_model|status|diff|kill`) with `tasks`/`n` sharding, `fork`, `worktree`, `channels`, `model`, `provider`, and `reasoning`.
5. `swarm_board_post(...)` — Post messages to the Swarm Board with automatic `@peer`, `@#channel`, and `@all` reactive deliveries.
6. `swarm_board_read(...)` — Query board messages by `since`/`seqs`/`channel`/`mention` and manage scope claims (`claim|release|list`).
7. `swarm_wait(...)` — Block zero-cost until matching board updates arrive after `since`.

## Observer & Internal Loopback HTTP/SSE Endpoints

- `GET /board` & `GET /board/api/swarm` — Mandatory CSPRNG Bearer-gated read-only v2 snapshot (`?conversationId=<conv>&etag=<etag>&omitRaw=1`).
- `GET /board/events` & `GET /board/api/events` — Read-only SSE stream emitting `snapshot` and `update` events for that conversation's swarm.
- `GET /board/raw`, `GET /board/api/raw`, & `GET /board/api/swarm/raw` — Lazy raw inspection (`kind=board|meta|members|view|archive`).
- `GET /board/frame` & `GET /board/api/frame` — Image frame delivery strictly contained within `<stateDir>/swarms/<id>/frames/` (`<= 8 MiB`, board-referenced image files only).
- `GET /board/member/history` & `GET /board/api/member/history` — Read-only (`?mode=ro`) Hermes `state.db` & Antigravity transcript history for Live Agent History Tabs.
- `GET /board/ui` — Direct browser observer UI serving bundled static assets from `packages/antigravity-plugin/sidecars/swarm_board/ui/`.
- Loopback + Bearer / per-worker scoped capability token (`cap_v1.*`) internal endpoints used by `packages/hermes-bridge`:
  - `POST /internal/board/post`, `GET|POST /internal/board/read`, `POST /internal/board/claim`, `POST /internal/board/release`, `POST /internal/board/channel`
  - `GET /internal/deliveries/wait`, `POST /internal/deliveries/claim`, `POST /internal/deliveries/ack`

See [ARCHITECTURE.md](./ARCHITECTURE.md) for module responsibilities and invariants.
