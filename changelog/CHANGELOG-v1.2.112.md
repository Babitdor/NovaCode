# v1.2.112 — NovaConnect from anywhere, and Team mode that leads in Code mode

**Released 2026-12-01** · PyPI `novacode-cli==1.2.112` · tag `v1.2.112`

## NovaConnect from anywhere

The NovaConnect phone app now reaches this session from any Wi-Fi or mobile data
network, with no VPN, no port forwarding and nothing listening on this computer.

- **Your own relay.** Both sides keep one outbound, TLS WebSocket to a NovaConnect
  relay: a small Cloudflare Worker you deploy once for free (NovaConnect
  repository, `docs/relay.md`). Run
  `/remote start mobile --relay https://<your-relay>` once; the address is saved.
  `NOVACONNECT_RELAY_URL` works too.
- **End-to-end encrypted.** Every frame is sealed with ChaCha20-Poly1305 under an
  HKDF-SHA256 key from X25519, bound to this computer, the phone and the
  direction. Timestamps and ids stop replays. The relay forwards frames and
  cannot read or store them. NovaDesk and the app use the same construction and
  test vectors.
- **Pairing you confirm.** The QR code is single use and expires in 5 minutes.
  The phone and a TUI dialog show the same six-digit code, and nothing is paired
  until you allow it.
- **Approvals on the phone.** Tool approvals for turns the phone starts appear on
  the phone with Approve and Reject, through the same single-use approval broker
  as the chat bridges. Starting NovaConnect no longer turns on auto-approve.
- **Devices.** `/remote devices` lists paired phones and whether they are
  online. `/remote revoke <name|id|all>` cuts one off at once, at the relay too.
  The connection reconnects by itself, and the phone shows when this computer is
  offline.
- **Local mode stays.** `/remote start mobile --local` keeps the plain-HTTP
  local-network mode for a phone on the same Wi-Fi.

This computer's identity is kept in `~/.nova/novaconnect.json`.

## Team mode leads in Code mode

With Code mode on, some models ignored the team and did all the work through
`eval`, because Code mode's guidance ("eval is your primary surface", "use task
for agents") contradicted Team mode's instructions. In Team mode, Code mode now
adds a section after its guidance:

- **The lead** plans, starts teammates with the direct `summon_agent` tool and
  talks to them with `team_message`, never through `task(...)` or `eval`.
- **Teammates** message the lead and each other with `team_message` directly.

Outside Team mode, nothing changes.

## New dependency

- `cryptography` is now declared directly. It was already installed through
  `PyJWT[crypto]`.

## Verified

- **Tests:**
  - NovaConnect: the crypto vectors shared with the app and NovaDesk; pairing,
    covering the QR secret, the confirmation, single use and expiry; sealed
    calls; replays; revocation; phone approvals; and the `/remote` commands.
    These are in `tests/test_novaconnect_relay.py`.
  - Team mode: a test that the team tools stay direct in Code mode and that the
    Team section follows Code mode's guidance (`tests/test_agent_profiles.py`).
- **End to end against a local relay** (the real Worker in workerd), with this
  bridge and the app's own relay client:
  - A forged pairing was refused.
  - The matching code paired the phone, and reusing it was refused.
  - Encrypted calls, a phone approval, presence across a reconnect, and
    revocation all worked.
- **The app's web build** paired, approved and listed the computer through the
  relay.

Not verified:

- A deployed Cloudflare relay; this release was tested on a local relay.
- A physical phone.
- Team mode in Code mode with `stealth/glyph-cluster:free`: the test calls were
  refused with a 401 from Command Code.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
