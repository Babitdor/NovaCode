"""Noisy commands must leave time for input and retain bounded display state."""

import asyncio
import sys
import time
from collections import deque

import pytest
from rich.text import Text

from novacode_cli.tui.output_body import OutputBody
from novacode_cli.tui.shell_output import shell_output_batches
from novacode_cli.tui.widgets import OutputLog
from tests.test_tui_sessions import isolated_session_config  # noqa: F401


async def test_buffered_pipe_yields_between_batches_and_preserves_lines():
    stream = asyncio.StreamReader()
    stream.feed_data(b"line\n" * 20000)
    stream.feed_eof()
    pulses = 0
    done = False

    async def pulse():
        nonlocal pulses
        while not done:
            pulses += 1
            await asyncio.sleep(0)

    watcher = asyncio.create_task(pulse())
    count = 0
    async for lines in shell_output_batches(stream):
        assert all(line == "line" for line in lines)
        count += len(lines)
    done = True
    await watcher
    assert count == 20000
    assert pulses > 4, "ready pipe reads must not monopolize the event loop"


async def test_long_lines_and_split_utf8_have_no_readline_limit_or_corruption():
    content = "猫🦉" * 25000
    stream = asyncio.StreamReader()
    stream.feed_data(content.encode() + b"\nlast")
    stream.feed_eof()
    lines = []
    async for batch in shell_output_batches(stream):
        lines.extend(batch)
    assert "".join(lines[:-1]) == content
    assert lines[-1] == "last"
    assert all(len(line) <= 32768 for line in lines)


async def test_interactive_prompt_without_newline_is_displayed_before_exit():
    stream = asyncio.StreamReader()
    stream.feed_data(b"Proceed? ")
    batches = shell_output_batches(stream, flush_partial=True)
    assert await asyncio.wait_for(anext(batches), 1) == ["Proceed? "]
    stream.feed_eof()
    assert [line async for batch in batches for line in batch] == []


def test_appending_and_evicting_output_only_wraps_new_lines(monkeypatch):
    from novacode_cli.tui import output_body

    wrapped = []
    original_batch = output_body.line_boundaries_batch

    def batch(plains, width, wrap):
        wrapped.extend(plains)
        return original_batch(plains, width, wrap)

    monkeypatch.setattr(output_body, "line_boundaries_batch", batch)
    lines = deque(Text(f"{n}: " + "wide output " * 8) for n in range(1000))
    body = OutputBody(wrap=True, highlighter=None)
    body.replace_lines(lines)
    body._wrap_rows(80)
    assert len(wrapped) == 1000
    for _ in range(100):
        lines.popleft()
        lines.append(Text("new line"))
        body.replace_lines(lines)
        body._wrap_rows(80)
    assert len(wrapped) == 1100, "unchanged retained lines must not wrap every frame"
    assert len(body._wrap_cache) == 1000
    assert {id(line) for line in lines} == set(body._wrap_cache)
    body._wrap_rows(40)
    assert len(wrapped) == 2100
    body.on_unmount()
    assert not body._wrap_cache


def test_rewrite_flush_rebuilds_rows_and_stays_linear(monkeypatch):
    """A stream that rewrites its buffer each flush must not wedge the flush.

    The old head-eviction scan tried every split point with slice compares
    (O(n²) per flush) before falling back to a rebuild; the candidate scan
    bails after one pass.
    """
    from novacode_cli.tui import output_body

    body = OutputBody(wrap=True, highlighter=None)
    lines = deque(Text(f"gen {n}: " + "payload " * 20) for n in range(400))
    body.replace_lines(lines)
    body._wrap_rows(80)
    assert len(body._lines) == 400

    # Rewrite storm: every flush replaces the whole buffer with fresh lines.
    generation = 0
    for _ in range(30):
        generation += 1
        lines = deque(Text(f"gen {generation}: " + "payload " * 20) for _ in range(400))
        body.replace_lines(lines)
        body._wrap_rows(80)
        assert len(body._rows) >= 400
        assert len(body._lines) == 400
        assert body._lines[0].plain.startswith(f"gen {generation}: ")

    # The retained wrap cache only holds the current generation's lines.
    assert set(body._wrap_cache) == {id(line) for line in lines}


def test_eviction_of_every_line_clears_cleanly():
    body = OutputBody(wrap=True, highlighter=None)
    lines = deque(Text(f"line {n}") for n in range(50))
    body.replace_lines(lines)
    body._wrap_rows(80)
    assert body._rows

    lines.clear()  # the stream ended: empty replacement
    body.replace_lines(lines)
    body._wrap_rows(80)
    assert body._rows == []
    assert body._wrap_cache == {}
    # Every row vanished, so the next refresh must lay out (0 != the
    # previous 50) — the incremental eviction recorded the new total.
    assert body._last_layout_rows == 0

    lines.append(Text("after the storm"))
    body.replace_lines(lines)
    body._wrap_rows(80)
    assert len(body._rows) == 1


def test_large_ansi_string_is_bounded_before_decoding(monkeypatch):
    parsed = []
    original = Text.from_ansi

    def parse(text, *args, **kwargs):
        parsed.append(len(text))
        return original(text, *args, **kwargs)

    monkeypatch.setattr(Text, "from_ansi", parse)
    output = OutputLog(max_chars=1000)
    output.write("discarded " * 100000 + "\x1b[32mlatest")
    assert parsed == [999]
    assert output.lines[-1].text.endswith("latest")


def test_plain_shell_output_skips_ansi_decoder(monkeypatch):
    def unexpected(_content):
        raise AssertionError("plain output should not use the ANSI parser")

    monkeypatch.setattr(Text, "from_ansi", unexpected)
    output = OutputLog(markup=False)
    output.write("first\nsecond")
    assert [line.text for line in output.lines] == ["first", "second"]


@pytest.mark.timeout(30)
async def test_real_noisy_shell_batches_writes_and_prompt_remains_usable(tmp_path, monkeypatch):
    from textual.widgets import Static

    from novacode_cli.tui.widgets import OutputLog, PromptInput
    from tests.test_tui_subagent_panel import _app

    app = _app()
    script = tmp_path / "noisy.py"
    script.write_text("import sys\nfor n in range(20000): print('row-' + str(n))\n")
    writes = []
    original = OutputLog.write

    def feed(widget, content):
        writes.append(1)
        return original(widget, content)

    monkeypatch.setattr(OutputLog, "write", feed)
    async with app.run_test(size=(100, 35)) as pilot:
        await app._run_bash(f'!"{sys.executable}" "{script}"')
        await pilot.press("r", "e", "a", "d", "y")
        await app.workers.wait_for_complete()
        await pilot.pause(0.1)
        output = app._transcript().query_one(".bash-inline-log", OutputLog)
        assert "row-19999" in "\n".join(strip.text for strip in output.lines)
        assert len(writes) < 200, "a command output burst must be coalesced"
        header = app._transcript().query_one(".bash-inline-head", Static)
        assert "running" not in str(header.content)
        assert app.query_one("#prompt", PromptInput).value == "ready"


@pytest.mark.timeout(30)
async def test_noisy_interactive_terminal_parses_off_the_ui_loop(tmp_path, monkeypatch):
    import threading

    from novacode_cli.tui.terminal_view import InlineTerminal, TerminalCommandScreen
    from tests.test_tui_subagent_panel import _app

    script = tmp_path / "noisy_terminal.py"
    script.write_text("for n in range(3000): print('row-' + str(n))\n")
    ui_thread = threading.get_ident()
    parse_threads = []
    original = InlineTerminal.parse

    def parse(widget, content):
        parse_threads.append(threading.get_ident())
        return original(widget, content)

    monkeypatch.setattr(InlineTerminal, "parse", parse)
    app = _app()
    async with app.run_test(size=(100, 35)):
        await app._run_bash(f'!!"{sys.executable}" "{script}"')
        await app.workers.wait_for_complete()
        assert isinstance(app.screen, TerminalCommandScreen)
        # The bash worker finishing does not mean the last off-UI parse chunk
        # has been applied yet; converge on the final row instead of racing it.
        deadline = time.monotonic() + 10.0
        while "row-2999" not in app.screen.terminal.snapshot() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert "row-2999" in app.screen.terminal.snapshot()
        assert any(thread != ui_thread for thread in parse_threads)


async def test_conpty_drain_waits_for_silence_not_a_fixed_window(monkeypatch):
    """Output still flushing after exit must not be cut off by the drain clock."""
    from novacode_cli.ui import pty_shell

    clock = [0.0]
    monkeypatch.setattr(pty_shell.time, "monotonic", lambda: clock[0])
    # Old behaviour: EOF at the third timeout (0.4 s after exit), before row-2 arrived.
    reads = iter([TimeoutError, "row-1\n", TimeoutError, "row-2\n", *[TimeoutError] * 3])

    class Socket:
        timeout = pty_shell._PTY_READ_TIMEOUT

        def settimeout(self, value):
            self.timeout = value

    class Exited:
        pid, exitstatus = 1, 0
        fileobj = Socket()

        def isalive(self):
            return False

        def read(self, _size):
            if self.fileobj.timeout == pty_shell._PTY_BURST_GAP:
                raise TimeoutError  # nothing follows straight away
            clock[0] += 0.2  # each read on a slow runner
            item = next(reads)
            if item is TimeoutError:
                raise TimeoutError
            return item

    shell = pty_shell.PtyShell(Exited())
    out = [await shell.read() for _ in range(7)]
    assert out == [None, "row-1\n", None, "row-2\n", None, None, ""]


async def test_execute_capture_stays_bounded_while_all_live_output_streams(monkeypatch):
    import tracemalloc

    from novacode_cli import events
    from novacode_cli.shell import jobs
    from novacode_cli.shell.middleware import ShellMiddleware

    class Stream:
        count = 0

        async def read(self, _size):
            self.count += 1
            return b"x" * 16384 if self.count <= 2000 else b""

    class Process:
        stdout = Stream()
        stdin = None
        returncode = 0

        async def wait(self):
            return 0

    async def spawn(*_args, **_kwargs):
        return Process()

    streamed = 0

    def emit(_id, text):
        nonlocal streamed
        streamed += len(text)

    middleware = ShellMiddleware(workspace_root=".", max_output_bytes=4000, timeout=60)
    monkeypatch.setattr(middleware, "_spawn", spawn)
    monkeypatch.setattr(events, "emit_tool_output", emit)
    tracemalloc.start()
    try:
        result = await middleware._async_local_shell("build", tool_call_id="test")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert streamed == 2000 * 16384
    assert result.content.startswith("x" * 2000)
    assert result.content.endswith("x" * 2000)
    assert "characters omitted from the middle" in result.content
    assert peak < 2_000_000, "discarded execute output must not be retained until completion"
    assert all(control.command != "build" for control in jobs._live)


async def test_cancel_after_stdout_closes_terminates_and_unregisters_process(monkeypatch):
    from textual.widgets import Static

    from novacode_cli.process_manager import ProcessManager
    from tests.test_tui_subagent_panel import _app

    waiting = asyncio.Event()
    exited = asyncio.Event()

    class Process:
        pid = 987654321
        returncode = None
        stdout = asyncio.StreamReader()

        async def wait(self):
            waiting.set()
            await exited.wait()
            return self.returncode

        def terminate(self):
            self.returncode = -15
            exited.set()

    process = Process()
    process.stdout.feed_eof()

    async def terminate_tree(proc, **kwargs):
        assert proc is process
        proc.terminate()

    from novacode_cli.shell.middleware import ShellMiddleware

    # This test owns a fake process. Real tree cleanup is exercised separately;
    # never run taskkill against a synthetic PID from a unit-test fixture.
    monkeypatch.setattr(ShellMiddleware, "_terminate_tree", terminate_tree)

    async def spawn(*_args, **_kwargs):
        return process

    app = _app()
    async with app.run_test(size=(100, 35)) as pilot:
        monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn)
        app._bg_shell_worker("quiet-command", 1, foreground=True)
        await asyncio.wait_for(waiting.wait(), timeout=5)
        for worker in app.workers:
            if worker.name == "_bg_shell_worker":
                worker.cancel()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert process.returncode == -15
        assert process.pid not in ProcessManager.get_instance()._processes
        head = app._transcript().query_one(".bash-inline-head", Static)
        assert "cancelled" in str(head.content)


def test_scrollbar_width_switching_only_wraps_new_lines(monkeypatch):
    """Layout measures a full log with and without its scrollbar every flush."""
    from novacode_cli.tui import output_body

    wrapped = []
    original_batch = output_body.line_boundaries_batch

    def batch(plains, width, wrap):
        wrapped.extend(plains)
        return original_batch(plains, width, wrap)

    monkeypatch.setattr(output_body, "line_boundaries_batch", batch)
    lines = deque(Text(f"{n}: " + "wide output " * 8) for n in range(100))
    body = OutputBody(wrap=True, highlighter=None)
    for _ in range(10):
        lines.popleft()
        lines.append(Text("new line"))
        body.replace_lines(lines)
        for width in (42, 40):
            body._wrap_rows(width)
            assert [row[0] for row in body._rows if row[1] == 0] == list(lines)
    assert len(wrapped) == 2 * (100 + 9)


async def test_background_job_output_stays_literal_and_unparsed(monkeypatch):
    """A Ctrl+B job's batch is stored line by line, never parsed as markup."""
    from tests.test_tui_sessions import _app

    stream = asyncio.StreamReader()
    stream.feed_data(b"[info] step 1\n[/done] step 2\n" * 50)
    stream.feed_eof()

    class Process:
        pid = 987654321
        returncode = 0
        stdout = stream

        async def wait(self):
            return 0

    async def spawn(*_args, **_kwargs):
        return Process()

    parsed = []
    original = OutputLog.write
    monkeypatch.setattr(
        OutputLog, "write", lambda self, content: (parsed.append(content), original(self, content))[1]
    )
    app = _app()
    async with app.run_test():
        monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn)
        await app._bg_shell_worker("noisy", 1).wait()
        stored = [line.plain for line in app._transcript().query_one(".bgshell-log")._output_lines]
        assert stored[:2] == ["[info] step 1", "[/done] step 2"]
        assert len(stored) == 100
        assert not parsed
