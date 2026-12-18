# v1.2.143 — Several NovaCode sessions show up together in the NovaConnect app

**Released 2026-12-18** · PyPI `novacode-cli==1.2.143` · tag `v1.2.143`

With phone remote on in two or more NovaCodes on one computer, the NovaConnect app used to see only one of them: they share one phone connection, and each new one pushed the previous one off the relay. They now share it.

## Changed

- **The first NovaCode holds the phone connection and lists every session.** A later NovaCode never touches the relay. It answers the first one over a loopback-only port with its own random token, and its sessions appear in the app's sessions drawer under the folder it runs in. Two in the same folder read `app` and `app (2)`.
- **Messages, approvals, images, photos and voice notes reach the right NovaCode.** The app addresses a later NovaCode's session as `<pid>:<id>`; the first one forwards the call and passes uploaded attachments on.
- **Notifications name the folder** when several NovaCodes are open ("Task finished · my-app"), and tapping one opens that session.
- **`/remote start mobile` in a later NovaCode says so** instead of showing a QR code: phones are paired and revoked from the NovaCode that holds the connection.
- **If that NovaCode exits, a later one takes over** within about 30 seconds (the bridge watchdog restarts it). The exited one's sessions are gone with it.

Background jobs on the phone still list only the first NovaCode's own jobs. Needs NovaConnect 1.8.0 to show the folder headings; an older app shows the combined list without them.

## Install

```bash
uv tool upgrade novacode-cli
```
