# v1.2.144 — MCP tools always ask first, and found tools stay found

**Released 2026-12-20** · PyPI `novacode-cli==1.2.144` · tag `v1.2.144`

## Security

- **A tool from an MCP server that connects after the session starts now asks for approval.** Approvals were set up per tool when the session was built, so on the first run after adding a server its tools could run without a prompt. They now go through the same approval prompt, policy and auto mode as every other tool. For these tools you can approve or reject, but not edit the arguments.

## Changed

- **Tools the agent found stay usable after compaction.** The summary lists up to 20 of them with their arguments, so the agent does not have to search again. This covers `/compact` and automatic compaction.
- **With Code Mode off, the tool list no longer changes when a tool is found.** Found tools run through one fixed `call_tool`, which keeps the provider's prompt cache valid. Approvals, Plan Mode, history and the interface still show the real tool.
- **Search finds tools of servers that connected late**, and lists a tool's full schema when the one-line form leaves something out (Code Mode off).

Code Mode, on by default, keeps its own fixed tool list and does not use `call_tool`.

## Install

```bash
uv tool upgrade novacode-cli
```
