# v1.2.119 — Smoother frames on Windows under load

**Released 2026-12-03** · PyPI `novacode-cli==1.2.119` · tag `v1.2.119`

## Responsiveness

- **No more late frames while background work runs (Windows)** — every Textual timer sleeps in a thread from the event loop's shared pool for its whole interval. An idle Nova runs about 14 of them, so together with background work they filled the 16-thread pool and repaints waited in line while the UI sat idle. Nova now gives the loop a 64-thread pool. In `scripts/bench_ui_responsiveness.py`, frame p95 under load fell from 31 ms to 19.5 ms, with tool-output streaming going from 42 to 16.5 ms and the subagent panel from 60 to 16.5 ms.
- **Faster Background Tasks panel** — a refresh adds its rows in one call instead of one per row (7.9 ms to 3.4 ms with 56 tasks); the panel's frame p95 during a job storm went from 70 ms to 27 ms.

## Benchmark

- `scripts/bench_ui_responsiveness.py` now runs its tool-output and large-transcript loads; a misnamed function and a wrong keyword argument had left both phases measuring an idle app.

## Verified

- The TUI test files (`tests/test_tui_*.py`, one process per file) show no new failures against the previous release; `test_tui_onboard_progress.py` and `test_tui_oracle.py`, which crashed before, now pass.
- 40 keystrokes typed while tool output, jobs and subagents stream all reach the prompt, in order, with focus unchanged.

## Not verified

- The whole repository test suite was not run locally; CI runs it.
- macOS and Linux were not measured; there Textual timers do not use the thread pool, so little change is expected.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
