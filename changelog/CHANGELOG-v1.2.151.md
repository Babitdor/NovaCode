# v1.2.151 — compaction no longer gives up on a full context

**Released 2026-12-26** · PyPI `novacode-cli==1.2.151` · tag `v1.2.151`

## Fixed

- **"Context summary failed; continuing with the full history" on long sessions.** A summary of a nearly full window had a flat minute to read ~180k tokens and write the summary, so on slower providers it timed out on every try and the context never compacted. A summary call now gets more time the more it has to read, and when the summary through the full request fails, Nova summarizes just the messages being replaced instead of giving up.
- `nova.log` now names a failed summary's error (a timeout used to log an empty message).

## Install

```bash
uv tool upgrade novacode-cli
```
