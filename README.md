<div align="center">

# Antigravity ↔ Hermes Bridge (`hermes-swarm`)

**An Antigravity ↔ Hermes Interoperability Bridge for Heterogeneous & Local-Model Agent Teams**

[![CI](https://github.com/MAHDI-AQ/antigravity-hermes-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/MAHDI-AQ/antigravity-hermes-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Node.js 20+](https://img.shields.io/badge/Node.js-20%2B-339933.svg)](https://nodejs.org/)

*Pair Antigravity IDE workflows with local, open-weight, and custom-provider Hermes Agent workers — featuring scoped file locks, event-driven wakeups, billable token-economy telemetry, sticky high-volume board feeds, and live read-only worker conversation tabs.*

[Quick Start](#-quick-start) · [Install with an AI Agent](#-install-with-your-ai-agent) · [Architecture](docs/ARCHITECTURE.md) · [UI Guide](docs/UI_GUIDE.md) · [Configuration](docs/CONFIGURATION.md)

</div>

---

## Why Bridge Antigravity & Hermes?

Teams often want Antigravity IDE for architecture, code review, and interactive UX while running heavy coding, testing, or batch workloads across Hermes Agent with local weights, custom providers, or specialized profiles. **Antigravity ↔ Hermes Bridge** (`hermes-swarm`) links both ecosystems cleanly through one MCP + A2A control plane without modifying either core tool:

- **Peer-to-Peer Session-Bound Topology (`1 Conversation = 1 Swarm`):**
  - **Primary IDE Agent (`coordinator`):** Sets goals, initializes the conversation's isolated swarm, publishes `set_plan`, manages scope locks (`409` conflict guard), spawns IDE Specialists and Hermes Workers, verifies diffs, closes the swarm, and delivers final results in chat.
  - **Shared Peer-to-Peer Roster:** IDE Specialists (`invoke_subagent`, registered via `register_member`) and Hermes Workers (`swarm_worker`) share one SQLite-WAL Swarm Board, communicating directly via `@<peer>`, `@#channel`, `@all`, or `@coordinator`.
  - **Leaf Subagents:** Hermes workers can delegate bounded read/research tasks via Hermes `delegate_task`, tracked in live telemetry and History Tabs without waking peers directly.
- **Native-Feel Live Agent History Tabs:** Click any worker in the Swarm Board to open a closeable `[● <name> ×]` tab reading Hermes `state.db` (`?mode=ro`) live — complete with collapsible thinking/reasoning blocks, paired tool calls & results, Tier-3 subagent switchers, compaction dividers, and live pulsing tool indicators.
- **Full Billable Token Economy & Honest TPS/CTX:** Tracks per-step **Total Processed** (`input + cacheRead + cacheWrite + output`), **Pure Uncached Input**, **Cached Input**, **Cache Hit %**, **Turn-Delta TPS** (plus streaming `~t/s` fallback), and true model context windows (`config.yaml` + custom providers, preventing premature `256k` compactions on 1M-context models).
- **High-Volume Sticky Board UX (`400+` Messages):** Flex App-Shell keeps headers, billable telemetry strip, and filters permanently pinned at the top while rendering large feeds smoothly via windowing (`120` initial messages + `"Show older"`), `#seq` instant jump, `#jump-top`, and `board_archive.jsonl` pagination.
- **Reactive Deliveries & Compaction Resilience:** Loopback `/internal/deliveries/*` long-polling and `swarm_wait` deliver peer-to-peer `@mentions` without polling; Hermes `post_compaction` / `pre_llm_call` / `pre_verify` hooks and `bind_session`/`unbind_session` plugin RPCs preserve swarm identity, scope claims, and kill fences across long-context compactions.
- **Cross-Platform & Zombie-Safe Lifecycle:** Loopback-only (`127.0.0.1`) mandatory CSPRNG Bearer auth + per-worker scoped capability tokens (`cap_v1.*`), gateway `session.interrupt` + `unbind_session` + orphan process sweeping on `kill`, and HTTP `403` guards blocking killed workers from all `/internal/*` endpoints.

---

## Architecture

```mermaid
flowchart LR
    Primary["Primary IDE Agent (Coordinator)"] -->|invoke_subagent| Specialists["IDE Specialists (registered on board)"]
    Primary <-->|open_board / read-only sidecar| Sidecar["Antigravity Sidecar (main.mjs + ui/)"]
    Primary & Specialists -->|7 MCP Tools| MCP["packages/mcp-server (server.py + runtime.py + http_server.py)"]
    Sidecar <-->|Bearer HTTP / SSE 1:1 Proxy| MCP
    MCP -->|spawn / resume / interrupt / bind_session| Workers["Hermes Workers"]
    Workers -->|swarm_* tools & hooks| Bridge["packages/hermes-bridge (stdlib-only)"]
    Bridge <-->|Scoped cap_v1.* Loopback HTTP| MCP
    Workers -->|delegate_task| Sub["Leaf Subagents"]
    MCP -.->|"?mode=ro Live History"| StateDB[("Hermes state.db")]
```

---

## ⚡ Quick Start

### Prerequisites
- **Python `>= 3.10`** (`python3` / `python`)
- **Node.js `>= 20`** (for the Antigravity sidecar)
- **Antigravity IDE** and **Hermes Agent (`>= 0.21.4`)** installed locally

### Option A — One-Command Install (Recommended Full Stack)

**macOS / Linux:**
```bash
git clone https://github.com/MAHDI-AQ/antigravity-hermes-bridge.git
cd antigravity-hermes-bridge
./scripts/install.sh
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/MAHDI-AQ/antigravity-hermes-bridge.git
cd antigravity-hermes-bridge
.\scripts\install.ps1
```

Then **reload Antigravity** and (if Hermes Gateway is running) restart Hermes Gateway cleanly:
```bash
hermes gateway restart
```

> **Native Ecosystem CLIs:** You can also install the Antigravity bundle via `agy plugin install ./packages/antigravity-plugin` and the Hermes plugin via `hermes plugins install https://github.com/MAHDI-AQ/antigravity-hermes-bridge#packages/hermes-bridge --yes-deps --enable` (alongside `packages/mcp-server` in `mcp_config.json`). See [docs/INSTALL.md](docs/INSTALL.md) for custom paths and details.

---

### Option B — Install with Your AI Agent

Copy and paste this into **Antigravity** or **Hermes Agent**:

```text
Clone https://github.com/MAHDI-AQ/antigravity-hermes-bridge.git, read AGENTS.md and docs/AGENT_INSTALL.md,
run `python scripts/install.py --non-interactive --json`, confirm `python scripts/doctor.py --json`
returns `"ok": true`, and report any actions needed to reload Antigravity / Hermes Gateway.
```

---

## Documentation

- [Installation Guide](docs/INSTALL.md) — Windows, macOS, Linux, custom directories, upgrades, uninstall
- [AI Agent Installation Playbook](docs/AGENT_INSTALL.md) — Idempotent CLI flags & JSON contract for automated installs
- [Architecture Reference](docs/ARCHITECTURE.md) — Peer-to-peer topology, SQLite WAL board store, MCP tools, HTTP/SSE observer & delivery routes
- [Configuration Reference](docs/CONFIGURATION.md) — All environment variables, ports, timeouts, and context-window resolution
- [Observer UI Guide](docs/UI_GUIDE.md) — Overview, Sticky Feed, Members, Hive Graph, Telemetry Strip, and Live Agent History Tabs
- [Contributing](CONTRIBUTING.md) · [AGENTS.md](AGENTS.md) · [Security Policy](SECURITY.md)

## License

[MIT](LICENSE) © 2026 Hermes Swarm Contributors
