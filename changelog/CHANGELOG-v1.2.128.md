# v1.2.128 — An always-on gateway: your own assistant in Telegram, Discord, Slack and email

**Released 2026-12-10** · PyPI `novacode-cli==1.2.128` · tag `v1.2.128`

## New

- **`nova --gateway`.** Keeps the chat bridges, webhooks and cron jobs answering with no window open. It reuses the credentials saved by `/remote start`, sends every approval to the chat that asked, and refuses `--auto-approve`.
- **`nova gateway install | start | stop | status | logs | uninstall`.** Runs the gateway at login from the current folder: a hidden Scheduled Task on Windows, a systemd user unit on Linux, a LaunchAgent on macOS. Output goes to `~/.nova/gateway.log`. Only one gateway runs at a time; a second is refused, since two would compete for the same bots.
- **One conversation per chat.** Each chat, forum topic or thread, cron job and the webhooks get a conversation of their own, resumed after a restart. A message from another chat waits its turn instead of being steered into the running task.
- **Cron jobs answer where they should.** A job created from a chat answers in that chat (otherwise in every chat; `deliver` can also be `none` or one chat). A scheduled run with nothing to report answers `NO_REPLY` and sends nothing. The nightly memory upkeep no longer posts to chats.
- **DM pairing.** In the gateway, a stranger who messages the bot privately on Telegram, Discord or Slack gets an 8-character code (valid an hour, at most 3 waiting), and the owner chat is asked to approve it: `/pair approve CODE`, or `nova gateway pair approve CODE`. `nova gateway pair` lists and revokes.
- **Guests.** A paired person gets their own conversation with web search and chat only: a guest prompt with none of the owner's memory, project instructions or skills; no files, commands or `fetch_url`; nothing of theirs can be approved; nothing they say is learned into memory; `/stop` reaches only their own task.
- **Slack.** `/remote start slack --bot-token xoxb-… --app-token xapp-… --channel C… --user-id U…`. Socket Mode, so no public URL. Answers you in the channel and in DMs, in threads, with live edits. Slack keeps `/` for itself, so `!stop`, `!approve …`, `!pair …`.
- **Email.** `/remote start email --address … --password APP_PASSWORD --imap HOST --smtp HOST --user-id you@…`. Reads a dedicated mailbox every 30 seconds and replies in the thread. Only mail from your address that your provider verified (DMARC, or DKIM for your domain) is read; a forged `From:` is ignored. No pairing over email.

## Not yet verified

Slack, email and pairing are tested against local stand-ins for the services, not live workspaces or mailboxes. Discord pairing has no automated test.

## Install

```sh
uv tool install --upgrade novacode-cli
# with extras, e.g. voice notes:
uv tool install --upgrade "novacode-cli[voice]"
```
