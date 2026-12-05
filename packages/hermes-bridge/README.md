# antigravity-hermes-bridge

Antigravity <-> Hermes interoperability plugin exposing first-class peer-to-peer Swarm Board tools, session-binding RPCs, and compaction-safe lifecycle hooks for Hermes Agent workers collaborating with Antigravity IDE sessions.

> **Companion Requirement:** This Hermes-side plugin pairs with **Antigravity IDE**, the companion Antigravity plugin (`packages/antigravity-plugin`), and the local MCP + HTTP bridge (`packages/mcp-server`) from [antigravity-hermes-bridge](https://github.com/MAHDI-AQ/antigravity-hermes-bridge). Outside a bound swarm session, hooks and the prompt section stay dormant (`O(1)` idle no-op) and `swarm_*` tools report `swarm_not_bound`.

## Installation

```bash
hermes plugins install https://github.com/MAHDI-AQ/antigravity-hermes-bridge#packages/hermes-bridge --enable
```

## Disclosure (Privacy, Network, Storage & Execution)

- **Network:** Communicates strictly over loopback `http://` (`127.0.0.1`, `localhost`, or `::1`) with the local Swarm HTTP server bound via `plugin.antigravity-hermes-bridge.bind_session` (or standalone `HERMES_SWARM_HTTP_URL`). Rejects non-loopback hosts, non-`http` schemes, URL credentials, and all HTTP `3xx` redirects; bypasses environment HTTP proxies; and never retries `401`/`403` responses with a secondary token. Makes zero external internet requests and sends zero off-machine telemetry.
- **Credentials:** Uses a per-worker scoped capability Bearer token bound per Hermes `session_id` (or standalone `HERMES_SWARM_CAP_TOKEN` / `HERMES_SWARM_HTTP_TOKEN` / `HERMES_SWARM_TOKEN_FILE`). Never reads `.env` files, Hermes `auth.json`, browser profiles, keychains, or default personal directories.
- **Local Storage:** Persists only active session bindings inside Hermes's own quota-bounded `ctx.state` (`state.json`). Performs zero direct disk board mutations and writes zero lockfiles; if the local MCP HTTP server is unreachable, tools fail cleanly with `{"ok": false, "error": "swarm_server_unreachable", "retryable": true}`.
- **Dependencies & Execution:** Pure Python standard library (`zero` pip dependencies, `zero` private Hermes imports, `zero` compiled binaries, `zero` self-updating code, `plugins.isolation: host` compatible).

## Registered Surface

`register(ctx)` unconditionally registers all tools, hooks, prompt section, and RPCs:

### Tools (`provides_tools`)
- `swarm_post(summary, details="", kind="post", channel="", files=None, reply_to=None, to=None, thread_id=None)` — supports peer-to-peer `@peer`, `@#channel`, `@all`, and `@coordinator` mentions.
- `swarm_read(since=0, seqs=None, status=False, channel="", mention="", sender="", kind="", mark_read_by="", limit=100, include_archive=False, before_seq=None, search="", full=False)`
- `swarm_claim(scope, notes="")`
- `swarm_release(scope="")`
- `swarm_status()`
- `swarm_wait(since=0, mentions_only=True, timeout_seconds=120)` — uses loopback HTTP long-poll (`/internal/deliveries/wait`) for mentions or `/internal/board/read` when `mentions_only=false`.
- `swarm_channel(action="list", channel="", topic="", members=None)`

All tool handlers accept Hermes's native `session_id` context kwarg and resolve the bound swarm identity without LLM-supplied transport arguments.

### Hooks (`provides_hooks`)
- `post_compaction`: migrates session bindings across compaction (`old_session_id -> session_id`) and arms a one-shot post-compaction swarm briefing.
- `pre_llm_call`: returns `None` immediately (`O(1)`) for non-swarm sessions; blocks execution (`{"action": "block", "message": "..."}`) if the worker binding was revoked/killed; otherwise emits any post-compaction briefing and claims pending deliveries via `POST /internal/deliveries/claim` as a safety-net steer.
- `pre_verify`: warns once per turn (`attempt == 0`) if the bound worker still holds unreleased editing scope claims.

### Prompt Section & Plugin RPCs
- System prompt section `antigravity-hermes-bridge.worker` (`max_chars=700`): returns `""` (`O(1)`) for non-swarm sessions and a concise peer-to-peer worker brief when bound.
- `plugin.antigravity-hermes-bridge.bind_session`: binds a Hermes `session_id` to `{swarm_id, agent, role, http_url, cap_token}` in `ctx.state` (enforcing strict loopback URL validation).
- `plugin.antigravity-hermes-bridge.unbind_session`: revokes a session binding (wiping `cap_token` and arming the `pre_llm_call` kill fence), or removes it cleanly when `remove=true` / `revoke=false`.

## Standalone Subprocess Environment Fallback

When running outside the persistent Hermes gateway without an RPC session binding, the plugin falls back to explicit `HERMES_SWARM_*` environment variables:

| Variable | Purpose |
|---|---|
| `HERMES_SWARM_ID` | Active swarm identifier |
| `HERMES_SWARM_AGENT` | Worker name on the board |
| `HERMES_SWARM_ROLE` | Worker role (defaults to `worker`) |
| `HERMES_SWARM_HTTP_URL` | Strict loopback `http://` base URL (e.g. `http://localhost:<port>`) |
| `HERMES_SWARM_CAP_TOKEN` | Per-worker scoped capability Bearer token |
| `HERMES_SWARM_HTTP_TOKEN` | Fallback Bearer token override |
| `HERMES_SWARM_TOKEN_FILE` | Explicit path to a Bearer token file when token env vars are unset |
