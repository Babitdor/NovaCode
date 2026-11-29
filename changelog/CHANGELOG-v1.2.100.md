# v1.2.100 — File access outside approved paths always asks

**Released 2026-11-29** · PyPI `novacode-cli==1.2.100` · tag `v1.2.100`

## Change: no silent path access outside the approved set

Nova already asked before it started in an untrusted directory, and saved the
answer in `~/.nova/approved_paths.json`. Individual file-tool calls were not
checked against that trust: a `read_file` of any path ran silently, and a
`write_file` outside the workspace could be approved by `--auto-approve`,
`--allowed-tools`, the decision model, or a remembered "always allow" rule.

Every file tool now resolves its target and asks the owner when that target is
outside the approved set:

- **Reads**: `read_file`, `ls`, `glob`, `grep`, `read_memory`
- **Writes**: `write_file`, `edit_file`, `edit_file`-equivalent notebook edits,
  `write_memory`

Approved means the launch/project workspace, a directory saved in
`~/.nova/approved_paths.json`, a workspace an agent was explicitly built for
(Cowork grants, team workers, the background agent server), or Nova's own data
(`~/.nova`, the skills directories, the session scratchpad).

The check sits **after** hard policy denials but **before** every silent
resolution branch, so auto-approve, `--allowed-tools`, decision-model review and
session "always allow" rules cannot answer it. Directory trust is still granted
only by the workspace screen and `nova paths approve`; approving one outside
call does not widen the set.

In-workspace reads keep running without a prompt: read tools now carry a
`when` predicate that only pauses the graph when the target is untrusted. An
absolute `glob` pattern is checked too, not just its base directory.

## Fail closed where nobody can answer

Headless runs, subagents and Code Mode have no owner to prompt. An outside
access there is refused with a message telling the caller to return the action
to the parent, rather than executing it.

## Scope

Shell commands are not path-scanned. `shell`/`execute` remain governed by the
existing command policy, so a path-named command such as `cat /etc/passwd` is
judged as a command, not as file access. `image_gen` and `file_outline` already
confine their targets to the workspace in their own code.

## Tests

`tests/test_outside_path_approval.py` covers auto-approve, `--allowed-tools` and
session-allow bypass attempts; inside-workspace silence; saved trust, Nova data,
skills, scratchpad and registered workspaces; hard denials; the `glob` pattern
case; and a real LangGraph + `HumanInTheLoopMiddleware` run proving in-workspace
reads execute while outside reads interrupt. The file is added to the regression
manifest so CI runs it.
