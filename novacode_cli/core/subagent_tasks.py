"""Row data for the dynamic-subagents panel: pure mapping and formatting.

Three sources feed the panel and they disagree about shape, so the translation
lives here rather than in the renderer:

* ``langchain-quickjs`` publishes a ``subagent`` event per ``task()`` dispatch on
  LangGraph's ``custom`` stream (start / complete / error, with ``id``,
  ``eval_id``, ``subagent_type``, ``label``, ``description``, ``duration_ms`` and
  ``error``). One fan-out shares an ``eval_id``, which is what the panel shows as
  a phase.
* The sync ``task`` tool is tracked by :class:`SubagentTracker`, which records a
  start time per dispatch.
* Async (remote) tasks come from graph state as plain dicts with a status and an
  agent name, and no duration at all.

Everything here is pure: no Textual, no live app, so the column layout and the
event mapping can be tested without a terminal.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from rich.text import Text

if TYPE_CHECKING:
    from novacode_cli.ui_events import SubagentTask

#: The discriminator the quickjs bridge stamps on its fan-out events
#: (``langchain_quickjs._subagent.SUBAGENT_STREAM_EVENT_TYPE``). Compared as a
#: literal so this module never needs the package imported to be testable.
CUSTOM_EVENT_TYPE = "subagent"

#: Run-config metadata key naming the panel row a subagent's stream belongs to.
TASK_ID_METADATA_KEY = "nova_task_id"

#: The phase id async (remote) tasks are grouped under.
ASYNC_PHASE = "async"
PROFILE_PHASE = "profile-workers"


def format_context(used: int, window: int) -> str:
    """Show model context used, capacity, and the remaining percentage."""
    if not window:
        return "ctx —"

    def tokens(value: int) -> str:
        if value >= 1_000_000:
            return f"{value / 1_000_000:.1f}M"
        if value >= 1_000:
            return f"{value / 1_000:.0f}k"
        return str(value)

    percent = min(100, max(0, round(used / window * 100)))
    return f"ctx {tokens(used)}/{tokens(window)} · {percent}% · {100 - percent}% left"


#: How a row was launched. Drives the phase grouping's fallback label.
#: ``code`` is a subagent the Code Mode snippet delegated (``task()`` inside
#: a dispatched snippet) — it renders in the dock like an async row instead
#: of the inline transcript card the other foreground kinds use.
PHASE_KINDS = ("eval", "code", "direct", "async", "team")

#: Status glyphs, matching the vocabulary the rest of the TUI uses (✓ / ✗ from
#: the tool cards, the hourglass from a running tool).
STATUS_GLYPH = {"running": "⏳", "done": "✓", "failed": "✗", "stopped": "■"}

#: Width of the phases pane, and the caps that keep a 32-way fan-out readable.
PHASE_COLUMN = 18
MODEL_COLUMN = 18
TIME_COLUMN = 8
MAX_ROWS = 200
MAX_PHASES = 20
MAX_PREVIEW_ENTRIES = 400
#: A result's output kept for the preview: enough to read, bounded so 400 entries
#: from a long run cannot hold megabytes per subagent.
MAX_PREVIEW_OUTPUT = 6000

#: Layout thresholds, named so the intent survives a later tweak.
WIDE_PANEL = 70  # a pane this wide can afford a real model column
TWO_PANE_WIDTH = 60  # below this the phases pane is dropped instead of squeezed
SECONDS_PER_MINUTE = 60


def quickjs_event_type() -> str:
    """The bridge's own discriminator, if the package is importable.

    Falls back to the literal so the panel keeps working when
    ``langchain-quickjs`` is missing or has moved its constant.
    """
    try:
        from langchain_quickjs._subagent import (  # type: ignore[import-not-found]
            SUBAGENT_STREAM_EVENT_TYPE,
        )
    except Exception:  # noqa: BLE001 — feature detection, never a failure
        return CUSTOM_EVENT_TYPE
    return str(SUBAGENT_STREAM_EVENT_TYPE)


def format_elapsed(seconds: float) -> str:
    """``38.3s`` / ``1m 04s``, the TIME column."""
    if seconds < 0 or math.isnan(seconds):  # negative or NaN
        return "—"
    if seconds < SECONDS_PER_MINUTE:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(int(seconds), SECONDS_PER_MINUTE)
    return f"{minutes}m {rest:02d}s"


def elapsed_for(task: SubagentTask, now: float | None = None) -> float:
    """Seconds a task took, or has been running for.

    A finished row uses the duration its completing event carried, so the column
    stops moving and matches the bridge's own measurement. A running row ages
    against *now*.
    """
    if task.duration_ms is not None:
        return task.duration_ms / 1000.0
    if not task.started_at:
        return 0.0
    return max(0.0, (now if now is not None else time.time()) - task.started_at)


def status_glyph(status: str) -> str:
    """The single-cell mark in front of a row."""
    return STATUS_GLYPH.get(status, "•")


def task_from_custom_event(
    payload: object, *, now: float, model: str | None = None
) -> SubagentTask | None:
    """Translate one quickjs ``subagent`` stream event, or ``None`` for anything else.

    Returning ``None`` for unknown payloads matters: the custom stream carries
    whatever else middleware writes to it, and the loop forwards all of it.
    """
    from novacode_cli.ui_events import SubagentTask

    if not isinstance(payload, dict) or payload.get("type") != quickjs_event_type():
        return None
    task_id = str(payload.get("id") or "")
    status = {"start": "running", "complete": "done", "error": "failed"}.get(
        str(payload.get("phase") or "")
    )
    if not task_id or status is None:
        return None

    raw_duration = payload.get("duration_ms")
    duration_ms = int(raw_duration) if isinstance(raw_duration, (int, float)) else None
    if status == "running":
        started_at = now
    elif duration_ms is not None:
        # A completion for a dispatch we never saw start (a fan-out already in
        # flight when the panel appeared): back-date it so TIME is still right.
        started_at = now - duration_ms / 1000.0
    else:
        started_at = 0.0

    eval_id = payload.get("eval_id")
    phase_kind = str(payload.get("phase_kind") or "eval")
    if phase_kind not in PHASE_KINDS:
        phase_kind = "eval"
    return SubagentTask(
        task_id=task_id,
        status=status,
        phase_id=str(eval_id) if eval_id else None,
        phase_kind=phase_kind,
        subagent_type=str(payload.get("subagent_type") or ""),
        label=str(payload.get("label") or ""),
        description=str(payload.get("description") or ""),
        started_at=started_at,
        duration_ms=duration_ms,
        error=str(payload.get("error") or ""),
        model=model,
    )


def task_from_sync_dispatch(
    call_id: str,
    subagent_type: str,
    description: str,
    started_at: float,
    *,
    model: str | None = None,
) -> SubagentTask:
    """A dispatch through the blocking ``task`` tool."""
    from novacode_cli.ui_events import SubagentTask

    return SubagentTask(
        task_id=call_id,
        status="running",
        phase_kind="direct",
        subagent_type=subagent_type,
        label=description,
        description=description,
        started_at=started_at,
        model=model,
    )


def task_from_sync_completion(
    call_id: str,
    *,
    now: float,
    ok: bool,
    duration_ms: int | None = None,
    error: str = "",
    started_at: float = 0.0,
    subagent_type: str = "",
    description: str = "",
    model: str | None = None,
) -> SubagentTask:
    """The completing half of a blocking ``task`` call."""
    from novacode_cli.ui_events import SubagentTask

    resolved = duration_ms
    if resolved is None and started_at:
        resolved = int(max(0.0, now - started_at) * 1000)
    return SubagentTask(
        task_id=call_id,
        status="done" if ok else "failed",
        phase_kind="direct",
        subagent_type=subagent_type,
        label=description,
        description=description,
        started_at=started_at,
        duration_ms=resolved,
        error=error,
        model=model,
    )


#: Async task statuses, as the Agent Protocol reports them.
_ASYNC_STATUS = {
    "running": "running",
    "pending": "running",
    "queued": "running",
    "success": "done",
    "completed": "done",
    "done": "done",
    "failed": "failed",
    "error": "failed",
    "cancelled": "failed",
    # The watcher treats these as terminal (remote/async_task_watcher.py);
    # leaving them unmapped rendered them as running forever in the panel.
    "timeout": "failed",
    "interrupted": "failed",
}


def task_from_async_entry(
    entry: object, *, now: float, model: str | None = None
) -> SubagentTask | None:
    """A remote task from the graph's ``async_tasks`` state."""
    from novacode_cli.ui_events import SubagentTask

    if not isinstance(entry, dict):
        return None
    task_id = str(entry.get("task_id") or entry.get("thread_id") or "")
    if not task_id:
        return None
    status = _ASYNC_STATUS.get(str(entry.get("status") or "").lower(), "running")
    started_at = _parse_timestamp(entry.get("created_at")) or now
    return SubagentTask(
        task_id=f"async:{task_id}",
        status=status,
        phase_id="async",
        phase_kind="async",
        subagent_type=str(entry.get("agent_name") or "async"),
        label=str(entry.get("agent_name") or task_id),
        description=str(entry.get("thread_id") or ""),
        started_at=started_at,
        duration_ms=int(max(0.0, now - started_at) * 1000) if status != "running" else None,
        model=model,
    )


def _parse_timestamp(value: object) -> float | None:
    """Best-effort epoch seconds from an ISO string or a number."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(value).timestamp()
    except Exception:  # noqa: BLE001 — a bad timestamp must not lose the row
        return None


def phase_summary(tasks: list[SubagentTask]) -> tuple[int, int, int, int]:
    """``(done, total, phases, failed)`` for the panel's header."""
    done = sum(1 for task in tasks if task.status == "done")
    failed = sum(1 for task in tasks if task.status == "failed")
    phases = len({task.phase_id for task in tasks if task.phase_id}) or (1 if tasks else 0)
    return done, len(tasks), phases, failed


def panel_title(tasks: list[SubagentTask], *, collapsed: bool = False) -> Text:
    """The header line: caret, name, then the counts."""
    done, total, phases, failed = phase_summary(tasks)
    title = Text()
    title.append("▶ " if collapsed else "▼ ")
    title.append("Active subagents", style="bold")
    title.append("   ")
    title.append(
        f"{total} running"
        if tasks and all(task.status == "running" for task in tasks)
        else f"{done}/{total} done",
        style="dim",
    )
    title.append(" · ", style="dim")
    title.append(f"{phases} phase" + ("s" if phases != 1 else ""), style="dim")
    if failed:
        title.append(" · ", style="dim")
        title.append(f"{failed} failed", style="bold red")
    stopped = sum(task.status == "stopped" for task in tasks)
    if stopped:
        title.append(" · ", style="dim")
        title.append(f"{stopped} stopped", style="yellow")
    return title


def column_widths(width: int) -> tuple[int, int, int]:
    """``(name, model, time)`` widths for a task row *width* cells wide.

    The row spends six cells on layout — the glyph, a space, and two two-space
    separators — so the name column absorbs the remainder. Getting this wrong is
    an invisible bug until a row and the header no longer line up.
    """
    overhead = 6 + TIME_COLUMN
    model_width = MODEL_COLUMN if width >= WIDE_PANEL else max(8, width // 5)
    name_width = max(12, width - overhead - model_width)
    return name_width, model_width, TIME_COLUMN


def task_row(
    task: SubagentTask,
    *,
    width: int,
    now: float,
    selected: bool = False,
) -> Text:
    """One table row: glyph, task name (with its error), model, time.

    Finished rows never change (their duration is fixed), so they are cached
    per (task, width, selection): a dock holding the last 200 rows re-renders
    every second while anything runs, and rebuilding frozen rows each tick is
    wasted allocation on the UI thread.
    """
    if task.status in {"done", "failed", "stopped"}:
        global _ROW_CACHE_WIDTH
        if _ROW_CACHE_WIDTH != width:
            _ROW_CACHE.clear()
            _ROW_CACHE_WIDTH = width
        key = (
            task.task_id,
            width,
            selected,
            task.status,
            task.label,
            task.error,
            task.compacting,
        )
        cached = _ROW_CACHE.get(key)
        if cached is None:
            if len(_ROW_CACHE) >= _ROW_CACHE_CAP:
                # Evict the oldest rows, not the whole cache: a wholesale
                # clear made a dock near the cap re-render every row after
                # one burst of new finishes (and selection toggling keeps
                # two entries per row, so it hit the cliff constantly).
                for _ in range(_ROW_CACHE_EVICT):
                    _ROW_CACHE.pop(next(iter(_ROW_CACHE)), None)
            cached = _build_task_row(task, width=width, now=now, selected=selected)
            _ROW_CACHE[key] = cached
        return cached
    return _build_task_row(task, width=width, now=now, selected=selected)


_ROW_CACHE: dict[tuple, Text] = {}
_ROW_CACHE_WIDTH = -1
_ROW_CACHE_CAP = 512
_ROW_CACHE_EVICT = 128


def _build_task_row(
    task: SubagentTask,
    *,
    width: int,
    now: float,
    selected: bool = False,
) -> Text:
    name_width, model_width, _time_width = column_widths(width)
    name = task.label or task.description or task.subagent_type or task.task_id
    # Producers' labels already open with a kind prefix ("research: docling",
    # "tests: pkg/x"), and a matching subagent type on top of one reads as a
    # duplicate: "researcher: research: docling-0". So the type is only added to a
    # label that does not carry a prefix of its own.
    if task.subagent_type and not _has_kind_prefix(name):
        name = f"{task.subagent_type}: {name}"
    if task.status == "stopped":
        name = f"stopped: {name}"
    elif task.status == "failed" and task.error:
        # The failure text is the whole point of the row, so it gets the space
        # left over rather than the name being truncated to make room for it.
        name = f"{name} — {task.error}"
    if task.compacting:
        name = f"⟳ compacting · {name}"

    style = {"done": "dim", "failed": "red", "running": "", "stopped": "yellow"}.get(
        task.status, ""
    )
    row = Text(style=style)
    row.append(
        "● " if task.status == "running" else status_glyph(task.status) + " ",
        style="cyan" if task.status == "running" else style,
    )
    if task.phase_id == PROFILE_PHASE:
        from novacode_cli.agents.profiles import AGENT_COLORS

        row.append(_fit(name, name_width), style=AGENT_COLORS.get(task.subagent_type.lower()))
    else:
        row.append(_fit(name, name_width))
    row.append("  ")
    row.append(_fit(task.model or "—", model_width), style="dim")
    row.append("  ")
    row.append(format_elapsed(elapsed_for(task, now)).rjust(TIME_COLUMN), style="dim")
    if selected:
        row.stylize("reverse")
    return row


def phase_row(
    label: str,
    tasks: list[SubagentTask],
    *,
    now: float,
    expanded: bool = True,
    selected: bool = False,
) -> Text:
    """One entry in the phases pane: caret, label, progress, elapsed."""
    done, total, _phases, _failed = phase_summary(tasks)
    row = Text()
    row.append("▾ " if expanded else "▸ ")
    row.append(f"{label} ", style="bold")
    row.append(f"{done}/{total}", style="dim")
    row.append(" · ", style="dim")
    row.append(format_elapsed(sum(elapsed_for(task, now) for task in tasks)), style="dim")
    if selected:
        row.stylize("reverse")
    return row


def table_header(width: int) -> Text:
    """The ``TASK / MODEL / TIME`` header, aligned with :func:`task_row`.

    Indented two cells to sit over the name column, since a task row spends its
    first two on the status glyph and a space.
    """
    name_width, model_width, _time_width = column_widths(width)
    header = Text(style="dim")
    header.append("  ")
    header.append("TASK".ljust(name_width))
    header.append("  ")
    header.append("MODEL".ljust(model_width))
    header.append("  ")
    header.append("TIME".rjust(TIME_COLUMN))
    return header


@dataclass
class PanelBody:
    """A rendered panel, plus what each line belongs to.

    The mapping is what makes the panel clickable: a click arrives as a line
    offset, so the widget needs to know whether that line is a phase (toggle it)
    or a task (select it).
    """

    lines: list[Text]
    row_phases: list[str | None]
    row_tasks: list[str | None]
    #: The cell the task table starts at: a click left of it is on the phases pane.
    task_column: int = 0

    def phase_at(self, index: int) -> str | None:
        """The phase for line *index*, or ``None`` if it is not a phase row."""
        if 0 <= index < len(self.row_phases):
            return self.row_phases[index]
        return None

    def task_at(self, index: int) -> str | None:
        """The task id for line *index*, or ``None``."""
        if 0 <= index < len(self.row_tasks):
            return self.row_tasks[index]
        return None


def panel_body(
    tasks: list[SubagentTask],
    *,
    width: int,
    now: float,
    phase_order: list[str] | None = None,
    collapsed_phases: frozenset[str] | set[str] = frozenset(),
    selected: str | None = None,
) -> PanelBody:
    """The whole panel body: the phases pane beside the task table.

    Two panes, not one list, because they answer different questions: the left
    says which fan-out a task belongs to and how that fan-out is doing, the right
    is the per-task detail. Below ~60 cells the pane is dropped so the table keeps
    its columns rather than both being squeezed.
    """
    left_width = PHASE_COLUMN if width >= TWO_PANE_WIDTH else 0
    right_width = width - left_width - 1 if left_width else width

    left: list[Text | None] = []
    left_phases: list[str | None] = []
    if left_width:
        left.append(Text("Phases", style="dim"))
        left_phases.append(None)
        # Group in one pass: the per-phase filter below ran on every tick and
        # every coalesced paint, O(phases x tasks) on the UI thread.
        members_by_phase: dict[str, list[SubagentTask]] = {}
        for task in tasks:
            if task.phase_id:
                members_by_phase.setdefault(task.phase_id, []).append(task)
        for position, phase_id in enumerate(_ordered_phases(tasks, phase_order), start=1):
            members = members_by_phase.get(phase_id, [])
            collapsed = phase_id in collapsed_phases
            left.append(
                phase_row(
                    # Numbered, in arrival order: an eval call id's tail ("al_1")
                    # is not something to read a panel by.
                    {ASYNC_PHASE: "async", PROFILE_PHASE: "agents"}.get(phase_id, str(position)),
                    members,
                    now=now,
                    expanded=not collapsed,
                    selected=phase_id == selected,
                )
            )
            left_phases.append(phase_id)

    right: list[Text] = [table_header(right_width)]
    right_tasks: list[str | None] = [None]
    for task in tasks:
        if task.phase_id in collapsed_phases:
            continue
        right.append(task_row(task, width=right_width, now=now, selected=task.task_id == selected))
        right_tasks.append(task.task_id)
        if task.phase_id == PROFILE_PHASE:
            right.append(
                Text(
                    "  " + format_context(task.context_used, task.context_window),
                    style="dim",
                    overflow="ellipsis",
                    no_wrap=True,
                )
            )
            right_tasks.append(task.task_id)

    lines: list[Text] = []
    row_phases: list[str | None] = []
    row_tasks: list[str | None] = []
    for index in range(max(len(left), len(right))):
        line = Text()
        if left_width:
            pane = left[index] if index < len(left) else None
            # A line holds a phase and a task side by side; `task_column` tells
            # a click which of the two it landed on.
            row_phases.append(left_phases[index] if index < len(left_phases) else None)
            row_tasks.append(right_tasks[index] if index < len(right_tasks) else None)
            line.append_text(_pad(pane, left_width))
            line.append("│", style="dim")
        else:
            row_phases.append(None)
            row_tasks.append(right_tasks[index] if index < len(right_tasks) else None)
        if index < len(right):
            line.append_text(right[index])
        lines.append(line)
    return PanelBody(
        lines=lines,
        row_phases=row_phases,
        row_tasks=row_tasks,
        task_column=left_width + 1 if left_width else 0,
    )


def panel_lines(
    tasks: list[SubagentTask],
    *,
    width: int,
    now: float,
    phase_order: list[str] | None = None,
    selected: str | None = None,
) -> list[Text]:
    """Just the rendered lines of :func:`panel_body`."""
    return panel_body(tasks, width=width, now=now, phase_order=phase_order, selected=selected).lines


# ── preview: what one row is doing ───────────────────────────────────────────

#: One preview item: ``(kind, text, call_id)`` with kind "text" | "tool" |
#: "result" | "error" | "status". ``call_id`` ties a result to its tool call.
PreviewEntry = tuple[str, str, str]


@dataclass
class ToolDetail:
    """What the panel needs to draw one tool call the way the main page does.

    The preview entries are one-line summaries; this is the call's name, its
    arguments and its output, which the main page's tool row is built from.
    """

    name: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    output: str = ""
    is_error: bool = False
    done: bool = False


def bounded_output(output: object) -> str:
    """A tool's text output, cut so a preview of many calls stays small."""
    text = output if isinstance(output, str) else ""
    if len(text) <= MAX_PREVIEW_OUTPUT:
        return text
    return text[:MAX_PREVIEW_OUTPUT] + "\n… [output cut for the preview]"


def record_detail(
    details: dict[str, ToolDetail],
    kind: str,
    call_id: str,
    *,
    name: str = "",
    args: dict[str, Any] | None = None,
    output: str = "",
) -> None:
    """Keep the data behind a preview entry, keyed by the call it belongs to.

    A result may arrive before its call is recorded, so either one creates the entry.
    """
    if not call_id:
        return
    if kind == "tool":
        detail = details.setdefault(call_id, ToolDetail())
        detail.name, detail.args = name, dict(args or {})
    elif kind in ("result", "error"):
        detail = details.setdefault(call_id, ToolDetail())
        detail.output, detail.is_error, detail.done = bounded_output(output), kind == "error", True
    while len(details) > MAX_PREVIEW_ENTRIES:
        del details[next(iter(details))]


def append_preview(entries: list[PreviewEntry], kind: str, text: str, call_id: str = "") -> None:
    """Add one item, joining streamed text onto the text before it."""
    if kind == "text" and entries and entries[-1][0] == "text":
        entries[-1] = ("text", entries[-1][1] + text, "")
    else:
        entries.append((kind, text, call_id))
    del entries[:-MAX_PREVIEW_ENTRIES]


@dataclass(frozen=True)
class PreviewBlock:
    """One thing the preview shows: the agent's prose, a tool call, or a note.

    ``key`` identifies the block between refreshes, so the screen can update the
    widget it already has instead of rebuilding the page.
    """

    key: tuple[str, str | int]
    kind: str  # "text" | "tool" | "note" | "error"
    text: str
    call_id: str = ""
    #: For a tool block: ``("result" | "error", one-line summary)`` once it answered.
    outcome: tuple[str, str] | None = None


def preview_blocks(entries: list[PreviewEntry]) -> list[PreviewBlock]:
    """The preview's blocks, in the order the agent did things.

    A result is folded into the call it answers (matched by ``call_id``) and not shown
    twice; one with no call to sit beside (its call was trimmed, or it never had an id)
    stands alone as a note. Blank entries say nothing and are dropped.
    """
    outcome = {cid: (kind, text) for kind, text, cid in entries if cid and kind != "tool"}
    called = {cid for kind, _, cid in entries if cid and kind == "tool"}
    blocks: list[PreviewBlock] = []
    for index, (kind, text, cid) in enumerate(entries):
        if kind == "tool":
            blocks.append(
                PreviewBlock(("tool", cid or index), "tool", text, cid, outcome.get(cid))
            )
        elif kind == "text":
            if text.strip():
                blocks.append(PreviewBlock(("text", index), "text", text))
        elif cid not in called and text.strip():
            blocks.append(
                PreviewBlock(("note", index), "error" if kind == "error" else "note", text)
            )
    return blocks


def _message_text(message: dict[str, Any]) -> str:
    """A thread message's text, whether its content is a string or a list of parts."""
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            part if isinstance(part, str) else str(part.get("text") or "")
            for part in content
            if isinstance(part, (str, dict))
        )
    return str(content or "")


def remote_details(messages: object) -> dict[str, ToolDetail]:
    """The tool calls in an async agent's thread, with their arguments and output."""
    details: dict[str, ToolDetail] = {}
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        if message.get("type") == "ai":
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict):
                    args = call.get("args")
                    record_detail(
                        details,
                        "tool",
                        str(call.get("id") or ""),
                        name=str(call.get("name") or "tool"),
                        args=args if isinstance(args, dict) else None,
                    )
        elif message.get("type") == "tool":
            failed = str(message.get("status") or "success") != "success"
            record_detail(
                details,
                "error" if failed else "result",
                str(message.get("tool_call_id") or ""),
                output=_message_text(message),
            )
    return details


def remote_preview(messages: object) -> list[PreviewEntry]:
    """Preview entries from an async agent's thread messages.

    They arrive from the server as plain dicts, and only as whole messages, so
    this is rebuilt from the full list on every poll rather than appended to.
    """
    from novacode_cli.ui.ui_elements import format_tool_display, format_tool_result_preview

    entries: list[PreviewEntry] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        content = _message_text(message)
        kind = message.get("type")
        if kind == "human":
            entries.append(("result", f"task: {content}", ""))
        elif kind == "ai":
            if content.strip():
                entries.append(("text", content, ""))
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict):
                    name = str(call.get("name") or "tool")
                    args = call.get("args")
                    entries.append(
                        (
                            "tool",
                            format_tool_display(name, args if isinstance(args, dict) else {}),
                            str(call.get("id") or ""),
                        )
                    )
        elif kind == "tool":
            status = str(message.get("status") or "success")
            line = format_tool_result_preview(str(message.get("name") or ""), content, status) or ""
            # Kept even when it has no summary (file tools): it is what marks
            # the call beside it as finished.
            failed = status != "success" or line.startswith("✗")
            entries.append(
                ("error" if failed else "result", line, str(message.get("tool_call_id") or ""))
            )
    return entries[-MAX_PREVIEW_ENTRIES:]


def _ordered_phases(tasks: list[SubagentTask], phase_order: list[str] | None) -> list[str]:
    """Phase ids in the order they first appeared, or the caller's order."""
    if phase_order is not None:
        return [phase_id for phase_id in phase_order if phase_id][:MAX_PHASES]
    # dict.fromkeys, not a set: the order a fan-out's phases arrived in is the
    # order the user watched them start.
    return list(dict.fromkeys(task.phase_id for task in tasks if task.phase_id))[:MAX_PHASES]


def _pad(text: Text | None, width: int) -> Text:
    """Exactly *width* cells: padded, or ellipsised if the text overruns."""
    if text is None:
        return Text(" " * width)
    plain = text.plain
    if len(plain) == width:
        return text
    if len(plain) < width:
        padded = Text()
        padded.append_text(text)
        padded.append(" " * (width - len(plain)))
        return padded
    clipped = Text()
    clipped.append_text(text)
    clipped.truncate(width - 1, overflow="ellipsis")
    return clipped


def _has_kind_prefix(name: str) -> bool:
    """Whether a label already opens with its own ``kind:`` prefix."""
    return name.split(maxsplit=1)[0].endswith(":")


def _fit(text: str, width: int) -> str:
    """Pad or ellipsise to exactly *width* cells (single-line)."""
    flat = " ".join(str(text).split())
    if len(flat) <= width:
        return flat.ljust(width)
    if width <= 1:
        return "…"[:width]
    return flat[: width - 1] + "…"
