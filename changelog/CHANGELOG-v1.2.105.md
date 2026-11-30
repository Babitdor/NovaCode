# v1.2.105 — Team mode: the team works in the chat

**Released 2026-11-30** · PyPI `novacode-cli==1.2.105` · tag `v1.2.105`

Team mode is Nova's signature feature: Nova, Serena, Nora and Ralph work on one
task together and come to you only for approvals and doubts. Until now most of
what the team did was invisible and could be cut off. This release puts the whole
team in the chat and makes the lead see the work through.

## The team works in the chat

- Nova's brief to each teammate shows as **Nova → Serena**.
- Each teammate's replies appear live under its own name and colour.
- Messages between agents show as **Serena → Nora**.
- One-line statuses say who is waiting, who needs an approval
  (**Serena · Needs your approval: edit_file**) and who stopped.
- The lead's own replies are labelled **Nova**; the composer toggle still says Team.
- Replies over 40 lines start folded; shorter ones read inline.

## Nova leads and keeps the floor

Nova's turn no longer ends while a teammate is working, so teammates are never
cancelled half-way. When she stops early she shows "Waiting for …", wakes on the
next message or report, and answers it. Reports reach her on their own. A teammate
that fails says so instead of vanishing. Only Nova starts teammates in Team mode.

## Talk to a teammate yourself

While the team works, type `@serena …`, `@nora …` or `@ralph …` to message that
teammate directly. It shows as **You → Serena** and outranks the brief. If that
teammate is not working, Nova gets the message.

## Robustness

- A teammate silent for 10 minutes (time waiting for your approval does not count)
  is no longer waited for; Nova finishes with what the team has and says what is missing.
- The team's chat is saved with the session and restored on resume, after the turn
  it belongs to.
- A sandboxed or restricted session, which cannot start teammates, says so.
- A reply that is only stray tool markup (for example `</parameter>`) is not shown.

## Fixed

Found by driving the real TUI through Team mode on a real model:

- **Teammates' words appeared inside Nova's messages**, along with internal JSON from
  their memory searches. A worker inherited the lead's LangChain run context, so its
  model output streamed into the lead's messages. This affected every `summon_agent`
  worker, not only Team mode. Workers are now their own run.
- **"Allow for this session" did not cover the team.** Session grants were keyed by
  each worker's thread, so every teammate asked again. Workers now share the owner's
  approval session; the same run dropped from 66 approval prompts to 33.
- **Code Mode hid `team_message`** from the direct tool list while the guidance said
  to call it directly. It is now a direct-only tool, like `summon_agent`.

## Verified

On the configured default model, in the real TUI (the entry point, picker and composer,
driven with keystrokes) with Code Mode on: a three-teammate bug fix in a scratch
project (diagnosis, a source-backed definition check, a minimal fix, a measured
baseline and a passing check), every agent messaging the others, a typed `@serena`
reaching Serena, and `--continue` restoring the team's chat.

## Limits

- In an untrusted folder you still approve each distinct action: session grants are
  specific to the action, for example to one file.
- A message reaches an agent at its next step, not mid-step.
- On resume, team rows appear after the turn they belonged to, not interleaved.
- Known failing tests unchanged by this release: `test_tui_custom_agent_stream_and_color`,
  two in `test_tui_no_blocking_io.py`, three in `test_code_mode_file_ops.py`, two in
  `test_workspace_approval.py`. `test_tui_transcript_cap` can fail under heavy load and
  passes on its own.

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

`tests/test_agent_profiles.py` (65 tests) covers the live team chat, the lead keeping
the floor in a real compiled agent graph, automatic report delivery, failures, `@`
mentions in the TUI, stalls and the approval exemption, approval attribution, resume,
the sandbox notice, the run-context isolation and the shared approval session.
