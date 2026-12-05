# Configuration Guide

Hermes Swarm works with zero manual configuration after running `scripts/install.py`. All tunables below are optional environment variables or Hermes `config.yaml` entries.

---

## MCP Server (`packages/mcp-server`)

| Variable | Default | Description |
|---|---|---|
| `HERMES_HOME` | `%LOCALAPPDATA%\hermes` (Win) / `~/.hermes` (Unix) | Hermes Agent root containing `config.yaml`, `state.db`, and `plugins/` |
| `HERMES_A2A_STATE_DIR` | `<mcp_dir>/state` | Swarm state, `registry.json`, `internal_token`, and per-swarm JSONL logs |
| `HERMES_A2A_HTTP_HOST` | `127.0.0.1` | Loopback bind address for observer & internal HTTP/SSE APIs |
| `HERMES_A2A_HTTP_PORT` | `0` (ephemeral, `9910` preferred when free) | Port for HTTP/SSE API; discovered automatically by sidecar via `registry.json` |
| `HERMES_A2A_HTTP_TOKEN` | `<stateDir>/internal_token` | Shared Bearer token protecting `/internal/*` endpoints |
| `HERMES_A2A_DEFAULT_WORKDIR` | Workspace resolved from MCP | Fallback working directory when `set_workdir` has not been called |
| `HERMES_SWARM_ROLE_POLICY` | `~/.config/hermes-swarm/role_policy.json` -> `~/.hermes-swarm.json` | Optional user-level JSON policy separating IDE frontier roles from Hermes execution roles (`enforcement`: `"warn"` / `"reject"` / `"off"`) and setting local `hermes_worker_defaults` |
| `HERMES_SWARM_URL_HOSTS` | `url_hosts.json` | Optional extra allowlisted hostnames inside observer link detection |

## Local Role & Model Policy (`~/.config/hermes-swarm/role_policy.json`)

Keep personal IDE tier preferences and Hermes worker model defaults external to any project repo via `~/.config/hermes-swarm/role_policy.json` (or `HERMES_SWARM_ROLE_POLICY`). Untrusted repository workspaces are never read for security/model policy. Example:

```json
{
  "version": 1,
  "enforcement": "reject",
  "ide_only_roles": [
    "researcher", "research", "architect", "design",
    "planner", "plan", "consult", "consultant",
    "verifier", "verify", "reviewer", "auditor"
  ],
  "hermes_execution_roles": ["worker", "implementer", "monitor", "narrator"],
  "ide_subagent_preferences": {
    "tool": "invoke_subagent",
    "type_name": "self"
  },
  "hermes_worker_defaults": {
    "model": null,
    "provider": null
  }
}
```

- When `enforcement` is `"reject"`, `swarm_worker(action="spawn")` blocks spawns matching `ide_only_roles` unless `allow_ide_only_role=True` is passed explicitly. Default (when no file exists) is `"off"`.
- `swarm_manage(action="init"|"status")` and `swarm_catalog()` return the active `role_policy` so Coordinators always see local preferences at runtime.

---

## Context Window Resolution (`config.yaml`)

When using custom OpenAI-compatible providers in Hermes (`custom:<provider>`), declare `context_length` in Hermes `config.yaml` under `model` or `custom_providers` so both Hermes compaction and Swarm Telemetry display accurate `used / limit (% CTX)`:

```yaml
model:
  default: my-long-context-model
  context_length: 1048576

custom_providers:
  - name: my-provider
    models:
      my-long-context-model:
        context_length: 1048576
```

---

## Hermes Bridge (`packages/hermes-bridge`)

Hermes gateway workers are bound automatically via `plugin.antigravity-hermes-bridge.bind_session` RPC; standalone subprocess workers receive explicit `HERMES_SWARM_*` environment variables when spawned by `packages/mcp-server`:

| Variable | Purpose |
|---|---|
| `HERMES_SWARM_ID` | Active 1:1 swarm identifier |
| `HERMES_SWARM_AGENT` | Worker's roster name on the board |
| `HERMES_SWARM_ROLE` | Role (`worker`, `implementer`, `monitor`, `narrator`) |
| `HERMES_SWARM_HTTP_URL` | Strict loopback HTTP base URL (`http://127.0.0.1:<port>`) |
| `HERMES_SWARM_CAP_TOKEN` | Per-worker scoped capability Bearer token (`cap_v1.*`) |
| `HERMES_SWARM_HTTP_TOKEN` | Fallback Bearer token override when `HERMES_SWARM_CAP_TOKEN` is unset |
| `HERMES_SWARM_TOKEN_FILE` | Explicit path to a Bearer token file when token env vars are unset |

### Bridge Lifecycle Hooks
Registered unconditionally via `ctx.register_hook(...)` (remaining an `O(1)` no-op outside bound swarm sessions):
- `post_compaction`: Migrate active session bindings across compaction (`old_session_id -> session_id`) and arm a one-shot post-compaction swarm briefing.
- `pre_llm_call`: Block execution if a killed worker's binding was revoked; otherwise inject any post-compaction briefing and claim pending `/internal/deliveries/claim` mentions.
- `pre_verify`: Warn once per turn (`attempt == 0`) if unreleased `swarm_claim` locks remain held prior to finishing.

---

## Antigravity Sidecar (`packages/antigravity-plugin/sidecars/swarm_board/sidecar.json`)

| Env / Plugin Flag | Default | Purpose |
|---|---|---|
| `SWARM_OVERVIEW` | `${flag:enable-swarm-overview}` | Show Overview threads & workstream canvas |
| `SWARM_GRAPH_TAB` | `${flag:enable-swarm-graph-tab}` | Show `@mention` & team Hive Graph tab |
| `SWARM_RAW_TAB` | `${flag:enable-swarm-raw-tab}` | Show Raw JSON / `board_archive.jsonl` inspector tab |
| `HERMES_SWARM_SIDECAR_DIR` | plugin path | Override sidecar directory in tests/CI |
