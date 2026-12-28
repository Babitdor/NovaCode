# v1.2.159 — Remove the unused skill evolution engine

**Released 2026-12-28** · PyPI `novacode-cli==1.2.159` · tag `v1.2.159`

A cleanup release: the old skill evolution engine is gone. Nothing you use changes.

## Removed

- **The old skill evolution engine.** It created and levelled up skills after complex tasks, but stopped running when skills became proposals in the learning ledger. The end-of-task review now proposes skills, and `/learning review` and evaluation decide which are applied. The engine's skill debate step and both of their prompts are removed too, along with the `NOVA_SKILL_DEBATE` setting, which no longer did anything.

`/evolution` still reports the learning ledger and shows any older evolution history. Prompt evolution (`/prompt`) is a separate feature and is unchanged.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,computer]"
```
