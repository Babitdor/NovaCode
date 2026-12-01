# v1.2.115 — Agent Mode character select

**Released 2026-12-01** · PyPI `novacode-cli==1.2.115` · tag `v1.2.115`

## Agent Mode becomes a character select

The composer's agent button now opens a neon **AGENT SELECT** screen instead of a list.

- **Six image cards** — Nova, Serena, Ralph / Nora, Bambi, and Team — each showing a portrait, name, role, and whether it is active.
- **Amber details panel** — a large portrait, what the agent does, and its line from the landing page. "Who is who" comes from the landing page; Team shows Nova large with the other four below.
- **Navigation** — arrow keys move across the grid, **Enter** chooses, **Esc** goes back. A click highlights a card; a second click chooses it.
- **Image-first cards** — stats removed so the portraits lead.
- **Full-resolution portraits where supported** — portraits render through `textual-image`, giving full resolution in terminals with Sixel or Kitty graphics (Windows Terminal supports Sixel). Other terminals fall back to colour blocks. The details panel hides below 120 columns.

## Verified

- `tests/test_agent_select.py` and `tests/test_agent_profiles.py`: 87 tests passing (reported by the release request; rerun recorded in the release commit notes).

## Not verified

- Full-resolution portrait rendering in a real Sixel/Kitty terminal; screenshots checked during development could only show the colour-block fallback.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
