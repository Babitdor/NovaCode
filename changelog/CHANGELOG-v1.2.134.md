# v1.2.134 — One computer for every bot

**Released 2026-12-13** · PyPI `novacode-cli==1.2.134` · tag `v1.2.134`

## Added

- **NovaDesk bots share one Linux computer.** A computer per bot idled at about 1 GB of RAM each. A host that sets `NOVA_COMPUTER_SHARED` (NovaDesk does) now seats its bots in a single guest: each bot gets its own Linux user, private home folder and 1280x800 desktop, and its screenshots, clicks and keys go to that desktop only. A bot's desktop adds roughly 150 MB instead of a whole machine. The first bot to need a computer creates the guest, the others attach to it, and deleting a bot removes its seat; the last one out deletes the guest. A bot that already owns a computer of its own keeps it.
- The isolation is separate users and displays inside one guest, not separate kernels. Bots can see each other's process list but not each other's files.

## Fixed

- **A first computer start no longer hangs after an interrupted image download.** Cua cannot resume a half-downloaded Linux image and waited on the leftover files forever. A download that has not been touched for five minutes is now cleared before the next start, so it begins again instead of stalling.

## Install

```bash
uv tool upgrade novacode-cli
```
