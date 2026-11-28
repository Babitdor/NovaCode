# v1.2.96 — agentmemory integration

**Released 2026-11-28** · PyPI `novacode-cli==1.2.96` · tag `v1.2.96`

## New: the agentmemory MCP preset

[agentmemory](https://github.com/rohitg00/agentmemory) is a persistent-memory
server shared across coding agents — session capture, BM25/vector/graph recall,
lessons and a live viewer. Nova now ships it as a first-class `/mcp` preset.

- **One-command install.** `/mcp` → `agentmemory` wires the published
  `@agentmemory/mcp` stdio shim (`npx -y @agentmemory/mcp`).
- **Optional remote wiring.** `AGENTMEMORY_URL` / `AGENTMEMORY_SECRET` are
  forwarded when set in the environment, so the same preset points at a
  self-hosted or LAN server.
- **Verified end to end:** 48 tools listed (`memory_recall`, `memory_save`,
  `memory_smart_search`, lessons, graph, consolidation) with a live server, and
  a memory saved through Nova's MCP path.
- **Shared skills already load.** Nova reads `~/.agents/skills`, where the
  `skills` CLI installs agentmemory's reference skills — so the agent knows when
  to reach for memory as soon as the server is attached.

The shim exposes the full toolset while a local agentmemory server is reachable
(`npx -y @agentmemory/agentmemory@latest`, viewer on port 3113) and falls back
to 7 tools otherwise. Nova does not manage that daemon's lifecycle.

### Fix: unset shell pass-through variables were forwarded literally

Nova's MCP adapter preserves an undefined `${VAR}` reference *as-is* rather than
blanking it. A pass-through variable now expands only when it is actually set,
so an unset `AGENTMEMORY_URL` no longer reaches the shim as the string
`"${AGENTMEMORY_URL}"` (which would have overridden its localhost default).
Every preset benefits.

## Tests

- New `tests/test_agentmemory_preset.py`: the preset builds a stdio shim config,
  omits unset shell variables, forwards set ones, and every preset in the
  catalog still builds a valid config.
- `tests/test_project_rooms.py`'s routing test waited a fixed 0.3 s before
  asserting on the room worker's latest dispatch; it now converges on the
  actual condition, removing a CI-only race.
