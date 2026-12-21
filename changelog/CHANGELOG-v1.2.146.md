# v1.2.146 — `nova rc`: drive NovaCode from your phone

**Released 2026-12-21** · PyPI `novacode-cli==1.2.146` · tag `v1.2.146`

## Added

- **`nova rc`** (or `nova remote-control`) runs NovaCode for NovaConnect from a project folder. It prints a QR code, keeps running, and asks in the terminal (y/n) before a new phone can pair. Enter shows a fresh code; q quits. `--local` serves on this network instead of the relay, `--new-code` revokes old links.
- **New sessions from the phone.** With NovaConnect 1.11.0, the Code tab has a New session button. Pick a name and a folder, and choose the same folder or a separate Git worktree. Each session is its own worker process; up to 4 run at once, and the phone can end any of them except the main one.
- **Approve or deny from the notification.** A tool approval's notification now has Approve, Deny and Deny with comment buttons. The answer still goes over the paired, encrypted link.

## Safety

- Approvals stay on under `nova rc`: `/auto-approve` is refused while it runs.
- The phone can only open folders you already approved in NovaCode.
- A worktree a session made is trusted for that session and forgotten again when it is removed.

## Fixed

- Session tabs in a worktree no longer stop with "Workspace is not approved".
- A worktree whose only change is the `.serena/` folder a session wrote is removed instead of kept as "uncommitted changes".

## Install

```bash
uv tool upgrade novacode-cli
```
