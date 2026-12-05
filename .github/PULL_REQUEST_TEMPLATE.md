## Summary
<!-- Describe what this PR changes and why. -->

## Component Scope
- [ ] `packages/mcp-server`
- [ ] `packages/antigravity-plugin`
- [ ] `packages/hermes-bridge`
- [ ] `scripts/` or `docs/`

## Verification Checklist
- [ ] `python scripts/check_privacy.py` exits `0`
- [ ] `python scripts/prepare_hermes_catalog.py --check-only --allow-missing-hermes` exits `0`
- [ ] `packages/hermes-bridge` tests pass (`test_manifest_and_stdlib_only` green)
- [ ] `packages/mcp-server` unit tests (`python -m unittest discover -s packages/mcp-server/tests -p "test_*.py" -v`) pass
- [ ] `node --test --test-timeout=30000 packages/mcp-server/tests/test_sidecar.mjs` passes
- [ ] `node --test --test-timeout=60000 packages/mcp-server/tests/test_observer_ui.mjs` passes
- [ ] Docs (`README.md`, `AGENTS.md`, `docs/`) updated if behavior or flags changed
