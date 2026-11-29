# v1.2.101 — Stray output no longer paints over the TUI

**Released 2026-11-29** · PyPI `novacode-cli==1.2.101` · tag `v1.2.101`

## Symptom: stale values that only cleared on a scroll

Textual repaints only the cells it knows are dirty. Output that reached the
terminal another way landed *underneath* the rendered frame, and those cells kept
the foreign text until something later repainted them — so numbers and fragments
of garbage sat on top of the UI and disappeared when the transcript was scrolled.

## What bypassed the renderer

Textual already redirects `sys.stdout`/`sys.stderr` for the duration of the run,
and drops what it captures when no widget asked for prints. Two channels did not
go through that redirect:

- the shared Rich `console` from `novacode_cli/config/config.py`: on Windows it is
  built around `sys.stdout.buffer` at import time, so it holds the real terminal
  handle no matter what `sys.stdout` points at later;
- any `logging.StreamHandler` installed before the app started, which kept the
  original stream object in the same way.

## The fix

`run_tui` now guards the app for as long as it owns the terminal
(`novacode_cli/tui/output_guard.py`). The guard points the console, the root
logging handlers bound to the old streams and the Python-level stdio objects at a
bounded in-memory sink — 200 lines or 16 K characters, whichever comes first —
and the captured tail is printed to stderr once the terminal is ours again, so a
diagnostic is never silently lost. Nested blocks share one redirect, the sink
survives being wrapped as `sys.stdout.buffer` (several paths do that on Windows),
and `console.capture()` keeps working, which the transcript's legacy renderers
depend on. Textual's driver writes to `sys.__stdout__`, which is left alone, so the
UI keeps painting normally.

## Cells that reported a width they did not paint

`MatrixRain._build_strips` assumed one buffer cell is one terminal cell. Matrix3
writes a two-cell Japanese glyph and an empty filler into its neighbour; when a
later frame overwrote only the filler, joining the pair with the next cell made a
`Strip` cover one more cell than it claimed, shifting every column after it by
one. Strips are now built without a declared length and cropped or padded to the
grid width, so the width a strip reports is the width it paints.

## Limit

The guard works at the Python level. Bytes written straight to fd 1/2 by native
code, or by a subprocess that inherited the console, still reach the terminal;
those are not interceptable here.

## Tests

`tests/test_tui_output_guard.py` covers a stray `print`, `console.print`, a
`logging` handler installed before the block, a nested block, the capture bounds,
the UTF-8 wrapper path, and `console.capture()` still working while the guard is
active — all against a recorded stream that must stay empty.
`tests/test_matrix_rain.py::test_a_wide_glyph_keeps_the_row_width_truthful` fails
with 37 cells in a 36-cell row before the renderer fix. The guard test is added to
the regression manifest so CI runs it.
