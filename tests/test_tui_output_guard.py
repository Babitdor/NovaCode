"""Stray output must not reach the terminal while the TUI owns it.

Textual redirects sys.stdout/stderr to its own capture while the app runs, so a
bare print is already dropped. What is *not* redirected is the shared Rich
console (on Windows it is built around sys.stdout.buffer at import, i.e. the
real terminal) or a logging handler installed before the app started. Those
wrote straight onto the screen, and the text stayed there until a later repaint
covered those cells — the artifact that seemed to need a scroll.
"""

from __future__ import annotations

import io
import logging
import sys

from novacode_cli.config.config import console
from novacode_cli.tui.output_guard import MAX_CHARS, MAX_LINES, guard_output


def test_nothing_reaches_the_terminal_while_the_app_owns_it() -> None:
    foreign = io.StringIO()
    original = (sys.stdout, sys.stderr, console.file)
    handler: logging.Handler | None = None
    try:
        sys.stdout = foreign
        sys.stderr = foreign
        console.file = foreign
        # Built *after* the swap, like a handler a library installs at import.
        handler = logging.StreamHandler()
        logging.root.addHandler(handler)
        with guard_output() as guard:
            print("a stray line")  # noqa: T201 — the stray write is the subject
            console.print("rich noise")
            logging.getLogger("nova.guard.test").warning("log noise")
            captured = guard.output()
            assert guard.written
        assert foreign.getvalue() == "", "foreign text would corrupt the frame"
    finally:
        sys.stdout, sys.stderr = original[0], original[1]
        console.file = original[2]
        if handler is not None:
            logging.root.removeHandler(handler)
    for expected in ("a stray line", "rich noise", "log noise"):
        assert expected in captured


def test_the_original_streams_are_restored() -> None:
    before = (sys.stdout, sys.stderr, console.file)
    with guard_output():
        assert (sys.stdout, sys.stderr, console.file) != before
    assert (sys.stdout, sys.stderr, console.file) == before


def test_a_nested_guard_restores_only_at_the_outer_exit() -> None:
    before = sys.stdout
    with guard_output():
        guarding = sys.stdout
        with guard_output() as inner:
            assert inner is not None
            assert sys.stdout is guarding
        assert sys.stdout is guarding, "the outer block is still guarding"
    assert sys.stdout is before


def test_the_capture_is_bounded() -> None:
    """A library that prints per frame must not grow the report without limit."""
    with guard_output() as guard:
        for index in range(1000):
            print(f"line {index}")  # noqa: T201 — exercising the guard
    captured = guard.output()
    assert captured.count("\n") + 1 <= MAX_LINES
    assert "line 999" in captured, "the newest lines are the useful ones"


def test_one_huge_write_is_truncated_to_its_tail() -> None:
    with guard_output() as guard:
        print("x" * (MAX_CHARS * 3))  # noqa: T201 — exercising the guard
    assert len(guard.output()) <= MAX_CHARS


def test_the_sink_survives_a_utf8_wrapper() -> None:
    """Several Windows paths wrap the stdout buffer to force UTF-8."""
    with guard_output() as guard:
        wrapped = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        with wrapped:
            wrapped.write("wrapped noise")
    assert "wrapped noise" in guard.output()


def test_rich_capture_still_works_inside_the_guard() -> None:
    """The TUI renders legacy command output through console.capture()."""
    with guard_output() as guard:
        with console.capture() as capture:
            console.print("rendered helper")
        assert "rendered helper" in capture.get()
    assert "rendered helper" not in guard.output(), "a capture is not a stray write"


async def test_the_rich_console_is_guarded_while_the_app_runs() -> None:
    """Textual redirects prints, but never the shared console the commands use."""
    from textual.app import App, ComposeResult
    from textual.widgets import Static

    class Tiny(App):
        def compose(self) -> ComposeResult:
            yield Static("hello", id="body")

    app = Tiny()
    with guard_output() as guard:
        async with app.run_test() as pilot:
            await pilot.pause()
            console.print("command chatter")
            await pilot.pause()
            assert app.query_one("#body", Static).render() is not None
    assert "command chatter" in guard.output()
