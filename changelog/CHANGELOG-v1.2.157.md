# v1.2.157 — A smoother terminal UI under background work

**Released 2026-12-28** · PyPI `novacode-cli==1.2.157` · tag `v1.2.157`

The terminal UI stays responsive while Ctrl+B jobs run, in long tool-heavy sessions, and while you type `@` file completions.

## Changed

- **Ctrl+B agent cards update on a short timer.** A background agent card repaints up to four times a second instead of on every streamed event, and its reasoning reads as paragraphs instead of one word per line. In a 1,500-event test stream, CPU time fell from 11.4 s to 2.6 s.
- **Long tool-heavy sessions keep fewer live cards.** Once the transcript holds more than about 1,200 widgets, the oldest rows move to scrollback, as rows past the 200-row cap already did. The newest 40 rows always stay. A layout after 200 shell calls fell from about 620 ms to 145 ms.
- **`@` file completion scans the workspace once.** The listing is reused for 3 seconds and filtered as you type, instead of walking up to 4,000 files on every keystroke. A file created a moment ago can take up to 3 seconds to appear; `@dir/` completion still lists the folder live.

## Fixed

- Output logs re-wrapped every retained line whenever the scrollbar appeared or disappeared, twice per repaint. They now keep the wrapped rows for both widths and wrap only new lines: repainting a 2,000-line log after one new line fell from 61 ms to 8 ms.
- A noisy `!command` (foreground or Ctrl+B) no longer styles lines that are dropped in the same batch, and foreground output is written line by line rather than joined and split again.
- The home screen's network rates changed width on most samples and re-laid out the whole screen every 2 seconds.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,computer]"
```
