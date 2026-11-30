# v1.2.108 — The team works in the background

**Released 2026-11-30** · PyPI `novacode-cli==1.2.108` · tag `v1.2.108`

Team mode no longer holds the chat while teammates work. Nova hands out the
work, says who does what and ends her turn: the composer is yours again, the
teammates work in parallel, and everything they say keeps arriving in the same
chat. When they have something for Nova, she wakes up on her own.

## How it works now

- **Nova hands out the work and lets go.** After briefing the teammates, Nova's
  turn ends. You can keep talking to her, ask something else, or watch.
- **The team keeps talking in the chat.** Teammates' replies, messages between
  agents and their approval prompts appear between turns exactly as they did
  inside one.
- **Nova wakes up on her own.** When a teammate messages her or finishes, Nova
  takes a turn by herself ("Reading the team's updates."), acts on it (answers,
  redirects, starts the next piece) and, once everyone has reported, verifies
  the result and gives you one final report. If you are talking to her at that
  moment, the update waits until her current turn ends, and reaches her inside
  it too.
- **`@serena …`, `@nora …`, `@ralph …`, `@bambi …`** reach a working teammate
  between turns as well as during one.
- **A teammate silent for 10 minutes** (approval waits excluded) is given up on,
  and Nova is told, so the team can finish.
- **Stopping.** `/clear`, resuming another conversation, or closing Nova stops
  working teammates and says who was stopped.
- If you switch the composer to another agent while the team works, the team
  carries on, and Nova still wakes as the team's lead to read its updates; your
  selected agent is restored afterwards.

Headless runs and the server keep the previous behaviour, where Nova waits in-turn for
every report, because a one-shot process cannot leave teammates behind.

## Under the hood

- The team now belongs to the session while teammates work, not to a single
  turn; a lead turn started meanwhile is the same team (teammates, mailbox and
  reports carry over).
- A turn's graph output now has its own queue, so the TUI can drain team events
  between turns without ever taking a turn's output.

## Verified

The real TUI on the configured default model, in Team mode on a scratch
project. Nova briefed Bambi (fix a `KeyError` caused by a UTF-8 byte-order
mark) and Nora (confirm `utf-8-sig` from the Python docs), and ended her turn
while both worked. A question to Nova meanwhile was answered. When Bambi reported,
Nova woke, verified the fix on the real files and noted that Nora was still
working. When Nora reported, Nova woke again and gave the final report. The team
then ended, and the bug was fixed.

## Limits

- In an untrusted folder you still approve each distinct action; that run asked
  48 times. "Allow for session" grants are specific to the action.
- A teammate may finish before another one messages it; the message then
  bounces, and the sender includes it in its report instead.
- The team lives in this Nova window: it does not survive closing Nova.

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

`tests/test_team_background.py` (9) runs the real agent loop through a full
background team: the lead's turn ends while a teammate works, a chat turn
meanwhile is the same team, the report wakes Nova, and the team then ends. Outside the
TUI the lead still waits in-turn. It also covers the private graph queue
against a concurrent drainer, stalled teammates, the TUI watcher and wake turn,
`@mentions` between turns, stopping on `/clear`, and Nova's instructions in
each mode.
