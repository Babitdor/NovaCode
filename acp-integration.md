# Integrating the Agent Client Protocol (ACP) into NovaCode

*Investigation · 2026-11-27*

## What ACP is

The Agent Client Protocol (created by Zed Industries, 2025) is an open
JSON-RPC standard that connects **code editors (Clients)** to **coding agents**
— "the LSP moment for the agentic age". Clients that already speak it include
Zed and JetBrains IDEs; GitKraken's Kepler uses it too. Claude Code and the
Codex CLI ship ACP agent adapters. There is an agent registry
(`agentclientprotocol.com/registry`) where agents advertise their command line.

Core mechanics:

- The **client boots the agent as a subprocess** and speaks JSON-RPC over
  stdio. One agent process serves many concurrent sessions.
- `initialize` → `session/new` (client passes the workspace + its MCP server
  configs) → `session/prompt` (user content blocks in) → streamed
  `session/update` notifications out → `session/prompt` resolves with a
  `StopReason` (`end_turn`, `cancelled`, …).
- Update variants cover everything Nova's TUI already renders:
  `agent_message_chunk`, `agent_thought_chunk`, `tool_call` / `tool_call_update`,
  `plan`, `available_commands_update` (slash commands), `session_mode_update`
  (plan/act style modes), `usage_update` (context + cost), subagent sessions,
  elicitation (structured user input), session compaction, session resume/list.
- Bidirectional requests let the **agent ask the client**:
  `session/request_permission` (HITL tool approval) and the client-side
  `fs/*` + terminal methods (the client provides the filesystem/terminal).
- MCP-first: the client forwards its MCP server configs; the agent connects
  directly — which is exactly how Nova Desktop already injects `.nova/mcp.json`.
- **Python SDK exists**: `pip install agent-client-protocol` (Pydantic models,
  async base classes, JSON-RPC plumbing, runnable agent examples).

## Why integrate

1. **Distribution without a client rewrite.** Zed/JetBrains users get Nova
   from the ACP registry as a first-class agent: `nova acp` on stdio.
2. **Zero new protocol work.** Nova's agent loop, tool surface, approvals,
   plan mode, subagents, compaction, and usage tracking already have
   one-to-one ACP counterparts.
3. **Two-way option.** ACP also has a client side: Nova could *drive* external
   ACP agents (Claude Code, Codex) as remote workers the same way it already
   drives local ones. Phase 2 material.

## Feasibility verdict: yes — and cheaper than any existing bridge

Nova's `headless/runner.py` (`run_headless`) already implements the whole ACP
agent lifecycle in miniature: build agent → run one prompt → stream events →
resolve with a stop reason → exit. Its `stream-json` `HeadlessOutput` emits
exactly the event family ACP wants (assistant chunks, tool calls, results,
usage). The ACP agent is a **protocol adapter over that seam**, not a new
harness. The existing `server/` + `transport.py` frame protocol stays as-is
(Nova Desktop's own wire format); ACP is additive.

## Mapping

| ACP concept | Nova surface |
|---|---|
| agent subprocess | `novacode acp` CLI entrypoint (new, thin) |
| `initialize` | advertise prompt + MCP capabilities; Nova version |
| `session/new` | `SessionManager` session for the workspace; load `.nova/mcp.json` merge (same path Nova Desktop uses) |
| `session/load` / list / delete | session tree replay from `history_tree.jsonl` |
| `session/prompt` | `run_headless`-style turn on the shared agent loop |
| `agent_message_chunk` / `agent_thought_chunk` | streamed model output / reasoning |
| `tool_call` / `tool_call_update` | tool-call events (name, args, status, content) |
| `session/request_permission` | Nova's approval policy / HITL broker — **never auto-approve**; deny maps to the existing deny path |
| `plan` | the agent plan already surfaced in the TUI |
| `available_commands_update` | Nova's command registry (slash commands) |
| `session_mode_update` | plan ↔ act mode |
| `usage_update` | token tracker (used/size/cost) |
| subagent sessions | Nova's subagent dispatch rows |
| compaction updates | context compaction events |
| `session/cancel` | existing turn cancellation → `cancelled` stop reason |

## Recommended design

- New package `novacode_cli/acp/` with an `Agent` subclass from the official
  Python SDK (`agent-client-protocol`), roughly:

  - `initialize` → capabilities.
  - `session/new(cwd, mcp_servers)` → boot the shared agent build path
    (`settings.get_workspace_root()` = the client's cwd; merge client MCP
    configs into the session's MCP discovery the same way Desktop does).
  - `session/prompt` → drive the agent loop; translate each streamed event
    into `session/update` notifications; tool calls gate on
    `session/request_permission` when Nova's policy says `ask`.
  - `session/cancel` → cancel the running turn task.
- Entry: `nova acp` in `main.py` (no TUI, stdin/stdout only). The ACP SDK owns
  framing, so the adapter is event translation only.
- Keep the headless runner untouched; share its helpers rather than forking.

## Phases

1. **MVP** — initialize / session-new / prompt / text chunks / tool-call
   updates / permission requests / cancel. Enough to be listed in the ACP
   registry and usable from Zed.
2. **Deep** — session resume/replay from the history tree, session modes
   (plan/act), slash commands, `usage_update`, subagent sessions, compaction,
   elicitation for Nova's structured prompts.
3. **Client side** — Nova drives external ACP agents as remote workers
   (Claude Code, Codex) with Nova's TUI as the host.

## Risks / decisions to make

- **v1 vs v2**: v1 is stable, v2 is in preview. Build on v1 (the SDK targets
  it) and track v2's prompt-lifecycle RFD.
- **stdio only** in v1 (HTTP/WebSocket transport is an open RFD) — fine for
  editors; Nova Desktop keeps its own transport.
- **Approvals are the security boundary**: the client approves; Nova's policy
  must never silently widen because "the client handles it". Deny stays deny.
- **Dependency**: `agent-client-protocol` adds the SDK; it is Pydantic-based,
  matching Nova's stack. Pin it like deepagents.

## Effort

MVP is small: the event translation over `run_headless`'s existing stream,
plus a `session/new` that wires workspace + MCP config. The deep phases are
incremental and independently shippable.
