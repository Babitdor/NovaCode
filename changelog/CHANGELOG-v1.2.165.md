# v1.2.165 — Voice notes on the graphics card

**Released 2026-12-29** · PyPI `novacode-cli==1.2.165` · tag `v1.2.165`

Local Whisper now runs on an NVIDIA graphics card when one is there, so a voice note from the phone is words in under a second.

## Fixed

- **The graphics card is found.** With `device` set to `auto`, local Whisper picked the card only when a CUDA build of PyTorch was installed, which the `voice` extra does not bring. It now asks CTranslate2, the library Whisper runs on, so the card is used whenever one is present. On a laptop RTX 4050 an 8-second note took about 0.6 s on the card, against 30 s or more on the CPU.
- **A card without its libraries falls back.** If the CUDA libraries are missing, NovaCode says which command installs them and uses the CPU instead of failing. Setting `device` to `cuda` still reports the error.

## Added

- **The `voice-gpu` extra** installs the CUDA libraries Whisper needs on Windows and Linux (about 2 GB): `uv tool install "novacode-cli[voice,voice-gpu]"`.
- **Voice notes inside the message.** NovaConnect 1.21.0 sends a short voice note with the message itself, which saves an upload round trip. Follower sessions get it as before.

## Docs

- **Benchmark results.** The README and `nova-evaluation/README.md` now give the Terminal-Bench 2.0 run of 2026-12-16: 72 of 89 tasks (80.9%) with `opencode/deepseek-v4.1-flash`, one attempt per task, with the method, the failures and the caveats. The evaluation README also notes that on Windows `uv sync` needs Python 3.13 or 3.12.
- This release also carries v1.2.164 (memory Nova can find again), which was not published on its own.

## Install

```bash
uv tool upgrade novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,voice-gpu,computer]"
```
