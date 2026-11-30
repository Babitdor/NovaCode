# v1.2.109 — Team mode returns to one turn

**Released 2026-11-30** · PyPI `novacode-cli==1.2.109` · tag `v1.2.109`

This release reverts v1.2.108's background Team mode. Team mode works as it did
in v1.2.107: Nova leads the team inside one turn and waits until every
teammate has reported before she gives you the final report. Teammates still
work in parallel, and their replies still appear live in the chat.

## Why

Letting the team outlive the turn opened problems the one-turn design keeps closed:

- While teammates worked, you or Nova could edit the same files they were
  changing, with nothing coordinating the edits.
- Switching plan mode on did not stop teammates that were already running.
- Teammates' approval prompts could open while you were typing.
- Nova woke herself for each teammate update, adding model calls, and the
  wake-up prompt was saved in the history as if you had typed it.

## Kept

Everything from v1.2.107 and earlier stays, including `/init` writing Nova's
behavioral guidelines into every NOVA.md, Bambi, and the learning evaluation
gate.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
