# v1.2.122 — Freehand mode, Google Decisions, clearer decision reviews

**Released 2026-12-08** · PyPI `novacode-cli==1.2.122` · tag `v1.2.122`

v1.2.121 was tagged but never published: CI caught a test that still expected Oracle right after Code Mode. This release is the same code with that test updated.

## Freehand (composer toggle, off by default)

Freehand follows *Freehand: let the model run the harness* (arXiv:2612.02442). The model gets a short prompt that describes its runtime and prescribes nothing, one `bash(command, timeout_s?)` tool, and its own context as a file.

- **One tool, model-chosen timeouts.** `timeout_s` defaults to 120 s and goes up to 24 hours. A long build or test run is one call instead of a background job and polling. Approvals, sandboxing and workspace policy apply exactly as they do for `bash`.
- **Context the model manages.** Before every model call the conversation is written to `transcript.json` in the system temp folder (`nova-freehand/<thread>/`). If the model edits it, the edited version is what it sees next. An edit that isn't a valid conversation (bad JSON, a system message, an orphaned tool call or result) is rejected, the previous context is kept, and the model is told why.
- **A meter instead of rules.** Each command's output ends with one line: turn, context size, tokens in, cached and out, cost, and elapsed time.
- **Nova steps aside.** Threshold compaction, skill suggestions, the done/verify gates and the other runtime reminders are off while Freehand runs.
- **Last-resort guard.** If the model lets its context reach 95% of the window, Nova cuts the oldest turns down to about half. The task message and tool call/result pairs are kept, the removed turns are saved to `trimmed-<time>.json` next to the transcript, and the model is told where.
- **Exclusive.** While Freehand is on, the other composer modes are greyed out, `/plan`, `/prime`, `/oracle-mode`, `/passing` and `/lite-mode` are refused with a notice, and shift+tab skips plan mode. Plan mode that was already active still takes precedence.

## Decision models

- **Google Decisions API.** `/model` → Decision and `/router` offer "Google · Decisions API (gemini-decision-1)". It drives tool-result pruning, auto-approve review and model routing. Nova speaks Google's format (questions keyed by name, `noul` yes/no questions, `criteria` maps) and sends your Google key (`GOOGLE_API_KEY`, or `GEMINI_API_KEY`) to Google only, in `x-goog-api-key`.
- **Approvals say why.** A review now reads "decision model chose reject (0.98 confidence)" or "decision model unsure (approve at 0.83, needs 0.90)". When an unsure review falls back to you, the approval prompt shows the reason. In headless runs and subagents, where no one can answer, the rejection gives the same reason instead of "requires an interactive session or explicit `--auto-approve`".
- **The router shows the model when it picks it.** The info bar now updates as soon as a turn is routed, not after the turn ends. When the router falls back to the default route, a notification says why (for example, low confidence).
- **Per-model pruning threshold.** Jev on Command Code (`typesafe/jev`) defaults to a keep threshold of 0.25 instead of 0.5. In a live mid-task test, 0.5 would have cleared the source file and failing test still being worked on (scored 0.29–0.37); everything else scored 0.12–0.20. A threshold you set yourself still wins.

## Evaluation (small, one model)

Two rounds of four tasks on a free model (`stealth/tinsel-alpha:free`), Freehand against the normal harness:

| | Normal | Freehand |
| --- | --- | --- |
| Runs passed | 6 / 8 | 8 / 8 |
| Input tokens | 1.16M | 0.24M |
| Total time | 645 s | 550 s |
| Peak context | ~19–21k | 4–9k |

## Verified

- `tests/test_freehand.py`: 10 passed (transcript edits adopted and rejected, default and explicit timeouts, the trim guard, nudges withheld, gates standing aside, the toggle at three widths including the refused `/plan` and shift+tab).
- The shell, compaction, mode-toggle, Code Mode and skill suites.
- Decision suites: approval, router, OpenAI/Google Decisions, settings and pruning flag (149 tests across the changed suites).
- Live against Command Code Jev: approvals sensible on 9 actions, router correct on 4 of 4, pruning scores as described above.
- Full suite: the first 17% matches v1.2.120 exactly (the same pre-existing failures). A later run was stopped at 42% by low memory before failures were listed.

## Not verified

- A live run long enough for the model to edit `transcript.json` or to hit the trim guard.
- Frontier models, and enough rounds for statistical significance.
- Remote sandboxes: the transcript is a local file.
- On Windows, Freehand needs Git Bash.
- A Google Decisions call with a real key (the endpoint exists and refuses a keyless request).
- The remaining 58% of the full test suite.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
