# v1.2.168 — Smooth with a swarm running

**Released 2026-12-29** · PyPI `novacode-cli==1.2.168` · tag `v1.2.168`

The TUI stays responsive while many background tasks run. With 8 sessions, 20 subagents and 20 noisy shell jobs at once (`scripts/bench_background_flood.py swarm_flood`, three runs each on the same Windows machine):

| | v1.2.167 | v1.2.168 |
|---|---|---|
| Longest freeze | 503–564 ms | 122–131 ms |
| Slowest 1% of UI gaps | 268–287 ms | 40–46 ms |
| UI CPU time | 9.1–9.5 s | 1.7–2.0 s |

With little running in the background, speed is about the same as before.

## Added

- **A model-only pipe: `nova --mode pipe --no-tools`.** For an application that only needs your configured model and carries out any actions itself. No agent is built, so there are no tools, MCP servers, plugins or file access, and no workspace approval. A `prompt` frame can carry a `system` prompt and up to 5 `images`. Replies stream as `text_delta` and `reasoning_delta` frames, and the last six exchanges are kept as context, without their images. The `ready` frame says `"tools": false`. `--model provider:model` picks the model, and the other pipe flags do not apply. See `docs/headless.md`.

## Performance

- **Background events cost less.** Events from other sessions and subagents no longer search the whole screen for the widget they update, and output from background commands is written in batches.
- **Resuming and ending turns no longer freeze the screen in Code Mode.** Rebuilding and comparing the saved Code Mode memory now runs off the UI thread. In our test the longest freeze when loading a large session went from about 2.4 s to 20 ms. Loading it still takes as long as before; you can type in the meantime.
- **Panels that tick redraw only what changed**: the tasks panel, command center, context and remote screens.
- **Styles stay cached** when the TUI loads a new screen's CSS, so the largest restyle takes 3–17 ms instead of 200–340 ms.
- **Background work gives way to the UI on Windows.** Background shell jobs, child sessions, the agent server, managed processes and teammates run below normal priority. With every core busy, the slowest 1% of UI ticks went from 63–88 ms to 26–29 ms. Commands you wait for in the main session keep normal priority. Commands inside child sessions inherit the lower one, so they can be slow while other programs use every core.

## Fixed

- **Shift+Tab in a `!!` terminal returns to chat**, as its hint says. It changed the edit mode instead, which could turn on accept edits.
- **Interrupted tool calls stop.** After a cancelled turn, each unfinished call kept saying "Running", offered a Ctrl+B that did nothing, and redrew itself every second for the rest of the session. It now says "Interrupted" or "Moved to background".
- **A crash when trimming a background session's buffered events** is fixed.

## Known limits

- Adding a couple of hundred transcript rows at once can still freeze the screen for up to about 0.9 s.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,voice-gpu,computer]"
```
