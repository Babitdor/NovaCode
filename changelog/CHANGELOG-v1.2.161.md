# v1.2.161 — /clear from the phone clears the phone

**Released 2026-12-28** · PyPI `novacode-cli==1.2.161` · tag `v1.2.161`

Sending `/clear` from NovaConnect now clears the chat on the phone as well as on the computer.

## Fixed

- **`/clear` from NovaConnect.** The phone's chat used to keep every old message after `/clear`, because the computer only cleared its own copy. Now the phone starts over too, with NovaConnect 1.17.1 or later. A `/clear` sent while a turn is still running, or typed in the terminal, still leaves the phone's messages as they were.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,computer]"
```