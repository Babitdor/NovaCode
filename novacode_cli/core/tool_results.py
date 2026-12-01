"""Call-scoped source data, separate from tool-result presentation."""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from deepagents.backends.protocol import ReadResult
    from langchain_core.messages import ToolMessage

DISPLAY_NOTE = "nova_display_note"
MAX_INTERMEDIATE_CHARS = 1_000_000
_MAX_CAPTURED_READS = 2


def data_text(content: str, metadata: Mapping[str, object]) -> str:
    """Undo only our own decoration when subsequent middleware left it intact."""
    note = metadata.get(DISPLAY_NOTE)
    if (
        isinstance(note, dict)
        and isinstance(note.get("before"), str)
        and note.get("after") == content
    ):
        return note["before"]
    return content


def append_display_note(result: ToolMessage, note: str) -> ToolMessage:
    """Preserve machine data while accumulating human-visible diagnostics."""
    if not isinstance(result.content, str):
        return result
    rendered = result.content + note
    return result.model_copy(
        update={
            "content": rendered,
            "additional_kwargs": {
                **result.additional_kwargs,
                DISPLAY_NOTE: {
                    "before": data_text(result.content, result.additional_kwargs),
                    "after": rendered,
                },
            },
        }
    )


@dataclass
class ReadCapture:
    """Hold only the reads performed by one guarded native invocation."""

    pages: list[ReadResult] = field(default_factory=list)
    active: bool = True
    too_large: bool = False

    def record(self, page: ReadResult) -> None:
        """Retain one result and an ambiguity sentinel without unbounded buffering."""
        if not self.active:
            return
        if page.file_data and len(page.file_data["content"]) > MAX_INTERMEDIATE_CHARS:
            self.too_large = True
            return
        if len(self.pages) < _MAX_CAPTURED_READS:
            self.pages.append(page)

    def source_text(self, display: object) -> str | None:
        """Return exact text only when the complete rendered page survived middleware."""
        if self.too_large:
            message = "Read exceeds the intermediate size limit; request a smaller offset/limit."
            raise ValueError(message)
        if not self.pages:
            return None
        if len(self.pages) != 1:
            message = "Ambiguous filesystem read; request one smaller source page."
            raise ValueError(message)
        page = self.pages[0]
        if page.start_line is None or not page.file_data or page.file_data["encoding"] != "utf-8":
            return None
        from deepagents.backends.utils import format_content_with_line_numbers

        raw = page.file_data["content"]
        rendered = format_content_with_line_numbers(raw, start_line=page.start_line)
        complete = isinstance(display, str) and rendered in display
        if not complete and isinstance(display, str) and page.end_line is not None:
            # Some installed SDKs emit a status header and verbatim rows, without gutters.
            total = f" of {page.total_lines}" if page.total_lines is not None else r"(?: of \d+)?"
            header = re.search(
                rf"(?m)^@@ lines {page.start_line}-{page.end_line}{total}(?: \| [^\n]*)? @@\n",
                display,
            )
            complete = header is not None and display[header.end() :] == raw.removesuffix("\n")
        if not complete:
            # Give the model numbers, not just "smaller": a model that knows the
            # rendered size and its window can compute a working limit in one
            # retry instead of bouncing off this guard three times.
            if isinstance(display, str):
                window_lines = (
                    (page.end_line - page.start_line + 1)
                    if page.end_line is not None and page.end_line > page.start_line
                    else max(1, len(raw.splitlines()))
                )
                suggested = max(1, int(window_lines * len(display) / max(1, len(rendered)) * 0.8))
                lines = raw.split("\n")
                widest = max(range(len(lines)), key=lambda i: len(lines[i]))
                if len(lines[widest]) >= len(display) * 0.8:
                    # No limit helps: read_file pages by line and this one line
                    # alone overflows a read. Saying "smaller limit" made models
                    # retry limit=4, 3, 1… until they gave up.
                    line_no = page.start_line + widest
                    message = (
                        f"Line {line_no} is ~{len(lines[widest]):,} characters, longer than one "
                        "read can show; read_file cannot page inside a line. Read the rest of "
                        "the file around it (offset/limit that skip that line), search it with "
                        "grep, or take a slice with execute: "
                        f"(Get-Content <file>)[{line_no - 1}].Substring(0, 4000) in PowerShell, "
                        f"sed -n '{line_no}p' <file> | cut -c1-4000 in Bash."
                    )
                    raise ValueError(message)
                message = (
                    "Read output was transformed or truncated by the display pipeline "
                    f"(showing ~{len(display):,} of ~{len(rendered):,} rendered characters "
                    f"for lines {page.start_line}-{page.end_line}). "
                    f"Request a smaller offset/limit — retry with limit={suggested}, "
                    "then page forward with offset."
                )
            else:
                message = (
                    "Read output was transformed or truncated; request a smaller offset/limit."
                )
            raise ValueError(message)
        return raw


current_read_capture: ContextVar[ReadCapture | None] = ContextVar("nova_read_capture", default=None)


@contextmanager
def capture_file_read(*, enabled: bool) -> Iterator[ReadCapture | None]:
    """Isolate concurrent calls and stop accepting late results after cancellation."""
    capture = ReadCapture() if enabled else None
    token = current_read_capture.set(capture)
    try:
        yield capture
    finally:
        if capture is not None:
            capture.active = False
        current_read_capture.reset(token)
