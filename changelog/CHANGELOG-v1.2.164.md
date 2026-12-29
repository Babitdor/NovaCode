# v1.2.164 — Memory Nova can find again

**Released 2026-12-29** · PyPI `novacode-cli==1.2.164` · tag `v1.2.164`

Lessons Nova saves are now filed where `memory_search` looks, and long memory pages are searched in full.

## Fixed

- **Project memory went into folders nobody read.** Nova was never told its project key, so it made up folder names. The prompt now gives the exact key, and both write tools refuse flat, nested or invented project folders and name the right path.
- **Only the start of a page was matched by meaning.** A page is now compared section by section and matched on its best passage.
- **A pending `/learning` review hid the original page.** Imported pages stay searchable until the approved copy is served in that project, or you reject or roll back that text.

## Good to know

- Pages already saved under an invented folder name are not moved automatically. Move them to `memories/projects/<project-key>/`.

## Install

```bash
uv tool upgrade novacode-cli
```
