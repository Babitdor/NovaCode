"""Local shell execution: stream to completion, no 5s prompt-detection cap.

The old ``_run_local_command`` ran with a 5s timeout and reported any command that
took longer as a timeout error (and killed it) — so builds/installs/tests in local
mode falsely failed. These lock in the rewrite: commands run to the full
``self._timeout`` on a single process, with output returned in the ToolMessage.
"""

from __future__ import annotations

from novacode_cli.shell.middleware import ShellMiddleware

# Calling the sync entry point (which bridges to asyncio in a worker thread / fresh
# loop) avoids pytest-asyncio event-loop-policy issues with subprocesses on Windows.


def _mw(timeout: float = 30.0) -> ShellMiddleware:
    return ShellMiddleware(workspace_root=".", timeout=timeout)


def test_a_spawn_with_an_unusable_cwd_names_the_path():
    """WinError 267 must never surface as a pathless "directory name is invalid".

    A cwd that is a FILE (or vanished) raises NotADirectoryError with NO path
    in str() — observed in the field as a subagent crash with only "[WinError
    267] The directory name is invalid". _spawn now re-raises with the cwd in
    the message.
    """
    import asyncio
    import os
    import tempfile

    async def _run():
        mw = ShellMiddleware(workspace_root=".", timeout=30)
        file_cwd = os.path.join(tempfile.gettempdir(), "nova_test_file.txt")
        with open(file_cwd, "w", encoding="utf-8") as fh:
            fh.write("x")
        try:
            mw._workspace_root = file_cwd
            await mw._spawn("echo hi", None, stdin=0, stdout=0, stderr=0)
            raise AssertionError("expected OSError")
        except OSError as exc:
            assert "nova_test_file.txt" in str(exc), str(exc)
            assert "Could not start the command in cwd" in str(exc)
        finally:
            os.unlink(file_cwd)

    asyncio.run(_run())


def test_quick_command_returns_output():
    r = _mw()._run_local_command('python -c "print(7*6)"', tool_call_id="t")
    assert "42" in r.content
    assert r.status == "success"


def test_nonzero_exit_is_reported_as_error_with_code():
    r = _mw()._run_local_command('python -c "import sys; sys.exit(3)"', tool_call_id="t")
    assert r.status == "error"
    assert "Exit code: 3" in r.content


def test_command_longer_than_5s_runs_to_completion():
    # Regression: the old path killed every command at 5s. A ~6s command must
    # complete successfully, not return a timeout error.
    r = _mw(timeout=30.0)._run_local_command(
        "python -c \"import time; time.sleep(6); print('finished')\"",
        tool_call_id="t",
    )
    assert r.status == "success", r.content
    assert "finished" in r.content


def test_runaway_command_is_terminated_at_timeout():
    r = _mw(timeout=2.0)._run_local_command(
        'python -c "import time; time.sleep(60)"', tool_call_id="t"
    )
    assert r.status == "error"
    assert "terminated" in r.content


def test_windows_prefers_git_bash_over_the_wsl_launcher(tmp_path, monkeypatch):
    """System32 is first on PATH, and its bash.exe is WSL: C:/ paths break there."""
    import shutil
    import sys

    from novacode_cli.shell import middleware

    git_bash = tmp_path / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.write_text("")
    git_exe = tmp_path / "Git" / "cmd" / "git.exe"
    git_exe.parent.mkdir(parents=True)
    git_exe.write_text("")
    wsl = r"C:\Windows\System32\bash.exe"
    monkeypatch.setattr(sys, "platform", "win32")
    for env in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(
        shutil, "which", lambda name: {"bash": wsl, "git": str(git_exe)}.get(name)
    )
    assert middleware.find_bash() == str(git_bash)

    git_bash.unlink()  # no Git Bash at all: WSL is better than no bash
    assert middleware.find_bash() == wsl
