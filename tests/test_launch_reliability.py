"""Launch reliability: bounded helper commands, a stall dump, and the launch animation.

Right after a reboot, ``ollama ps`` starts the Ollama app, which inherits the
CLI's output. subprocess.run(timeout=3) then waited for that app to exit, and
the first ``nova`` launch hung.
"""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from novacode_cli.utils.proc import run_bounded

# A command that starts a long-lived process inheriting its output, then stalls.
_LEAVES_A_HOLDER = (
    "import subprocess, sys, time;"
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']);"
    "time.sleep(15)"
)


def test_the_timeout_holds_when_a_grandchild_keeps_the_output_open():
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded([sys.executable, "-c", _LEAVES_A_HOLDER], timeout=1)
    assert time.monotonic() - started < 6


def test_it_returns_output_and_exit_code_like_subprocess_run():
    done = run_bounded(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write('ok λ\\n'.encode()); "
            "sys.stderr.write('warn'); sys.exit(3)",
        ],
        timeout=20,
    )
    assert done.returncode == 3
    assert done.stdout.strip() == "ok λ"
    assert done.stderr == "warn"


def test_a_missing_command_raises_like_subprocess_run():
    with pytest.raises(FileNotFoundError):
        run_bounded(["nova-no-such-program-xyz"], timeout=5)


def test_a_stalled_agent_build_leaves_thread_stacks(tmp_path, monkeypatch):
    # The post-reboot hang left only "boot_animation_start" in startup.log.
    import faulthandler

    from novacode_cli import startup_trace

    monkeypatch.setattr(startup_trace, "_LOG_PATH", tmp_path / "startup.log")
    monkeypatch.setattr(startup_trace, "_stall_file", None)
    monkeypatch.setattr(startup_trace, "STALL_SECONDS", 1)
    try:
        startup_trace.mark("boot_animation_start")
        time.sleep(1.6)
    finally:
        faulthandler.cancel_dump_traceback_later()
        startup_trace._stall_file.close()
    dump = (tmp_path / "startup-stall.log").read_text(encoding="utf-8")
    assert "agent build started" in dump
    assert "test_a_stalled_agent_build_leaves_thread_stacks" in dump


def test_a_finished_agent_build_cancels_the_dump(tmp_path, monkeypatch):
    from novacode_cli import startup_trace

    monkeypatch.setattr(startup_trace, "_LOG_PATH", tmp_path / "startup.log")
    monkeypatch.setattr(startup_trace, "_stall_file", None)
    monkeypatch.setattr(startup_trace, "STALL_SECONDS", 1)
    startup_trace.mark("boot_animation_start")
    startup_trace.mark("agent_built")
    time.sleep(1.4)
    startup_trace._stall_file.close()
    dump = (tmp_path / "startup-stall.log").read_text(encoding="utf-8")
    assert "Thread" not in dump
    assert "File " not in dump


def test_the_launch_animation_draws_the_wordmark_two_comets_and_the_clock():
    from novacode_cli.launch_animation import HEIGHT, WIDTH, frame

    for elapsed in (0.0, 0.4, 1.3, 7.9):
        rows = frame(elapsed)
        assert len(rows) == HEIGHT + 1
        assert all(len(row.plain) == WIDTH for row in rows[:HEIGHT])
        assert "N O V A" in rows[HEIGHT // 2].plain
        assert sum(row.plain.count("●") for row in rows) == 2
        assert f"{elapsed:4.1f}s" in rows[-1].plain
    assert frame(0.0)[0].plain != frame(0.5)[0].plain or frame(0.0)[1].plain != frame(0.5)[1].plain
