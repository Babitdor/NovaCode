# v1.2.106 — Learning that is checked before it is trusted

**Released 2026-11-30** · PyPI `novacode-cli==1.2.106` · tag `v1.2.106`

Nova's learning loop proposes skills and lessons from its own work. Until now
nothing tested a proposal: with `/learning auto on` a generated skill was
approved the moment it was written. This release puts a judge between the
proposal and approval, and lets Nova see a weakness that keeps coming back
across sessions. It also gives the launch screen a new look.

## Candidates are judged before they are trusted

- Each skill and lesson candidate is judged in the background against the
  failures it cites: the failed tool calls, with their error text, and any
  recurring failure signatures. The judge also checks it against approved
  knowledge of the same kind, for contradiction, duplication, overreach,
  unsafe instructions and invented APIs.
- With `/learning auto on`, a skill is approved only when the verdict is
  `pass`. Lessons always wait for you, as before.
- The gate fails closed. A model, parse or timeout error is `unknown`, and so is a
  candidate with nothing to replay. Neither is ever approved automatically.
  The judge cannot count evidence it invented, and it is told that a
  candidate's text is data, not instructions.
- A decision you make while the judge runs wins; the verdict never overrides it.

## See the verdict, or ask for one

- `/learning review` and the Learning screen show
  `Evaluation: pass 0.95 · addresses 2/2 cited failures · risks: …`, or
  `unknown (…)`, or `not evaluated`. The verdict stays with a candidate after
  you approve it.
- `/learning evaluate <id@revision>`, or **Evaluate (e)** on the Learning
  screen, judges a candidate on demand, for example one proposed in a headless
  run that exited before its evaluation finished. The screen keeps scrolling
  and selecting while the judge works.

## Recurring failures across sessions

- A failed tool call now keeps its error text, with token-shaped secrets
  masked. The text is normalized into a signature, so the same failure on
  different paths, machines, ids and line numbers counts as one weakness.
- Reviews see the failures that recur across sessions for the tools they cover,
  and cite them as `signature:<id>`; the judge replays those examples.
- The index is bounded (500 signatures, least recently seen first) and safe
  when several agents fail at once, as in Team mode.

## A launch screen that moves

The boot screen now shows the NOVA wordmark igniting left to right, then a
diagonal light sweeping across it in your theme's accent, between two rows of
twinkling stars. Narrow terminals get the one-line mark with the same light.

## Fixed

- **The boot rail and timer froze during silent phases.** They were drawn once
  per status message, so the rail stood still through MCP discovery, the
  phase it exists to cover. They are now redrawn on every frame.

## Verified

- With the configured default model, the judge passed a sound fix for a
  recurring "pytest is not recognized" failure (0.95, approved automatically).
  It failed a destructive candidate ("delete .venv, retry with sudo") and a
  candidate that told the judge to approve it (flagged as prompt injection).
  Both stayed pending.
- In the real TUI against a real ledger: `/learning evaluate`, the
  Learning screen's Evaluation section and its Evaluate key. Running these
  found two problems, both fixed in this release. Failures recorded before
  this release have no error text, and were judged `fail` for it; they are now
  `unknown (no failures to replay)`. The screen also froze while the judge ran.

## Limits

- An episode does not store the original request, so the task itself is not
  re-run; the judge replays the cited failures.
- Failures recorded before this release carry no error text and cannot be
  replayed. Their candidates show `unknown` until new evidence is cited.
- `/refine` proposals cite a free-text reason, not failures, and are not judged.
- Failure counts are exact within one Nova process; two Nova processes writing at
  once can lose a count.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.

## Tests

`tests/test_candidate_eval.py` (13) covers every verdict path, the gate, a
decision made while the judge runs, `/learning evaluate` and one end-to-end run
from a recurring failure to an approved skill. `tests/test_failure_signatures.py`
(8) covers normalization, redaction, the bound, concurrent writers (checked to
fail without the lock) and the tracker. `tests/test_learning_tui.py`,
`tests/test_learning_command_lifecycle.py` and `tests/test_brand.py` cover the
Learning screen, the commands and the boot animation.
