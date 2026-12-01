# v1.2.110 — A smoother TUI while Nova works

**Released 2026-12-01** · PyPI `novacode-cli==1.2.110` · tag `v1.2.110`

This release is about how the TUI feels while an answer streams and background
work runs. Every change was driven by measurement. The sources were
`~/.nova/logs/freeze.log`, the stall watchdog's record of real freezes (388
freezes, 1,170 s frozen over three days on one machine), and two new benchmarks
that run a real LangGraph agent turn through the TUI.

## Answers stream live, and streaming is about 7x cheaper

- **Fixed: answers that start with a blank line did not stream at all.** Nova
  holds the first line of a reply back briefly in case it is an internal
  "Session intent" heading. A reply that opened with a blank line (models often
  send one) was held for its entire length, so nothing appeared until the
  answer was complete and then the whole answer appeared at once.
- **Fixed: streaming re-rendered up to 20 KB of Markdown on every repaint.**
  The live answer is now built from blocks. Each paragraph, list, table or code
  block is rendered once, the moment it is complete, and only the open block
  at the end repaints. When the stream matches the final answer, finishing the
  turn renders nothing again.
- **A long answer no longer freezes the screen when it finishes.** When it
  must be rendered in full, it is rendered in a worker thread first and the
  screen picks up the result.

Measured on a 5,000-token (44 KB) answer with 100 code blocks, streamed through
the real TUI (`scripts/bench_agent_turn.py`):

| | Live streaming before | Now |
|---|---|---|
| Turn duration | 51 s | 7 to 17 s |
| Freezes over 50 ms | 372 | 7 to 24 |
| Freezes over 100 ms | 30 | 1 to 6 |
| Longest freeze | 1.4 s | 0.15 to 0.4 s |
| UI time (profiled) | 147 s | 17 s |

## The animated avatar no longer freezes the UI

The inline (sixel) avatar was the largest single source of freezes in the field
(168 s over 68 freezes). textual-image recomposed its widget on every frame
change, discarding the encoded frames, so each frame was scaled, quantized and
sixel-encoded again on the UI thread. Frames now swap in place, encoded frames
are cached per size, encoding runs in a worker thread (the previous frame stays
up until the next is ready), and every frame is pre-encoded in the background.

## Other freezes removed

- **The first message of a session** no longer builds the memory store (SQLite
  and a numpy import, 2 s in the benchmark) on the UI thread.
- **Startup could hang forever** on Windows when stdout was redirected to
  `NUL`: Windows reports `NUL` as a terminal, and the avatar's graphics probe
  then waited on the UI thread for a reply that never came. Only real consoles
  are probed now.

## New benchmarks

- `scripts/bench_agent_turn.py`: a real agent turn (LangGraph, a fake model
  streaming Markdown, a tool with 1,500 lines of output) through the real TUI,
  alone and with background shell jobs and subagent activity. It reports event-loop lag (what
  every keypress and frame waits behind) and can record stall stacks
  (`NOVA_FREEZE_LOG`).
- `scripts/bench_stream_scaling.py`: how a streamed answer's cost grows with
  its length, with an optional profile.

## Limits

- Most freezes in the field happened while the machine was short of memory or
  busy (the UI thread used under 30% CPU during them). Nova cannot remove
  those, only stop adding work to them.
- Textual still re-lays-out the transcript when a block is added or the open
  block grows a line; that is now the largest remaining cost while streaming.
- The first message of a session still restyles the whole screen once, when
  the home view closes.
- The avatar fix was verified with unit tests and code review; the sixel avatar
  does not run in the headless benchmark.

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

`tests/test_tui_smoothness.py` (11) covers live streaming of replies that open
with a blank line, block boundaries around code fences, committed blocks never
re-rendering, finishing without a re-render, off-thread rendering hitting the
paint cache, the store being built once under concurrency, the verifier set-up
off the UI thread, the `NUL` terminal check, the avatar frame cache and in-place
frame swap, and a real agent turn streaming live into the TUI.
