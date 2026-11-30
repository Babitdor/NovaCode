# v1.2.104 — Team mode, checked against a real model

**Released 2026-11-30** · PyPI `novacode-cli==1.2.104` · tag `v1.2.104`

v1.2.103 added Team mode. This release comes from running it on a real model
(three headless runs on the configured default) and fixing what those runs showed.

## Teammates are started as the real agents

In the first run the lead started two anonymous `task` subagents inside `eval`,
with the agent's name in the brief. They had none of the agent's personality,
none of the one-worker-per-agent rule and no team messaging. The guidance also
told agents to start teammates with `tools.call('summon_agent', ...)`, which Code
Mode cannot do: `summon_agent` is a direct-only tool.

The lead's, the teammates' and the handoff guidance now say that `summon_agent`
and `team_message` are direct tools, never called inside `eval`, and that `task`
is not for teammates. The lead is also told not to restrict a teammate to a tool
list, to name the exchanges it expects ("when you have the call paths, send them
to Nora"), and that `wait_for_task` does not apply to teammates. After the change
the lead staffed Serena and Nora directly, they worked in parallel, and a mid-task
`nora → nova` message and both reports appeared as transcript rows.

## Teammate messages never ask for approval

`team_message` fell to the default approval tier, so every message between
teammates would have asked you to approve it. It only writes a note to the
current turn's in-memory mailbox, so its default tier is now allow.

## Workers inherit the headless allowlist

`--allowed-tools` was stored on the owner's session only, and delegated workers
start with a fresh one, so a worker's tool calls needed approvals nobody could
give in a headless run. Workers now inherit the grant. Policy denials still take
precedence.

## Smaller

- Two import-order issues in `core/profile_workers.py` and `tests/test_agent_profiles.py`,
  introduced in v1.2.103 and not covered by CI's lint list, are fixed.
- `docs/caveman-mode.md` records a paired real-model comparison of Nova's caveman
  wording against the official `JuliusBrussee/caveman` skills (revision `41d4d9af`).
  Nova's wording gave the shortest answers and the only net token saving on that
  model (full: answers 46% shorter, total tokens 6% lower; official core: answers
  32% shorter, total tokens 9% higher), so the prompts are unchanged. This is one
  model, three synthetic cases and two repeats each.

## Limits

- Serena and Nora were not seen exchanging messages with each other: in the run
  that exercised messaging, Serena was blocked by the approval issue fixed above.
  Only a teammate-to-lead message was observed.
- The lead's own reads inside `eval` were rejected in the test harness
  (`--deny-tools` rejects every approval); this is how the harness was run, not a
  change in Nova's behaviour.
- Eight tests fail identically on code from before these releases and are not
  addressed here: `test_tui_custom_agent_stream_and_color`, two in
  `test_tui_no_blocking_io.py`, three in `test_code_mode_file_ops.py`, and two in
  `test_workspace_approval.py` (a Windows tmp-path `KeyError`).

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

`tests/test_agent_profiles.py` adds checks that the guidance teaches `summon_agent`
and `team_message` as direct calls and never as a Code Mode call, that
`team_message` needs no approval, and that workers inherit the headless allowlist.
