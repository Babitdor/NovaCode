# v1.2.153 — A smoother TUI, and read images on the phone

**Released 2026-12-26** · PyPI `novacode-cli==1.2.153` · tag `v1.2.153`

## New

- **Images the agent reads show on the phone.** When a turn runs in the TUI and the agent reads an image, NovaConnect now shows it in the chat (and Telegram and the other chat bridges get the photo), as turns started from a chat app already did.

## Faster

- **Background work no longer weighs on the UI.** Updates from background threads are lighter (UI time for 20k updates: 1281 → 594 ms), a chatty task log sends one update per repaint instead of one per chunk, and the subagent panel resolves each row's model off the UI thread (first row: 131 → 12 ms of UI freeze).
- **Fewer freezes.** Reading the config no longer touches the OS keychain (37.8 → 0.65 ms; it ran on every model and tool call), heavy modules are imported in a thread at startup, and the end-of-turn context breakdown and autosave walk the history off the UI loop (worst freeze on a long chat: 624 → 173 ms).
- **Lower idle CPU.** Hidden download progress bars no longer keep repaint timers running, and the home system panel no longer re-lays out on every sample (idle: 6.6% → 2.2% of a core).
- **Quicker startup and typing.** Screen restyles at startup are batched (1097 → 685 ms of styling), the proactive agent is loaded only when it is set up, and a hidden Oracle panel is no longer repainted on every keystroke.

## Fixed

- **The teammates panel no longer raises an error every two seconds** once `/teammates` is opened, on usage reports with newer fields.

## Install

```bash
uv tool upgrade novacode-cli
```
