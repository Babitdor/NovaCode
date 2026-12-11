# v1.2.133 — The paired phone gets your approvals

**Released 2026-12-11** · PyPI `novacode-cli==1.2.133` · tag `v1.2.133`

## Fixed

- **Tool and plan approvals now appear in the NovaConnect app.** Running NovaCode in the terminal, an approval used to show only in the terminal window, so the phone showed the session but never the request. Now the paired phone gets the approval too, for a turn you start from the phone and for a turn you type in the terminal while the phone follows the session. The terminal and the phone share one decision: whichever answers first wins, and the other prompt is withdrawn. Other chat bridges (Telegram, Discord) are unchanged: they still answer only for turns that started in their own chat.

## Install

```bash
uv tool upgrade novacode-cli
```
