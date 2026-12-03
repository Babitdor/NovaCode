# v1.2.117 — The Team card shows the whole crew

**Released 2026-12-03** · PyPI `novacode-cli==1.2.117` · tag `v1.2.117`

## Agent select

- **Team portrait is a crew grid** — on the Agent Mode character-select screen, the Team card and the details panel now show Nova, Serena, Ralph, Nora and Bambi side by side in a grid instead of a single team image. Each portrait uses real pixels where the terminal supports graphics and colour half-blocks elsewhere.

## Verified

- `tests/test_agent_select.py`: 13 passed.

## Not verified

- Visual check in a live terminal; on small Team cards each crew portrait is only a few cells wide.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
