# v1.2.147 — the modes pill under `nova rc`

**Released 2026-12-21** · PyPI `novacode-cli==1.2.147` · tag `v1.2.147`

## Fixed

- **NovaConnect's modes pill now works under `nova rc`.** It was missing, because the modes came only from the terminal interface. Every `nova rc` session now offers the full set: its own Agent, Plan, Browser, Serena, Oracle, Prime and Passing, and the computer's Lite Mode, Lite strength, Code Mode and Freehand.
- The same rules apply as in the terminal: Freehand locks the modes it replaces, Agent, Plan, Browser and Serena wait for the turn to end, Serena checks it is set up first, and the phone still cannot turn on auto-approve.
- While a session is starting, the pill shows the computer's modes; the session's own appear once it is up.

## Install

```bash
uv tool upgrade novacode-cli
```
