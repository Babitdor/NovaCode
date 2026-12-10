# v1.2.130 — Phone notifications through NovaConnect

**Released 2026-12-10** · PyPI `novacode-cli==1.2.130` · tag `v1.2.130`

## New

- **Notifications on your phone.** With NovaConnect 1.3.0 paired through the relay (`/remote start mobile`), the phone is told when a session needs you (an approval or a question) and when Nova finishes, even with the app closed. Tapping one opens that session. Only the event and the session's name are sent, through Expo's push service; messages and tool details stay on the encrypted link. The phone's push token is kept with its pairing, so revoking the phone ends its notifications.

## Install

```bash
uv tool install novacode-cli==1.2.130
# or upgrade an existing install
uv tool upgrade novacode-cli
```
