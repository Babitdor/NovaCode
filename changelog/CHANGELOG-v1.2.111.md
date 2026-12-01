# v1.2.111 — NovaConnect: talk to Nova from your phone

**Released 2026-12-01** · PyPI `novacode-cli==1.2.111` · tag `v1.2.111`

## NovaConnect

`/remote start mobile` serves the current Nova session to your phone over your
local network.

- **Pair with a QR code.** The command prints a QR code and a pairing link. Scan
  the code with the NovaConnect app, or paste the link into it. A phone browser
  can also open the link directly; NovaCode serves a small web version of the
  app at the same address.
- **Follow and steer the session.** The phone shows the conversation live,
  including Nova's reply while it streams, and can send Nova messages. They
  run as normal turns of this session.
- **Stays paired.** The pairing code is saved, so a phone stays paired across
  sessions. `/remote start mobile --new-code` revokes every paired phone,
  `/remote forget mobile` deletes the saved code, and `--port N` picks the port
  (default 47801).
- **One protocol with NovaDesk.** The bridge answers the same JSON-RPC subset as
  NovaDesk (`initialize`, `list_tasks`, `read_task`, `send_message` at
  `POST /mcp`), so one phone app works with both.

### Security

- Every request must carry the pairing code as a bearer token, compared in
  constant time. The code travels in the pairing link's fragment, which never
  reaches a server log.
- The connection is **plain HTTP on your local network**: anyone who can watch
  that network's traffic can read the code. Use it on networks you trust.
- While the bridge runs, Nova auto-approves tool calls, as it does for the other
  remote bridges; `/remote stop` restores your setting.

## New dependency

- `segno` (pure Python, no dependencies of its own) draws the pairing QR code in
  the terminal.

## The phone app

The NovaConnect phone app is an Expo (React Native) app in its own repository;
it is not part of this package.

## Verified

- The bridge round trip: pairing, a wrong code refused, sending a message and
  reading the live and final reply (`tests/test_remote_mobile.py`).
- The NovaConnect app's own client code was run against this bridge: pairing,
  the CLI session, sending and reading.
- The printed QR code, rebuilt as an image and decoded with OpenCV, gives back the
  exact pairing link.

## Limits

- One session per bridge: the phone sees the session that ran
  `/remote start mobile`.
- Tool approvals cannot be answered from the phone yet; while connected, Nova
  auto-approves them.
- The QR code is drawn for a dark terminal. On a light terminal its colours are
  inverted, which some scanners do not read; paste the link instead.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
