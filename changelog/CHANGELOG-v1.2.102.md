# v1.2.102 — A smoother Textual UI, live Markdown, full-screen image preview

**Released 2026-11-30** · PyPI `novacode-cli==1.2.102` · tag `v1.2.102`

Driven by `~/.nova/logs/freeze.log`: about 670 s of recorded UI-loop freezes,
grouped by cause. The first four items are the measured causes.

## Streaming no longer re-lays-out the screen on every flush

`ChatMessage._paint_body` decided whether to re-lay-out from the text's total
width, which grows on every token, so every 100 ms flush rearranged the whole
transcript (about 400 of the 670 frozen seconds). It now compares Textual's
measured wrapped height and re-lays-out only when the body gains a row. This also
makes the old 20 k-character "saturated" special case unnecessary.

## The sixel avatar stops re-encoding on every frame flip

The avatar flips between two frames per state at 2–4 fps and cached only the
latest, so each flip re-scaled, quantized and sixel-encoded eight bands on the UI
thread (about 150 frozen seconds). Frames are now cached (bounded to 8).

## The console is not polled 20 times a second

`restore_input_mode` called `GetConsoleMode`, a synchronous call into the console
host, from every status tick. A busy host froze the UI for up to 17 s. Polling is
limited to once a second; focus return and computer-use cleanup still check
immediately (`force=True`).

## One-off blocking calls moved off the loop

- the first file read loaded the Windows registry through `mimetypes.init()` (5 s):
  it is warmed in a background thread at startup;
- deleting a session removed its Docker container with a blocking daemon call (8 s);
- the verifier's first `create_model()` imported the provider SDK on the loop (7 s).

## Streamed answers render as Markdown while they stream

Streamed prose was plain text and turned into Markdown only when the answer
finished, so headings, lists and code visibly popped into place. The most recent
4,000 characters are now rendered as Markdown on each flush, cut at a paragraph
break, with an open code fence re-opened in the window. Parsing the whole preview
costs about 100 ms at 20 k characters, so older text stays plain until the commit.

## Image preview is full screen and does not flicker

`ImagePreviewScreen` was a modal over the live session, so every background repaint
re-sent the whole sixel image. It is now an opaque full-screen `Screen`: the image
fills everything above a one-line hint, is scaled once to its exact display size in
a worker thread, and has a known container height on first layout (it previously
rendered and encoded a wrongly sized image first). Esc or `q` closes it. The
half-block fallback also fits the screen.

## Limits

- Layout cost still grows with the number of live transcript widgets; Textual
  always walks the full tree. `_MAX_TRANSCRIPT_WIDGETS` (200) is unchanged.
- About 80 % of the logged freeze time happened while Nova used under 30 % of a
  core, with low free system memory. That part is the machine, not Nova.
- Not run in a live terminal: the sixel preview and avatar were verified through
  headless tests only.
- Three tests fail on the untouched code too:
  `test_tui_custom_agent_stream_and_color` and two in `test_tui_no_blocking_io.py`.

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

`tests/test_tui_no_layout_storm.py` mounts a real `ChatMessage` and asserts layout
only when the wrapped height changes; `tests/test_tui_long_run.py` covers the
Markdown window split and that streamed prose is Markdown before the commit;
`tests/test_tui_windows_input.py` pins the console-poll throttle. The layout,
long-run and image-preview test files are added to the regression manifest.
