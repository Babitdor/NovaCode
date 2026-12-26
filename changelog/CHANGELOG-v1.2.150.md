# v1.2.150 — pick how Nova asks, from your phone

**Released 2026-12-26** · PyPI `novacode-cli==1.2.150` · tag `v1.2.150`

## Changed

- **Permissions from NovaConnect.** The phone's new hand button switches a session between Manual, Accept edits and Plan, the composer's Shift+Tab choices, in the terminal and under `nova rc`. Plan is now one of these choices rather than its own switch in the Modes list. Accept edits changes at once, even mid-turn; Plan still waits for the turn to end and stays off while Freehand is on.
- A paired phone can now turn on Accept edits (auto-approve). Before, it could only tighten approvals.

## Install

```bash
uv tool upgrade novacode-cli
```
