# v1.2.148 — faster, steadier computer use

**Released 2026-12-22** · PyPI `novacode-cli==1.2.148` · tag `v1.2.148`

## Added

- **`open_url` action.** Opens a page in the guest's browser in one step. On NovaDesk bots' shared computer it starts Chromium maximized, past its first-run prompts, and waits for the page (the desktop's own web launcher pointed at a browser that is not installed).
- **`zoom` action.** Enlarges part of the latest screenshot, up to 4x, to read small text. It sends no input.
- **`type` with `submit=true`** presses Enter after the text.
- **Claude's native computer toolset.** Claude 5.x, Opus 4.8 and Haiku 4.5 on Anthropic's API now get Anthropic's own computer tools (screenshot, left_click, type, zoom, ...). Each call still runs as `computer_action`, so approvals, policy and plan mode work as before.

## Improved

- **Actions wait for the screen to settle** (at most 3 s) before returning a screenshot, so the model sees the loaded page instead of a half-drawn one.
- **Screenshots are JPEG**, smaller and quicker to take.
- **Long or non-ASCII text is pasted** on bot computers: 2,500 characters now take about 3.6 s instead of failing past about 3,000.
- **Bot screenshots mark the last pointer position** with a red ring and carry the active window's title.
- **Older screenshots leave the model's request** (the newest 3 to 5 stay; the saved conversation keeps all of them). Off for Claude, whose thinking checks earlier history.

## Install

```bash
uv tool upgrade novacode-cli
```
