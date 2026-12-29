# v1.2.167 — Installs on Python 3.14

**Released 2026-12-29** · PyPI `novacode-cli==1.2.167` · tag `v1.2.167`

`uv tool install` and `uv tool upgrade` work again on Windows when the newest Python on the machine is 3.14.

## Fixed

- **Installing on Python 3.14.** `uv tool` picks the newest Python it finds. NovaCode held `pywinpty` below 3, and no 2.x release ships a Python 3.14 wheel, so uv tried to build it from source, which needs a Rust toolchain, and the install failed. NovaCode now uses `pywinpty` 3.0.1 or later (3.1.2 in the lock), which has wheels for Python 3.11 to 3.15.
- **Noisy `!!` commands stay smooth.** `pywinpty` 3 hands terminal output over a line or two at a time, so a command printing thousands of lines was parsed on the UI loop piece by piece. The inline shell now gathers output that arrives back to back into one chunk, up to 16 KB: 3,000 lines arrived as 3 chunks instead of 894, parsed off the UI loop as before.

## Install

```bash
uv tool upgrade novacode-cli
```

If an earlier upgrade failed on `pywinpty`, reinstall:

```bash
uv tool install --force novacode-cli
```

Or a fresh install, with optional extras:

```bash
uv tool install novacode-cli
uv tool install "novacode-cli[voice,voice-gpu,computer]"
```
