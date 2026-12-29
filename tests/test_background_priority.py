"""Background work must not compete with the UI for CPU (Windows priority class)."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import psutil
import pytest

from novacode_cli.process_manager import ProcessManager
from novacode_cli.shell.middleware import ShellMiddleware

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows priority classes")

# A grandchild reports its own class: what a build or test run would get.
_REPORT = "import psutil; print(int(psutil.Process().nice()))"


@pytest.mark.parametrize("background", [True, False])
async def test_only_background_shell_jobs_run_below_the_ui(tmp_path, background):
    command = subprocess.list2cmdline([sys.executable, "-c", _REPORT])
    shell = ShellMiddleware(workspace_root=str(tmp_path))
    proc = await shell._spawn(
        command,
        None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        background=background,
    )
    output, _ = await proc.communicate()

    own = subprocess.BELOW_NORMAL_PRIORITY_CLASS if background else psutil.Process().nice()
    assert int(output.split()[-1]) == own


async def test_managed_process_runs_below_the_ui(tmp_path):
    command = subprocess.list2cmdline([sys.executable, "-c", _REPORT])
    manager = ProcessManager()
    lines: list[str] = []
    info = await manager.start_process(
        command, name="priority", working_dir=str(tmp_path), output_callback=lines.append
    )
    await info._process.wait()
    for _ in range(100):
        if lines:
            break
        await asyncio.sleep(0.05)

    assert int(lines[-1]) == subprocess.BELOW_NORMAL_PRIORITY_CLASS
