# antigravity-hermes-bridge installed

`antigravity-hermes-bridge` connects Hermes Agent worker sessions to a companion **Antigravity IDE** swarm coordinator over strict loopback HTTP.

## Next steps

1. **Enable the plugin** (standalone plugins are opt-in):
   ```bash
   hermes plugins enable antigravity-hermes-bridge
   ```
2. **Pair with the companion IDE & local MCP bridge:**
   Install the Antigravity plugin and local MCP server from [antigravity-hermes-bridge](https://github.com/MAHDI-AQ/antigravity-hermes-bridge).
3. **Normal non-swarm usage:**
   Outside an active Antigravity swarm session, all hooks and the system prompt section stay dormant (`O(1)` idle cost, zero network calls) and `swarm_*` tools return `swarm_not_bound`.
