# v1.2.107 — `/init` writes Nova's behavioral guidelines into every NOVA.md

**Released 2026-11-30** · PyPI `novacode-cli==1.2.107` · tag `v1.2.107`

## Behavioral guidelines in every NOVA.md

`/init` now puts a fixed set of behavioral guidelines at the top of
`.nova/NOVA.md`, every time, above the project-specific guide it writes:

1. **Think Before Coding:** state assumptions, surface interpretations and
   tradeoffs, and ask when something is unclear.
2. **Simplicity First:** the minimum code that solves the problem, nothing
   speculative.
3. **Surgical Changes:** touch only what the request needs and clean up only
   your own mess.
4. **Goal-Driven Execution:** turn tasks into verifiable goals and loop until
   they are verified.

How it behaves:

- Nova adds the block itself after the exploration finishes, so the text is
  exact and never depends on the model copying it.
- Exactly one copy, always first. Running `/init` again refreshes the block in
  place; a copy the model pasted, or a hand-edited block, is replaced with the
  current text. The project guide's own `# NOVA.md` title is not repeated.
- If the exploration fails to write NOVA.md, the file is still created with the
  guidelines, and `/init` says that the project guide is missing.
- The write is atomic, so an interrupted `/init` cannot truncate NOVA.md.
- The exploration prompt tells the model that Nova maintains the block, so it
  writes only the project guide.

## Verified

`/init` in the real TUI, twice, on a scratch project with the configured default
model. The first run produced the guidelines, then the model's project guide,
with one block and one title. The second run re-read and updated the file and
left it byte-for-byte the same.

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

`tests/test_init_guidelines.py` (9) covers the exact text, placement above the
project guide with one title, idempotence, a re-run, a copied or hand-edited
block, the orchestrator when the model writes the file and when it writes
nothing, a failed write being reported, and the exploration prompt.
