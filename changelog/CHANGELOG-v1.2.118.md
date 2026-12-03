# v1.2.118 — /update shows its download, then a Restart button

**Released 2026-12-03** · PyPI `novacode-cli==1.2.118` · tag `v1.2.118`

## Updates

- **A progress bar while /update downloads** — above the prompt, for example "NovaCode 1.2.119 · Downloading 120.4 of 286.0 MB" with a percentage. You keep working while it downloads. The bar follows the bytes of the large packages uv announces, so it can move in steps.
- **A Restart button when it is ready** — "Restart and install" installs the release and reopens your session; "What's new" opens the changelog; "Later" hides it until the next `/update`, which shows the buttons again without downloading twice. The prompt keeps focus, so pressing Enter while typing never restarts Nova.

## NovaConnect

- **Background tasks on the phone** — the phone can list background tasks (Ctrl+B or started by Nova), read their output, and stop or restart them. Needs NovaConnect 1.1.0.
- **Approvals per session** — the session list tells the phone how many approvals wait in each session.

## Verified

- `tests/test_update_prefetch.py`, `tests/test_tui_update_release.py` and the `/update` tests in `tests/test_tui_app.py`: 18 passed.
- `tests/test_novaconnect_jobs.py`: 3 passed.
- The progress reading against a real `uv tool install`, and screenshots of both panel states.

## Not verified

- A real `/update` from this version to a newer release.
- Stopping a real background task from the phone.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
