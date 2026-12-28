# v1.2.162 — Plans you can read on the phone

**Released 2026-12-28** · PyPI `novacode-cli==1.2.162` · tag `v1.2.162`

A plan waiting for approval now reaches NovaConnect as the plan itself, formatted, on one approval card.

## Fixed

- **Plan approvals on the phone.** NovaConnect used to receive a plan as escaped JSON, split into numbered pages that each showed up in the chat. It now gets the plan's Markdown on a single card titled "Plan ready for review", and NovaConnect 1.18.1 can open it full screen to read before you approve. Tool approvals carry a title naming what they would do. Telegram and Discord are unchanged.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,computer]"
```