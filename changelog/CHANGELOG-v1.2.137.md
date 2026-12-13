# v1.2.137 — Plan mode no longer saves files into a bot's Library

**Released 2026-12-13** · PyPI `novacode-cli==1.2.137` · tag `v1.2.137`

## Fixed

- **Plan mode blocks `computer_save_file`.** Plan mode is read-only, but the tool that copies a file out of a bot's computer into its Library folder on your PC was still callable while only planning. It is now refused like the other tools that write files or change things.

## Install

```bash
uv tool upgrade novacode-cli
```
