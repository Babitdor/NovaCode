# v1.2.169 — Each session's own usage on the phone

**Released 2026-12-30** · PyPI `novacode-cli==1.2.169` · tag `v1.2.169`

The usage ring in NovaConnect now shows the context window of the session that is open on the phone.

## Fixed

- **Usage per session.** The phone's usage ring showed the context of whichever pane was in front on the computer, so every session showed the same number. NovaCode now answers for the session the phone names: each pane's own context, and a session in another `nova` window is asked through that window, as messages already are. Plan limits are the account's and stay the same in every session.

Needs NovaConnect 1.21.1, which also adds a refresh button to the Usage sheet.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,voice-gpu,computer]"
```
