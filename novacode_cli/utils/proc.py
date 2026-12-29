"""Run a short helper command whose timeout really holds."""

from __future__ import annotations

import os
import subprocess
import tempfile
from contextlib import suppress

#: ``creationflags`` for background work, so it cannot starve the UI of CPU:
#: below normal in the Windows scheduler, and inherited by whatever the child
#: starts. 0 elsewhere (on Linux each new session is its own autogroup, where
#: nice does not rank it against the UI).
BACKGROUND_FLAGS = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)


def run_bounded(
    cmd: list[str], *, timeout: float, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Like ``subprocess.run(cmd, capture_output=True, text=True, timeout=...)``, bounded.

    On Windows, ``subprocess.run`` handles a timeout by killing the child and
    then reading its pipes with no timeout. A process the child started keeps
    those pipes open, so the read never ends: ``ollama ps`` right after a reboot
    starts the Ollama app, and Nova's launch hung until the terminal was closed.
    Output goes to temporary files instead, which have no end to wait for.

    Raises:
        subprocess.TimeoutExpired: The command outlived ``timeout``; it was killed.
        OSError: The command could not be started (FileNotFoundError when missing).
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(  # noqa: S603 -- fixed argv from the caller, no shell.
            cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, creationflags=flags, env=env
        )
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
            raise
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(
            cmd,
            proc.returncode,
            out.read().decode("utf-8", errors="replace"),
            err.read().decode("utf-8", errors="replace"),
        )
