# v1.2.126 — Computers for hosts that drive Nova over pipe mode

**Released 2026-12-10** · PyPI `novacode-cli==1.2.126` · tag `v1.2.126`

This release is the engine side of NovaDesk 0.17.0's Bots: each bot is a long-running `nova --mode pipe` process with a Linux computer of its own.

## Pipe mode

- **`/computer` in pipe mode.** `start`, `status`, `preview`, `pause`, `resume`, `stop`, `takeover`, `return` and `delete` now work from a pipe `command` frame. Each prints one JSON object (phase, stage, error and, for `start` and `preview`, the private viewer URL). Before, `/computer` existed only in the TUI.
- **Usable mid-turn.** `/computer` is the one command accepted while a prompt runs. Taking control or pausing exists to interrupt the agent's own use of the VM, so refusing it until the turn ended defeated the point.
- **Reasoning and status frames.** Pipe mode now forwards `reasoning_delta {content}` and `status {message}`. `message: null` means the activity indicator is idle. Both were dropped before.
- **A start that fails at once says why.** `/computer start` used to report "starting" and swallow an error raised before the boot began.

## Retained computers

- **One computer per host identity.** With `NOVA_COMPUTER_ID` set (lowercase letters, digits and dashes), the process binds a retained VM recorded in `~/.nova/computers/<id>.json`. It survives restarts of the process instead of being deleted with the session.
- **`computer_save_file(path)`.** With `NOVA_BOT_LIBRARY` set, the agent can copy a file of up to 25 MiB from the VM into that folder. Names are sanitised and never overwrite: a second `report.pdf` becomes `report (2).pdf`.
- **Wakes on use.** The agent's screenshot, action and save calls start its retained computer if it is stopped. A start that takes longer than 20 seconds keeps running in the background, and the call says "waking up, try again shortly" instead of failing at the tool timeout. Nova never makes a first computer on its own: that stays the user's `/computer start`.
- **A computer that died with its process is replaced.** Cua 0.9 resumes a QEMU guest only from suspend, which keeps it in memory. A guest that ended with its Nova process (the host quit or crashed, or the PC restarted) cannot boot again, so the next start deletes it and makes a new one, and its stage says so. Its files are lost.
- **Cleanup on exit.** Nova ends with `os._exit()`, which skips `atexit`, so computers were never cleaned up on a normal exit: a session's temporary VM was left behind and a retained one was never suspended. Both now happen before the process exits.
- **Broken starts no longer stick.** A first start that failed before Cua made the guest (no disk space, no hypervisor) left a manifest that failed every later start. A guest whose creation was interrupted was listed by Cua but could not start. Both are now cleaned up and a new computer is made. `delete` also cleared a flag only on failure, so every start after a successful delete was refused.

## Windows

- **WHPX crashes recover in seconds.** QEMU 11's WHPX backend can stop a new guest with "Unexpected VP exit code 4". Nova recognised this only after Cua's ten-minute ready timeout. It now reads the crash from the QEMU log as it happens and applies the `kernel-irqchip=off` recovery within about 20 seconds.

## Validation

- Unit tests for each case above: computer, retained computer, bot computer, Windows QEMU and pipe-mode frames, 94 tests in all.
- End to end in NovaDesk on Windows 11 with QEMU/WHPX:
  - A computer started, recovered from the WHPX crash and was ready in 35 to 94 seconds.
  - The owner took control and gave it back, and paused and resumed it mid-turn.
  - The bot's process was restarted, so its VM died. The bot's next `computer_save_file` was told "waking up", its retry ran on a replacement VM, and the file reached the Library.

## Limits

- A retained computer keeps its files only while its Nova process lives (see "replaced" above). Keeping them across restarts would need QEMU to outlive Nova, or a Cua release that can boot a stopped QEMU guest.
