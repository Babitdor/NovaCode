# v1.2.152 — Freehand summaries get time to finish

**Released 2026-12-26** · PyPI `novacode-cli==1.2.152` · tag `v1.2.152`

## Fixed

- **Freehand's summary of trimmed context no longer times out after a minute.** When Freehand trims the oldest messages at the window's edge, the model's summary of them had a flat 60 seconds, so a large trim fell back to the mechanical record. It now gets time in proportion to what was trimmed, as compaction does since 1.2.151.

## Install

```bash
uv tool upgrade novacode-cli
```
