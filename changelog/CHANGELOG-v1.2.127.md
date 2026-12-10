# v1.2.127 — A retained computer that says it is starting

**Released 2026-12-10** · PyPI `novacode-cli==1.2.127` · tag `v1.2.127`

Engine side of NovaDesk 0.17.1.

## Fixes

- **Starting is reported at once.** A retained computer's start used to stay "stopped" while it checked whether its VM still existed, which takes seconds under Cua. A host polling status showed Start again, and a second start raced the first. It now reports `starting` (stage "Checking the computer") before those checks, and a second start is refused as "already starting".
- **Accurate stages.** "Resuming the computer" appears only when a suspended VM is resumed; a VM that died with its Nova process is replaced, with the stage saying so.
