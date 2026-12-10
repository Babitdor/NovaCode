# v1.2.131 — A prompt from your phone is sent once

**Released 2026-12-10** · PyPI `novacode-cli==1.2.131` · tag `v1.2.131`

## Fixed

- **A phone prompt is sent once.** NovaConnect 1.3.1 gives each message an id, and a repeat of one already taken (a phone that timed out and tried again) is dropped instead of starting a second turn. A send that failed can still be retried.
- **No notification when you stop a turn yourself**, and a turn that fails now says "Nova failed" instead of "Nova finished".

## Install

```bash
uv tool upgrade novacode-cli
```
