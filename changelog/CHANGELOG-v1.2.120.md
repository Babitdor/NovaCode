# v1.2.120 — Task logs follow the task and fold away

**Released 2026-12-03** · PyPI `novacode-cli==1.2.120` · tag `v1.2.120`

## Background tasks

- **Logs that follow the task** — Logs in the Background Tasks panel opens a card in the transcript instead of a one-time snapshot. While the task runs, new output appears in it (at most 5 times a second) and the runtime ticks; when the task ends, the header shows ✓, ✗ or ◼ with the exit code. Opening the logs of a task that had not printed anything yet no longer leaves "(no output yet)" behind for good.
- **Collapsible** — click the header, or press Enter on it, to fold the card to its header (▾/▸ shows the state).
- **A cleaner preview** — the header carries status, runtime, line count and the command; the output scrolls in a box up to 16 rows tall with the last 400 lines. Colour codes are stripped, and progress bars that redraw a line with carriage returns keep only what a terminal shows ("Downloading torch 100%"). Clicking the output copies all of it.
- Logs from a session's separate worker are a snapshot fetched once; a task from a session you are not viewing still adds a text summary to that session.

## Verified

- `tests/test_task_log_card.py`: 3 passed (carriage-return handling, live following, completion, folding, snapshot mode).
- Screenshots of running, finished and empty cards, expanded and folded.

## Not verified

- Following a real long-running task in a live terminal.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
