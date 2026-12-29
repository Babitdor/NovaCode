# v1.2.166 — Dreams you can watch

**Released 2026-12-29** · PyPI `novacode-cli==1.2.166` · tag `v1.2.166`

`/dream` now shows its progress while it runs, and the automatic dream uses the same model as the session.

## Fixed

- **The automatic dream uses your model.** The dream that runs in the background at session start built the default model from the saved config, so after `/model` it dreamed on a different model from the one you were using. It now uses the session's model and falls back to the saved one only when the session has none. A manual `/dream` already did this.

## Changed

- **Progress while dreaming.** A manual `/dream` and the automatic dream both show one live line in the transcript, such as `Dreaming… 14s · 3 steps · read_file(INDEX.md)`: the time so far, the steps taken and the current one. A dream has no known length, so there is no percentage. When a manual dream ends the line goes and the report takes its place; the automatic one ends with its `Dreamed: …` summary.
- **The dream report is Markdown.** Headings, lists, bold text and code in the `/dream` report are rendered instead of shown as raw symbols.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,voice-gpu,computer]"
```
