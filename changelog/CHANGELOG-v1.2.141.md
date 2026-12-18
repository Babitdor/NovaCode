# v1.2.141 — Read-only agents are read-only, and refusals say what to do next

**Released 2026-12-18** · PyPI `novacode-cli==1.2.141` · tag `v1.2.141`

An audit of NovaCode's own agent harness found rules that lived only in prompts and now live in code. The most important one: five built-in agents described themselves as read-only but held every write tool, and the background ones are auto-approved, so nothing stopped them from editing files.

## Fixed

- **Read-only agents can no longer write.** `bug-investigation-agent`, `performance-audit-agent`, `plan-scout-agent`, `security-audit-agent` and `test-runner-agent` now have only `ls`, `read_file`, `glob` and `grep` plus their own helpers. In a live check, asked to "fix it", the security agent reported it had no write tool and changed nothing. The background agents' `task` tool is blocked for these roles too, because the helper agent it starts has every file tool and gave the write tools straight back. `bug-investigation-agent` inspects history through read-only git helpers (`get_changed_files`, `get_diff_for_file`, `get_recent_commits`, `get_commit_diff`, `search_references`).
- **A background agent you define with a `tools:` list that names file tools is now actually restricted.** Before, that list was honored for in-process agents but ignored for background ones. If you wrote such an agent and relied on it keeping write access, add `write_file`/`edit_file` to its `tools:`.
- **Refusals tell the model what to do next.** A task-board conflict names the task's status, owner and version and says to re-read it; an invalid status lists the valid ones; a worker refused a tool is told what it was granted and to report `BLOCKED`; a policy deny gives the rule; a role refused a file tool is told which ones it has; the worker limit says how to free a slot. An unanswered approval no longer comes back as a bare "No decision".
- **The verify-after-edit reminder is specific.** After a failed check it names the command and shows the last lines of its output; with no check it names the files you edited. It still fires once per turn.

## Changed

- **Fixed-set arguments are enums in the tool schema:** `spawn_agent` `mode`, `task_update` `status`, `daemon` `action` and `skill_manage` `action`. A value outside the set is rejected by the schema with the valid values listed, instead of reaching the tool. `agent_type` and `memory_type` stay free text on purpose.

## Known limits

- The main system prompt is unchanged. Two lines in it repeat what the done and verify gates now enforce; they stay until a benchmark run shows trimming them does not cost anything.
- Hooks are still observe-only: a hook cannot veto a tool call or stop a turn from finishing.
- Database drops and `git merge` by team workers are still left to prompts and approval prompts, not code.

## Install

```bash
uv tool upgrade novacode-cli
```
