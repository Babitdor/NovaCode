"""NovaConnect's transcript: typed items folded from Nova's UI events.

The chat bridges render a turn as markdown (``remote.status``); the phone app
renders it natively, so it gets the structure instead. ``remote.status.feed``
hands every UI event of a turn to the bridge's ``edit_fn.events`` sink, which
lands here.

Items are dicts with a string ``id`` (creation order), a ``kind`` and a
``rev``. Every change bumps ``rev``, so a phone asks for "everything after
rev N" and gets only what changed: a growing reply, a tool that finished, a
subagent's status. ``kind`` is one of ``user``, ``assistant``, ``thinking``,
``tool``, ``todos``, ``subagent``, ``team``, ``image``, ``question``,
``notice`` or ``error``.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

MAX_ITEMS = 600
TEXT = 16_000  # one message
OUTPUT = 4_000  # a tool's output as shown; read_item has the rest
FULL = 200_000  # the rest
INPUT = 2_000
THINKING = 6_000  # the tail of a long reasoning trace
DIFF = 12_000
PAGE_ITEMS = 40
PAGE_BYTES = 90_000  # sealed, base64 and JSON on top must stay under the relay's 256 KiB
_OPTION = re.compile(r"^\s*(\d+)\.\s+(.+?)\s*$")


def _json(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def parse_question(text: str) -> tuple[str, list[str]]:
    """Split the TUI's remote question into its prompt and numbered options."""
    head, sep, rest = text.partition("**Options:**")
    if not sep:
        return text.strip(), []
    options = []
    for line in rest.splitlines():
        match = _OPTION.match(line)
        if match:
            options.append(match.group(2))
    return head.strip(), options


class Feed:
    """One session's transcript, as the phone sees it."""

    def __init__(self, sid: str, task_id: str, title: str, tid: int | None = None) -> None:
        self.sid, self.task_id, self.title, self.tid = sid, task_id, title, tid
        self.group = ""  # the folder it works in, when not its process's own
        self.items: list[dict] = []
        self.rev = 0
        #: The rev of the last /clear: a phone that read before it starts its chat over.
        self.cleared = 0
        self.running = False
        self.started: float | None = None  # wall clock when the current turn began
        #: This turn's prose and tools arrive as UI events, so the markdown copies
        #: the chat bridges send (status line, answer stream, diff posts) are skipped.
        self.events_seen = False
        self.full: dict[str, str] = {}  # tool item id -> its whole output
        self.on_change: Callable[[], None] | None = None
        self._next = 0
        self._calls: dict[str, dict] = {}
        self._subagents: dict[str, dict] = {}
        self._live: dict | None = None  # the assistant segment streaming now
        self._sealed: dict | None = None  # the last segment closed by a tool call
        self._thinking: dict | None = None
        self._todos: dict | None = None
        self._answer: dict | None = None  # the answer stream's item, when events are absent

    # -- items ------------------------------------------------------------------

    def _touch(self, item: dict) -> None:
        self.rev += 1
        item["rev"] = self.rev
        if self.on_change is not None:
            self.on_change()

    def add(self, kind: str, **fields: object) -> dict:
        self._next += 1
        item = {"id": str(self._next), "kind": kind, **fields}
        self.items.append(item)
        if len(self.items) > MAX_ITEMS:
            for old in self.items[:-MAX_ITEMS]:
                self.full.pop(old["id"], None)
            del self.items[:-MAX_ITEMS]
        self._touch(item)
        return item

    def update(self, item: dict, **fields: object) -> None:
        item.update(fields)
        self._touch(item)

    def remove(self, item: dict) -> None:
        for key in [k for k in item if k not in ("id", "kind", "rev")]:
            del item[key]
        item["deleted"] = True
        self._touch(item)

    def clear(self) -> None:
        """Drop the whole transcript, as /clear does to the chat."""
        self.items.clear()
        self.full.clear()
        self._calls.clear()
        self._subagents.clear()
        self._live = self._sealed = self._thinking = self._todos = self._answer = None
        self.rev += 1
        self.cleared = self.rev
        if self.on_change is not None:
            self.on_change()

    def find(self, item_id: str) -> dict | None:
        return next((item for item in self.items if item["id"] == item_id), None)

    def page(self, since: int) -> tuple[list[dict], int, bool]:
        """Items changed after ``since``, oldest change first, within one frame."""
        changed = sorted((i for i in self.items if i.get("rev", 0) > since), key=lambda i: i["rev"])
        out: list[dict] = []
        size = 0
        for item in changed:
            size += len(_json(item))
            if out and (len(out) >= PAGE_ITEMS or size > PAGE_BYTES):
                return out, out[-1]["rev"], True
            out.append(item)
        return out, (out[-1]["rev"] if out else since), False

    def visible(self) -> int:
        return sum(1 for item in self.items if not item.get("deleted"))

    # -- turns ------------------------------------------------------------------

    def begin_turn(self) -> None:
        self.running = True
        self.started = time.time()
        self.events_seen = False
        self._live = self._sealed = self._thinking = self._todos = self._answer = None
        self._touch_state()

    def end_turn(self) -> None:
        if self._live is not None:
            self.update(self._live, streaming=False)
        self._live = None
        self._end_thinking()
        for item in self._calls.values():
            if item.get("running"):
                self.update(item, running=False)
        self._calls.clear()
        if self.running:
            self.running = False
            self.started = None
            self._touch_state()

    def _touch_state(self) -> None:
        # Running state is not an item; a bump still tells phones to look again.
        self.rev += 1
        if self.on_change is not None:
            self.on_change()

    def _end_thinking(self) -> None:
        if self._thinking is not None and self._thinking.get("active"):
            self.update(self._thinking, active=False)
        self._thinking = None

    def _seal(self) -> None:
        if self._live is not None:
            self.update(self._live, streaming=False)
            self._sealed = self._live
        self._live = None

    # -- the markdown channel (used only when no UI events arrive) -----------------

    def answer_text(self, text: str, *, final: bool) -> None:
        if self.events_seen:
            if final:
                self.end_turn()
            return
        if text.strip():
            if self._answer is None:
                self._answer = self.add(
                    "assistant", text=text[:TEXT], author="Nova", streaming=not final
                )
            else:
                self.update(self._answer, text=text[:TEXT], streaming=not final)
        if final:
            self._answer = None
            self.end_turn()

    # -- UI events ----------------------------------------------------------------

    def event(self, e: object) -> None:  # noqa: C901, PLR0912 - one branch per event kind
        from novacode_cli import ui_events as ev

        if isinstance(e, ev.TextDelta):
            self.events_seen = True
            self._end_thinking()
            if self._live is None:
                self._live = self.add("assistant", text="", author="Nova", streaming=True)
            self.update(self._live, text=(self._live["text"] + e.text)[:TEXT])
        elif isinstance(e, ev.TextDiscard):
            if self._live is not None:
                self.remove(self._live)
            self._live = None
        elif isinstance(e, ev.AssistantMessage):
            if e.is_subagent or not (e.text or "").strip():
                return
            self.events_seen = True
            self._end_thinking()
            author = e.agent_name or "Nova"
            target = self._live
            if (
                target is None
                and self._sealed is not None
                and e.text.startswith(self._sealed.get("text", "")[:40])
            ):
                target = self._sealed  # committed after the tool call that sealed it
            if target is not None:
                self.update(target, text=e.text[:TEXT], author=author, streaming=False)
            else:
                self.add("assistant", text=e.text[:TEXT], author=author, streaming=False)
            self._live = self._sealed = None
        elif isinstance(e, ev.ReasoningDelta):
            self.events_seen = True
            if self._thinking is None:
                self._thinking = self.add("thinking", text="", active=True)
            self.update(self._thinking, text=(self._thinking["text"] + e.text)[-THINKING:])
        elif isinstance(e, ev.ToolCall):
            if not e.is_main_agent:
                return
            self.events_seen = True
            self._seal()
            self._end_thinking()
            item = self.add(
                "tool",
                name=e.name,
                label=e.display_str or e.name,
                input=_json(e.args)[:INPUT] if e.args else "",
                running=True,
                ok=None,
                started=time.time(),
            )
            if e.call_id:
                self._calls[e.call_id] = item
        elif isinstance(e, ev.ToolResult):
            if e.parent_tool_use_id:
                return  # a subagent's own tool: its subagent row shows progress
            item = self._calls.pop(e.call_id, None) if e.call_id else None
            if item is None:
                return
            output = e.full_output or e.preview or ""
            if len(output) > OUTPUT:
                self.full[item["id"]] = output[:FULL]
            self.update(
                item,
                running=False,
                ok=not e.is_error,
                output=output[:OUTPUT],
                truncated=len(output) > OUTPUT,
                duration=round(time.time() - item.get("started", time.time()), 1),
            )
        elif isinstance(e, ev.FileOp):
            self._file_op(e)
        elif isinstance(e, ev.TodoUpdate):
            todos = [
                {
                    "content": str(t.get("content", ""))[:300],
                    "status": str(t.get("status", "pending")),
                }
                for t in (e.todos or [])
                if isinstance(t, dict)
            ][:30]
            if self._todos is None:
                self._todos = self.add("todos", todos=todos)
            else:
                self.update(self._todos, todos=todos)
        elif isinstance(e, ev.SubagentTask):
            item = self._subagents.get(e.task_id)
            fields = {
                "agent": e.subagent_type or "subagent",
                "label": (e.label or e.description)[:300],
                "status": e.status,
                "duration": round(e.duration_ms / 1000, 1) if e.duration_ms else None,
                "error": e.error[:500] if e.error else "",
                "model": e.model,
            }
            if item is None:
                self._seal()
                self._subagents[e.task_id] = self.add("subagent", preview="", **fields)
            else:
                self.update(item, **fields)
        elif isinstance(e, ev.SubagentPreview):
            item = self._subagents.get(e.task_id)
            if item is not None and e.text.strip() and e.kind in ("text", "tool", "status"):
                self.update(item, preview=e.text.strip()[:300])
        elif isinstance(e, ev.TeamNote):
            self._seal()
            self.add(
                "team", sender=e.sender, to=e.to, text=e.text[:TEXT], report=e.kind == "report"
            )
        elif isinstance(e, ev.ContextMessage) and e.event_type in (
            "nova_compaction_start",
            "nova_compaction_end",
            "nova_compaction_failed",
        ):
            self.add("notice", text=e.message or "Compacting context")
        elif isinstance(e, ev.ErrorOutput):
            self.add("error", text=e.text[:TEXT])

    def _file_op(self, e: object) -> None:
        rec = getattr(e, "record", None)
        errored = bool(getattr(rec, "error", None)) or getattr(rec, "status", "") == "error"
        # A file tool's own FileOp is its result; a nested one (a Code Mode
        # snippet's edit) only adds a diff to the call it happened inside.
        item = self._calls.pop(e.call_id, None) if e.call_id else None
        if item is not None:
            output = e.full_output or ""
            self.update(
                item,
                running=False,
                ok=not errored,
                output=output[:OUTPUT],
                truncated=len(output) > OUTPUT,
                duration=round(time.time() - item.get("started", time.time()), 1),
            )
            if len(output) > OUTPUT:
                self.full[item["id"]] = output[:FULL]
        elif getattr(e, "parent_call_id", None):
            item = self._calls.get(e.parent_call_id)
        diff = getattr(rec, "diff", None)
        if diff and not errored:
            metrics = getattr(rec, "metrics", None)
            patch = {
                "path": str(getattr(rec, "display_path", "") or "file"),
                "diff": diff[:DIFF],
                "added": getattr(metrics, "lines_added", 0) or 0,
                "removed": getattr(metrics, "lines_removed", 0) or 0,
            }
            if item is not None:
                self.update(item, **patch)
            else:
                self.add(
                    "tool",
                    name="edit",
                    label=f"edit {patch['path']}",
                    running=False,
                    ok=True,
                    **patch,
                )
