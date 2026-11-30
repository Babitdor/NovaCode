# v1.2.103 — Agents with personalities, Team mode, and Code Mode and preview fixes

**Released 2026-11-30** · PyPI `novacode-cli==1.2.103` · tag `v1.2.103`

## Four agents, one toolset, four ways of working

Nova, Serena, Nora and Ralph were gated by the MCP tools they could reach: Serena
saw only Serena's tools, Nora only research tools, Ralph could not delegate, and
Serena and Nora showed as "locked" until their MCP server connected. That gating
is gone. Every agent has the same tools, and each agent's system prompt now gives
it a personality and the approach that follows from it:

- **Nova, the integrator**: steady, warm, decisive. Maps the whole system, makes the
  smallest coherent change, builds outward-in, verifies the integrated result.
- **Serena, the surgeon**: precise, composed, economical. Locates symbols before
  reading, lists every reference before changing, edits at symbol level, runs the
  narrowest check. Her Serena MCP tools stay bound directly when connected.
- **Nora, the researcher**: curious, sceptical, patient. Frames the question, goes to
  primary sources, triangulates, tests claims, reports confidence and conflicts.
- **Ralph, the experimenter**: relentless, upbeat, scrappy. Defines done as a
  measurement, baselines first, one change per iteration, keeps or reverts.

The prompts are `novacode_cli/prompts/agent_profile_<name>.jinja`. They are
release-controlled, so prompt-evolution experiments cannot rewrite an identity.
Plain Nova (no selection) now has Nova's personality; planners and custom agents
get none. `summon_agent` guidance now says to choose by approach, not capability,
and Ralph can delegate. The pickers show a one-line approach per agent instead of
"Serena MCP only" or "locked".

Each agent runs **one worker at a time**: a second `summon_agent` for an agent that
is still running is refused (without spending the delegation budget), also across
nested workers. A finished worker frees the slot.

## Team mode

A fifth entry in the composer's agent toggle. Nova leads Serena, Nora and Ralph,
who coordinate and talk to each other, and come to you only for approvals and doubts:

- the lead splits the work, starts teammates with `summon_agent` and settles
  disagreements inside the team;
- teammates message each other and the lead with the new `team_message` tool;
  messages are injected into the recipient's conversation before its next step;
- teammates send doubts to Nova, who batches them into one question; tool approvals
  reach you through the normal flow;
- each message and each teammate's final report shows in the transcript as a
  labelled row (for example *Serena → Nora*), folded when long; headless output
  carries them as `team_note` events.

It is in-process and per turn, needs no setting, and is separate from the
experimental teams. Limits: while the lead waits for one teammate's result it reads
its messages only at its next step, and the rows are not restored on resume.

## Code Mode

- A failed shell or MCP command whose message happened to contain words such as
  "appears" was reported as "no state changed, retry", inviting a replay of a command
  that may have run. The classifier now applies only to `edit_file` and `write_file`,
  with their exact refusal messages.
- The wrapped retry after a parse error re-ran the whole snippet, and a runtime
  `SyntaxError` from `new Function`/`eval` could match it after tool calls had gone
  out, replaying them. A snippet that already made a host call is no longer retried.

## Image preview no longer flickers

The preview was repainted about 30 times a second by the chat screen underneath
(Textual forwards a background screen's dirty regions to the top screen), and each
repaint re-sent the whole sixel image. The preview now ignores those forwarded
repaints: 119 re-emits in 4 seconds became 0 in a headless sixel reproduction.

## Limits

- Nothing here was run in a live terminal or against a real model; the prompts,
  Team mode and the preview are covered by headless and fake-model tests.
- Six tests fail identically on the untouched code and are not addressed here:
  `test_tui_custom_agent_stream_and_color`, two in `test_tui_no_blocking_io.py`, and
  three in `test_code_mode_file_ops.py`.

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

`tests/test_agent_profiles.py` covers the personalities, identical tools for every
agent, the default-Nova rule, one worker per agent, Team prompts, messaging, inbox
delivery into a real compiled agent graph, and the transcript rows.
`tests/test_dispatch_failure_hints.py` and `tests/test_image_preview.py` carry the
Code Mode and sixel regressions. The profile and dispatch-hint test files are added
to the regression manifest.
