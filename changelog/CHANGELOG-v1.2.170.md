# v1.2.170 — Updates that go through

**Released 2026-12-30** · PyPI `novacode-cli==1.2.170` · tag `v1.2.170`

`/update` and `nova update` now reach the new release in the cases where they used to fail.

## Fixed

- **A pinned install updates.** An installation made with an exact version (`uv tool install novacode-cli==1.2.168`) could never update: `uv tool upgrade` obeys the pin, so every update failed with "Expected NovaCode … or newer". NovaCode now installs the release itself for such an installation, with the same extras, Python and extra packages, and loosens the pin to `>=` so a plain `uv tool upgrade` works afterwards.
- **A release minutes old is found.** PyPI lets uv reuse its list of versions for 10 minutes, so right after a release uv could miss the version NovaCode had announced. The download and the install now fetch NovaCode's version list fresh.
- **Nova comes back after a failed update.** When an update started from `/update` fails on Windows, Nova starts again if the installation still loads, instead of leaving you at the prompt. It stays closed only when the update left it unable to start.
- **The download uses Nova's own Python.** The download before the restart used the Python recorded by uv, or uv's default when there was none, so it could fetch packages for a different Python, or fail where the real update would have worked.
- **Clearer advice.** "Close other Nova windows" now appears only when a file really was in use.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,voice-gpu,computer]"
```
