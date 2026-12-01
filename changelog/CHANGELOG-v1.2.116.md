# v1.2.116 — Agent select follows the active theme

**Released 2026-12-01** · PyPI `novacode-cli==1.2.116` · tag `v1.2.116`

## Agent select theme support

The Agent Mode character-select screen now follows the active Nova/Textual theme.

- **Theme-driven chrome** — frame, borders, surfaces, title, footer, and details panel colors use Textual theme variables so `/theme` changes are reflected.
- **Theme-driven Rich text** — card labels, status chips, details text, and legend resolve colors from the active theme palette, with the original neon palette as fallback.
- **Agent identity preserved** — per-agent identity colors remain for agent names; screen accents follow the theme.

## Verified

- `tests/test_agent_select.py`: 12 passed.

## Not verified

- Visual sweep across every built-in/custom theme in a live terminal.
- Live Rich-text rebinding if the theme changes while the modal is already open; reopening the selector picks up the current theme.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
