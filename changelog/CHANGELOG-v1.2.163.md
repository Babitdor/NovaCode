# v1.2.163 — Faster voice notes from the phone

**Released 2026-12-28** · PyPI `novacode-cli==1.2.163` · tag `v1.2.163`

A voice note sent from NovaConnect is now transcribed without reloading the speech model each time.

## Fixed

- **The speech model stays loaded.** Each voice note from the phone used to build a new speech-to-text backend, so local Whisper loaded its model again (several seconds on a CPU) for every message. The backend for your `/voice` settings is now kept and reused until those settings change.

## Added

- **Warm-up when the phone starts recording.** NovaConnect 1.19.0 tells NovaCode when the microphone opens, and NovaCode loads the model while you talk. A follower session's model is warmed in that session's own process.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,computer]"
```
