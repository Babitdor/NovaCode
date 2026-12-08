# v1.2.124 — Freehand fixes from real sessions

**Released 2026-12-08** · PyPI `novacode-cli==1.2.124` · tag `v1.2.124`

These fixes come from reading the transcripts of real Freehand sessions.

## Fixes

- **Ordinary commands are no longer mistaken for dev servers.** Nova matched server names such as `vite` anywhere in a command, so a heredoc writing a page that said "invites" was moved to the background as a dev server. The model was told to check the result with `get_task_logs`, a tool Freehand does not have, and its edits silently never ran. Server and interactive-command detection now match whole words only and ignore heredoc bodies: `npx vite` and `npm run dev` still match; "invites", `vite.config.ts` and file contents do not.
- **A command with its own wait stays in the foreground.** When the model sets `timeout_s` (Freehand always does), a command that looks like a server is no longer moved to the background behind its back. It runs until it exits or the wait runs out, unless it asks for `background=True`.
- **Long bash commands on Windows are no longer cut off.** Git Bash truncates a command passed on its command line at about 8,200 characters and still exits 0, so a long heredoc wrote a file with its end missing. Commands over 4,000 characters now run from a temporary script file, which is removed afterwards. This applies to the `bash` tool in every mode.
- **Freehand no longer sees Nova's skills listing.** Freehand ran outside the skills middleware, so the skills list was added after its prompt, and the model tried to read `/project-skills-1/...` paths that exist only inside Nova. Freehand now sits inside every middleware that adds prompt text or tools. Argument repair and strict schemas still apply to its `bash` tool.
- **Freehand says when bash is Git Bash on Windows.** Models assumed Linux: they used `python3`, and expected Windows programs to see Git Bash's `/tmp`. On Windows the prompt now reads `Tool: bash (Git Bash on Windows)`.

## Verified

- New tests cover whole-word and heredoc-aware detection, a chosen wait that stays in the foreground, script files for long commands, a real 600-line heredoc written whole, and Freehand's place in the middleware stack.
- Replaying the session that showed these problems: none of its 27 commands is backgrounded, and its 8,730-character heredoc now writes the file byte for byte.
- Focused suites pass: 604 passed, 1 skipped, plus the 11 Freehand tests.

## Not verified

- A new live Freehand session with these fixes.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
