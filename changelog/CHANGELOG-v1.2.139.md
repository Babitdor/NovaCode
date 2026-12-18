# v1.2.139 — Agent-team workers start, and swarm runs finish

**Released 2026-12-18** · PyPI `novacode-cli==1.2.139` · tag `v1.2.139`

Agent teams and swarm are still experimental and off by default. Before this release a swarm could not run: every worker process died at startup. A live test with three worktree workers and seven tasks (six independent modules and a dependent CLI) now finishes on the first attempt, and its merged branch passes all 36 tests. That was one run on a small repository with one model.

## Fixed

- **Workers no longer crash at startup.** Two built-in tools (`list_trash`, `restore_file`) are plain functions with no tool name. The worker's tool filter failed on them, and the lead then listed an empty tool name as required, which no worker could provide. Both sides now read names the same way.
- **A worker given its next task straight after the last one no longer fails.** The host cleared the worker's turn state after announcing it was idle, which wiped the state of the task it had just been handed. Every result frame of that task was then rejected as invalid.
- **Workers are no longer read-only when Code Mode is on.** Code Mode routes actions through `eval`, which the team broker refuses for workers, so a worker could only read files. Workers now run with Code Mode off. Your own sessions and settings are unchanged.
- **Workers can find the team board.** The grant did not include `search_tools`, the tool that finds the task and message tools, so the broker refused it.
- **A worker that says it is blocked no longer completes its task.** Dispatched tasks tell the worker to start its report with `BLOCKED` when it cannot do the task, and the host leaves that task blocked. This relies on the worker following the instruction.
- **A mistyped agent type names the valid ones.** `Unknown configured agent type: worker. Available: code-explorer, general-purpose, …` instead of the bare error.

## Added

- **A worker is not started when the machine is short of memory.** One worker takes about 310 MB, and the tests and tools it runs add more. Below 1,200 MB free the spawn fails with a message saying so. Set `NOVA_TEAM_MIN_FREE_MB` to change the limit.

## Known limits

- A three-worker swarm used about 3.8 GB across its processes in testing, and free memory fell to about 350 MB on a Windows machine with other apps open. The new check only stops further workers; it does not shrink a run. Prefer two or three workers.
- The `BLOCKED` handling and the agent-type message are covered by tests but have not been seen in a live run.
- Docker (`remote`) workers remain unverified.

## Install

```bash
uv tool upgrade novacode-cli
```
