# v1.2.113 — NovaConnect v2, a phone you can stop, and Code Mode calls that explain themselves

**Released 2026-12-01** · PyPI `novacode-cli==1.2.113` · tag `v1.2.113`

## NovaConnect

- **Start the phone from the /remote dialog.** A **Start Phone** button sits beside
  Telegram, Discord and Rootapp, with an optional relay address field. The pairing
  QR code and link appear in the dialog itself.
- **A Phone badge in the composer.** While NovaConnect runs, the composer shows
  `● Phone · N` (phones online through the relay) or `● Phone · Wi-Fi` in local
  mode. Click it to open /remote.
- **`/remote stop mobile` now stops the phone.** The phone bridge's id is
  `mobile:<port>`, so stopping it by name matched nothing: the command printed
  success and the phone kept chatting. `/remote stop` now takes a platform name
  (`mobile`, `telegram`, `discord`) or an exact id, says so when nothing matches,
  and a stopped bridge is no longer restarted by the watchdog.
- **A rich feed for the NovaConnect app v2.** Tool calls with their results,
  thinking, diffs, todos, subagents, team notes, images, questions and approvals
  reach the phone as typed items, one transcript per session, pushed as they
  change. The phone can send photos and voice notes, and list slash commands.
- **No more doubled replies on the phone.** The Working/Done status line is no
  longer sent as a message next to the answer.

## Code Mode

From a session where `eval` calls kept failing:

- **Caught errors carry their message.** `try { await tools.call(...) } catch (e)`
  saw only `HostError: Host function failed`. `e.name` and `e.message` are now
  the real error, and `e.kind` its category.
- **A shell command that exits non-zero returns its output.** `execute` in a
  script (both the native and the backend shell) no longer throws when, say,
  pytest fails or a folder is missing; the output ends with `Exit code: N`,
  which the call's outcome also records. Killed, timed-out and blocked
  commands still fail.
- **Files with a very long line.** `read_file` cannot page inside one line, but
  the error told the model to retry with a smaller `limit`, and it retried
  `limit=4, 3, 1…` until it gave up. It now names the line and its length and
  shows a command that reads a slice of it.
- **Saved long results can be read back.** A truncated result was saved as one
  long line that `read_file` refused even with `limit=1`. Text results are now
  saved with long lines split, and JSON results indented, so they page.
- **Better guesses for unknown tools.** `list_files` suggested `edit_file`; names
  common in other agents (`list_files`, `bash`, `cat`…) now point to Nova's tool.

## Verified

- New tests: the /remote dialog's phone start and QR code, the composer badge,
  `/remote stop mobile`, the phone feed, and one test per Code Mode failure
  pattern from the session trace.
- The remote, NovaConnect and Code Mode test files pass.
- Live, headless, with `commandcode:stealth/glyph-cluster:free` in Code Mode, on a
  project built to reproduce the session (a 63k-character README line, pytest
  `--cov` without pytest-cov, no `.github`):
  - Writing NOVA.md: 8 of 25 eval results failed before these fixes, and the
    model looped on the long line. After them, 0 of 10, done in 7 turns.
  - Adding a CLI option with tests: done in 14 turns, and the tests pass. The
    three failed results (a missing file, an edit string that did not match,
    the long line) each said what to do, and the model recovered.

Not verified: the dialog and badge on a real phone pairing.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
