# NousResearch/hermes-agent Plugin Catalog PR Template

Copy and update the pinned `sha`, maintainer handle, and screenshots (once captured) when opening the PR adding `plugin-catalog/antigravity-hermes-bridge.yaml` to `NousResearch/hermes-agent`.

---

Adds **Antigravity <-> Hermes Bridge** (`antigravity-hermes-bridge`) to the Hermes Agent plugin catalog.

## What does this PR do?

Adds `plugin-catalog/antigravity-hermes-bridge.yaml`, pointing to [antigravity-hermes-bridge](https://github.com/MAHDI-AQ/antigravity-hermes-bridge) (`subdir: packages/hermes-bridge`) pinned at commit `<PINNED_40_CHAR_SHA>` (version `2.0.0`). I am the repository maintainer (Rule 5).

This is an **Antigravity <-> Hermes interoperability bridge** that lets teams pair Antigravity IDE sessions with Hermes Agent workers across local, open-weight, or custom-provider models cleanly through official public plugin surfaces:

- **Format:** Standalone Hermes plugin (`plugin.yaml`, `__init__.py`, `swarm_tools.py`, `README.md`, `after-install.md`), pure Python standard library (`zero` pip dependencies).
- **Declared Tools (`7`):** `swarm_post`, `swarm_read`, `swarm_claim`, `swarm_release`, `swarm_status`, `swarm_wait`, `swarm_channel`.
- **Lifecycle Hooks (`3`, `O(1)` dormant outside bound swarm sessions):** `post_compaction`, `pre_llm_call`, `pre_verify` (plus `antigravity-hermes-bridge.worker` system prompt section and `bind_session` / `unbind_session` plugin RPCs).
- **Companion Requirement:** Pairs with Antigravity IDE + `packages/antigravity-plugin` + `packages/mcp-server` from the same repository.

## Disclosure (Catalog Rules 3, 7, 9, 11, 12, 13 & 17)

- **Network:** Communicates strictly over loopback `http://` (`127.0.0.1`, `localhost`, or `::1`) with HTTP redirects disabled, proxy env bypassed, and zero secondary-token retries on `401`/`403`. Makes zero external network requests and zero off-machine telemetry.
- **Credentials:** Authenticates with a per-worker scoped capability Bearer token (`cap_v1.*`) bound via `plugin.antigravity-hermes-bridge.bind_session` RPC or explicit `HERMES_SWARM_*` env. Reads no `.env` files, Hermes `auth.json`, browser profiles, keychains, or external credential stores.
- **Local Footprint:** Persists only active session bindings inside Hermes's own quota-bounded `ctx.state` (`state.json`) with zero direct disk board fallback and zero lockfiles.
- **Execution & Safety:** Pure Python stdlib only; `zero` compiled binaries or `.pyc` files; `zero` private Hermes imports or runtime core overrides; `zero` self-updating code; `plugins.isolation: host` compatible.

## Verification

1. `python scripts/prepare_hermes_catalog.py --check-only` -> `ALL HERMES MARKETPLACE CHECKS PASSED` (parity + `validate_plugin_dir` under clean-env & `HERMES_SWARM_ID=probe` + `scan_plugin_payloads.py` + `validate_plugin_catalog.py`)
2. `python -m unittest discover -s packages/hermes-bridge/tests -p "test_*.py" -v` -> all PASS

## Checklist

- [x] Official public Hermes plugin surfaces only (`register_tool`, `register_system_prompt_section`, `register_hook`); zero core overrides
- [x] Exact 40-character immutable commit SHA pinned in `sha` and `docs_url`
- [x] Pure Python stdlib, zero binaries, zero self-updater, zero telemetry
- [x] Full Disclosure section included in both this PR and `packages/hermes-bridge/README.md`
- [x] Tested cleanly via `hermes plugins validate --install-deps`, `validate_plugin_catalog.py`, `scan_plugin_payloads.py`, and stdlib unit tests
