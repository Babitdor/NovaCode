# v1.2.135 — Bulk session delete, Freehand closer to upstream

**Released 2026-12-13** · PyPI `novacode-cli==1.2.135` · tag `v1.2.135`

## Added

- **Delete several saved sessions at once.** In `/sessions`, press Space to tick sessions, or **Select all**, then **Delete** removes every ticked one after a single confirmation. With nothing ticked, Delete still removes the highlighted session. If some cannot be deleted, a notice says how many.

## Fixed

- **Freehand restores a context edit the API refuses.** When the model edits `transcript.json` and the provider rejects the request as invalid (HTTP 400 or 422), Freehand puts the earlier context back, tells the model why, retries the call and rewrites the file. Before, every later turn failed on the same bad edit.
- **Freehand summarizes what it cuts at the edge of the window.** The last-resort trim at 95% of the window used to drop the oldest messages and leave only a pointer to a file. It now replaces them with a model-written summary (a mechanical record of the commands run if the summary fails), and still saves the full messages to the file.
- **The Freehand meter matches upstream.** Context is the size of what was last sent (it no longer adds the output tokens), it shows the model's window (`context 12,345 / 200,000 tokens`) when known, and an unknown cost is left out instead of showing `$n/a`.

## Verified

- New tests: bulk delete through the real confirm dialog, the restore after a rejected edit, summary and fallback at the window's edge, and the meter line. Freehand tests: 15 passed. `/sessions` tests passed.

## Not verified

- The restore and the summary against a live provider; both are tested with stand-in models.
- Freehand's `max_turns` and `max_cost_usd` limits and its middle-truncated tool output are not implemented.

## Install

```sh
uv tool upgrade novacode-cli
# or, with optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
