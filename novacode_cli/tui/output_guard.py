"""Keep output that bypasses the renderer off the Textual screen.

Textual repaints only the cells it knows are dirty. It does redirect
``sys.stdout``/``sys.stderr`` to its own capture while the app runs, so a bare
``print`` inside the loop is already dropped. Two channels still reach the
terminal anyway:

* the shared Rich ``console`` — on Windows it is built around
  ``sys.stdout.buffer`` at import time, so it holds the real terminal handle no
  matter what ``sys.stdout`` points at later;
* a ``logging`` handler installed before the app started, which kept the
  original stream object in the same way.

Those wrote *underneath* the rendered frame, and the text stayed there until a
later repaint happened to cover those cells — which is why the garbage seemed to
need a scroll to clear. ``guard_output()`` points them (and ``sys.stdout`` /
``sys.stderr``, for the windows outside Textual's redirect) at a bounded
in-memory sink, and hands the text back afterwards: nothing reaches the screen
and nothing is lost. Textual's driver writes to ``sys.__stdout__``, which is
deliberately left alone, so the TUI keeps painting normally.
"""

from __future__ import annotations

import contextlib
import io
import logging
import sys
import threading
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from collections.abc import Iterable
    from types import TracebackType

#: Bounds: a chatty library must not grow the sink (or the final report) forever.
MAX_LINES = 200
MAX_CHARS = 16_384
_NO_FILENO = "the TUI owns the terminal"


class _BinarySink(io.RawIOBase):
    """The ``buffer`` half of the sink.

    Callers write ``io.TextIOWrapper(sys.stdout.buffer, ...)`` to force UTF-8
    (several do, on Windows), so the stand-in has to survive being wrapped
    instead of raising mid-turn in code that never touched the screen.
    """

    def __init__(self, sink: _Sink) -> None:
        super().__init__()
        self._sink = sink

    def write(self, data: bytes | bytearray) -> int:
        self._sink.write(bytes(data).decode("utf-8", "replace"))
        return len(data)

    def writable(self) -> bool:
        return True


class _Sink:
    """A write-only stand-in for stdout/stderr that never reaches the terminal."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self) -> None:
        self._text = ""
        self._lock = threading.Lock()
        self.writes = 0
        self.buffer = _BinarySink(self)

    def write(self, text: str) -> int:
        """Retain a bounded tail of the text and report it as fully written."""
        with self._lock:
            self.writes += 1
            # Both bounds matter: a per-frame printer hits the line cap, a single
            # giant dump hits the character cap.
            self._text = "\n".join((self._text + text)[-MAX_CHARS:].splitlines()[-MAX_LINES:])
        return len(text)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise io.UnsupportedOperation(_NO_FILENO)

    def text(self) -> str:
        with self._lock:
            return self._text


class OutputGuard:
    """Redirect Python-level console output away from the TUI, then hand it back."""

    def __init__(self) -> None:
        """Start with a fresh sink; nothing is redirected until the block opens."""
        self._sink = _Sink()
        self._saved: list[tuple[object, str, object]] = []

    def __enter__(self) -> Self:
        """Point every Python-level console stream at the sink, once."""
        with _ACTIVE.lock:
            if _ACTIVE.guard is not None:
                return _ACTIVE.guard  # a nested block shares the outer redirect
            from novacode_cli.config.config import console

            originals = (sys.stdout, sys.stderr)
            self._redirect(sys, "stdout")
            self._redirect(sys, "stderr")
            self._redirect(console, "file")
            # A handler built before the swap holds the original stream, so it
            # would keep writing around the guard for the whole session.
            for handler in logging.root.handlers:
                if isinstance(handler, logging.StreamHandler) and handler.stream in originals:
                    self._redirect(handler, "stream")
            _ACTIVE.guard = self
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Restore the original streams once the outermost block exits."""
        with _ACTIVE.lock:
            if _ACTIVE.guard is not self:
                return  # an inner block; the outer one still holds the redirect
            for owner, attribute, original in reversed(self._saved):
                # A restore must not mask whatever ended the block.
                with contextlib.suppress(Exception):
                    setattr(owner, attribute, original)
            self._saved.clear()
            _ACTIVE.guard = None

    def _redirect(self, owner: object, attribute: str) -> None:
        original = getattr(owner, attribute, None)
        try:
            setattr(owner, attribute, self._sink)
        except (AttributeError, TypeError):  # e.g. a read-only stream property
            return
        self._saved.append((owner, attribute, original))

    @property
    def written(self) -> bool:
        """True when something tried to print while the guard was active."""
        return self._sink.writes > 0

    def output(self) -> str:
        """The trailing text that would have been printed, stripped."""
        return self._sink.text().strip()


class _Shared:
    """The one process-wide redirect; ``guard_output()`` blocks share it."""

    def __init__(self) -> None:
        self.guard: OutputGuard | None = None
        self.lock = threading.Lock()


_ACTIVE = _Shared()


def guard_output() -> OutputGuard:
    """Route ``print``/``console.print``/``logging`` away from the TUI screen."""
    return OutputGuard()
