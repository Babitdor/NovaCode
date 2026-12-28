# v1.2.160 — Nova learns lessons by itself

**Released 2026-12-28** · PyPI `novacode-cli==1.2.160` · tag `v1.2.160`

With `/learning auto on`, lessons that pass evaluation are now approved automatically, like skills. The evaluator uses your session's model, and `/learning evaluate all` works through the pending backlog. NovaConnect also gains plan usage on the phone and planners in session tabs.

## New

- **`/learning evaluate all`.** Judges every pending skill and lesson in the current project once, four at a time, and reports one summary: how many passed, how many were approved, how many failed, and how many could not be judged and why. Proposals from other projects wait until you open a session there.
- **NovaConnect usage on the phone.** The phone can read plan limits and the main session's context window.
- **Planners in tabs and `nova rc`.** `/claude-plan`, `/codex-plan` and `/codex-review` run in session tabs and under `nova rc`.

## Changed

- **Passing lessons are approved automatically.** With `/learning auto on`, a lesson is approved as soon as it passes evaluation, and written to memory at the next turn. A pass still needs at least one addressed failure, no high-severity risk and a score of at least 0.6. Habits, notes about you and prompt changes still wait for `/learning review`.
- **The evaluator uses your session's model.** It used to build its own model from the saved default, and silently switched to another provider when that one was unusable; it also ignored `/model`. The end-of-task review now passes the model it ran on, and `/learning evaluate` and the Learning screen use the session's model.

## Fixed

- **NovaConnect on the phone.** A tab's questions now reach the phone, and `/stop` from the phone stops that tab's turn. The command list reaches a phone without Telegram connected. An approval is no longer repeated as a command panel.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,computer]"
```
