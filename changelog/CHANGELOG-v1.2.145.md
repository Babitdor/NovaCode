# v1.2.145 — switch NovaCode's modes from your phone

**Released 2026-12-20** · PyPI `novacode-cli==1.2.145` · tag `v1.2.145`

## Added

- **NovaConnect can show and switch the modes of a session.** With NovaConnect 1.10.0, the Modes pill beside the message box lists Agent, Plan, Browser, Serena, Oracle, Prime and Passing for the main session, and Lite Mode, its strength, Code Mode and Freehand for the whole computer. A change runs the same handler as the terminal's own button, so the two stay in step.
- A mode that cannot be changed right now says why: Freehand replaces it, or Nova is in the middle of a turn.

Extra session tabs list only the computer-wide modes. Auto-approve cannot be changed from the phone.

## Install

```bash
uv tool upgrade novacode-cli
```
