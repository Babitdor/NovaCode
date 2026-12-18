# v1.2.142 — The subagent preview looks like the main page

**Released 2026-12-18** · PyPI `novacode-cli==1.2.142` · tag `v1.2.142`

Opening a subagent from the panel used to show a plain block of text: each tool call was one line, its result a short summary, and the arguments and output were gone. It now draws the agent's work with the same rows and messages as the main transcript.

## Changed

- **Tool calls are the main page's own tool rows.** Each call shows the `•` status marker, a short `└` preview of its output, and the same "Full output" disclosure holding the exact arguments and complete output. A call still waiting for its result reads as running, and a failed one is marked failed.
- **Messages are real messages.** The agent's prose appears under its name with Markdown rendered the way the main page renders it, and the task it was given appears as a "Task" message at the top.
- **It updates in place.** Streaming text and finished calls change the widgets already on screen instead of rebuilding the page.
- **`ctrl+o` expands or folds the preview's own rows**, as it does on the main page. On this screen it used to act on the transcript underneath.
- **It works for background (async) agents too**, from their thread's messages.

## Under the hood

- A subagent's preview events now carry the tool's name, its arguments, and its output, which is cut at 6,000 characters per call so a long run stays small. This stays on your machine: the headless, pipe and phone feeds still send only the fields they always did.

## Known limits

- A file edit's row shows its arguments and output but not a colored diff. The diff comes from a file record that a subagent's preview is not sent.
- The preview shows no per-call duration, because when each call ran is not recorded for it.
- Checked with scripted events and the real event functions in the test suite, not yet with a live model driving a subagent in the TUI.

## Install

```bash
uv tool upgrade novacode-cli
```
