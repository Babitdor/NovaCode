# v1.2.140 — Swarm workers work when you are the one approving

**Released 2026-12-18** · PyPI `novacode-cli==1.2.140` · tag `v1.2.140`

Agent teams and swarm are still experimental and off by default. Until now a swarm only worked with auto-approve on. Without it, every file edit and command a worker tried failed with "No decision", even if you approved the prompt, and reads each asked as well. In a live check with a real worker and model, one worker now finishes two tasks while you answer only the prompts that matter.

## Fixed

- **Workers no longer fail with "No decision".** A worker has nobody to ask, so it now leaves tool approval to the lead, which asks you. Before, a lead without auto-approve made the worker refuse its own edits and commands before the lead was ever asked.
- **Reads inside a worker's worktree never prompt.** `ls`, `read_file`, `glob`, `grep` and similar no longer ask, as in an ordinary session. A path that leaves the worktree, a `..` in a pattern, or a route that points elsewhere (`/memories/`, `/skills/`, `/project-memory/`) still goes to your policy, and an explicit `read_file: ask` in your policy still wins.
- **Edits inside a worker's own worktree never prompt** (`worktree` and `remote` workers). Deleting a file, writing outside the worktree and running shell commands still ask, and your deny rules still win over everything. Workers that share your real workspace (`default`, `fork`) still ask for every edit.
- **A refused or expired approval can no longer pass as success.** Each refusal is recorded against the worker's task, including a call the worker had to refuse because no human could be reached. The task is marked `blocked` with the reason and `permission_denials`, even if the worker reports it is done, and the lead's inbox notice names the action.
- **A worker that reports `BLOCKED` leaves its task blocked.**
- **Approval prompts say what is being asked.** `Teammate general-purpose requests execute: python -m pytest tests/test_x.py -q`, with up to 240 characters of a command, instead of a bare tool name and a JSON blob.
- **The free-memory check is gentler.** A worker is now refused below 600 MB free instead of 1,200 MB (`NOVA_TEAM_MIN_FREE_MB` still overrides it). The 1,200 MB in v1.2.139 was stricter than a three-worker run needed.

## Known limits

- **A shell command you approve can write anywhere you can.** The worktree boundary applies to the file tools, not to shell. In the live check a worker copied a file outside its worktree with a shell command; refusing that prompt stopped it. Read the whole command before approving.
- Workers still inherit your environment, including API keys, and run as you with no OS sandbox.
- Answering prompts is still `/notifications approve <id>`; an unanswered prompt expires after 5 minutes.
- The live check used one worker, two tasks and a script answering the prompts. It has not been run with a person answering in the TUI, or with several workers at once without auto-approve.

## Install

```bash
uv tool upgrade novacode-cli
```
