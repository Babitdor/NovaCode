# v1.2.129 — NovaDesk bots start their own computer

**Released 2026-12-10** · PyPI `novacode-cli==1.2.129` · tag `v1.2.129`

## New

- **`computer_start` for NovaDesk bots.** A bot (a Nova process started with `NOVA_COMPUTER_ID`) can start or resume its own retained Linux computer instead of asking its owner to. The tool waits up to a minute; a first start, which downloads the Linux image, keeps running past that, and the bot checks `computer_status` until it is ready. It needs no approval and is always visible beside `computer_status`. Ordinary sessions do not get it: starting their computer stays the user's `/computer start`.

## Install

```bash
uv tool install novacode-cli==1.2.129
# or upgrade an existing install
uv tool upgrade novacode-cli
```
