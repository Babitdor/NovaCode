"""Output formatting for headless (non-interactive) Nova runs.

Headless mode is another renderer of the UI-agnostic agent event stream (see
:mod:`novacode_cli.ui_events`), alongside the Textual TUI (and the console
renderer ``execute_task``, which the remote bridges and several command
handlers use). Where those render to a live terminal, this writes
machine-consumable output to **stdout** in one of three formats:

- ``text``        — only the final assistant answer (good for piping).
- ``json``        — a single result object emitted at the end.
- ``stream-json`` — newline-delimited JSON (NDJSON): an ``init`` line, one line
  per agent event, then a final ``result`` line.

The ``stream-json`` payloads are *Nova-event-shaped* (documented below), not
byte-identical to the Anthropic API message format — Nova's events are not raw
API messages.
"""

from __future__ import annotations

import json
import errno
import os
import stat
import sys
from typing import Any, TextIO

from novacode_cli import ui_events as ev

VALID_FORMATS = ("text", "json", "stream-json")


class HeadlessOutput:
    """Render headless agent events to a stream in the chosen format."""

    def __init__(
        self,
        fmt: str,
        session_id: str,
        model_name: str | None,
        stream: TextIO | None = None,
        fd: int | None = None,
        include_partial_messages: bool = False,
    ) -> None:
        """Build a formatter for ``fmt``.

        Output goes to a raw file descriptor ``fd`` (via ``os.write``) when
        given — this is how the runner targets a dup of fd 1 that survives a
        stdio MCP server closing the Python-level ``sys.stdout`` object. When no
        ``fd`` is given (e.g. tests), it falls back to ``stream`` / stdout.
        """
        if fmt not in VALID_FORMATS:
            msg = f"Unknown output format: {fmt!r} (expected one of {VALID_FORMATS})"
            raise ValueError(msg)
        self.fmt = fmt
        self.session_id = session_id
        self.model_name = model_name
        self._fd = fd
        self.include_partial_messages = include_partial_messages
        # Resolve the stream *now* (not at class-def time) so tests can swap it.
        self._stream = stream if stream is not None else sys.stdout

    # -- low-level helpers ------------------------------------------------
    def _write(self, text: str) -> None:
        """Write raw text to the fd (preferred) or the stream."""
        if self._fd is not None:
            pending = memoryview(text.encode("utf-8", errors="replace"))
            while pending:
                try:
                    written = os.write(self._fd, pending)
                except InterruptedError:
                    continue
                except OSError as error:
                    # The Windows CRT reports EINVAL, rather than EPIPE, when
                    # a pipe's reader closes. Restrict translation to pipe fds.
                    if os.name == "nt" and error.errno == errno.EINVAL:
                        try:
                            pipe = stat.S_ISFIFO(os.fstat(self._fd).st_mode)
                        except OSError:
                            pipe = False
                        if pipe:
                            raise BrokenPipeError(errno.EPIPE, "Output pipe closed") from error
                    raise
                if written <= 0:
                    raise OSError("Headless output made no progress")
                pending = pending[written:]
            return
        self._stream.write(text)
        self._stream.flush()

    def _writeln(self, obj: Any) -> None:
        """Write one NDJSON line."""
        self._write(json.dumps({"schema_version": 1, **obj}, ensure_ascii=False) + "\n")

    # -- lifecycle --------------------------------------------------------
    def init(
        self,
        *,
        tools: list[str] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        mcp_server_errors: list[dict[str, Any]] | None = None,
    ) -> None:
        """Emit the stream-json init line (no-op for text/json).

        ``tools``/``mcp_servers``/``mcp_server_errors`` are additive,
        Claude-Code-style metadata: a CI gate fails when ``mcp_server_errors``
        is non-empty instead of silently running without a server.
        """
        if self.fmt == "stream-json":
            payload: dict[str, Any] = {
                "type": "system",
                "subtype": "init",
                "session_id": self.session_id,
                "model": self.model_name,
            }
            if tools:
                payload["tools"] = tools
            if mcp_servers:
                payload["mcp_servers"] = mcp_servers
            if mcp_server_errors:
                payload["mcp_server_errors"] = mcp_server_errors
            self._writeln(payload)

    def handle_event(self, event: Any) -> None:
        """Render a single agent event (stream-json only; others accumulate).

        For ``text`` and ``json`` modes nothing is emitted per-event — the
        final answer is assembled by the runner and emitted via :meth:`result`.
        """
        if self.fmt != "stream-json":
            return
        if self.include_partial_messages and isinstance(event, ev.TextDelta):
            self._writeln({"type": "text_delta", "text": event.text})
            return
        if self.include_partial_messages and isinstance(event, ev.TextDiscard):
            self._writeln({"type": "text_discard"})
            return
        line = self._map_event(event)
        if line is not None:
            self._writeln(line)

    def result(
        self,
        *,
        subtype: str,
        is_error: bool,
        result_text: str,
        num_turns: int,
        duration_ms: int,
        usage: dict[str, int],
        exit_code: int = 0,
        command: str | None = None,
        tool_call_count: int | None = None,
        structured_output: Any | None = None,
        total_cost_usd: float | None = None,
    ) -> None:
        """Emit the terminal result in the active format.

        Additive third-party fields: ``command`` (the slash command behind a
        ``command`` result), ``tool_call_count`` (main-agent tool calls
        observed), ``structured_output`` (present only when the final answer
        validated against ``--output-schema``) and ``total_cost_usd`` (a
        client-side estimate; omitted when the model's price is unknown).
        """
        if self.fmt == "text":
            # Only the final answer goes to stdout. Errors still print their
            # message so a piped consumer sees *something*.
            text = result_text or ""
            if not text and is_error:
                text = f"[{subtype}]"
            if text:
                self._write(text.rstrip("\n") + "\n")
            return

        payload = {
            "type": "result",
            "subtype": subtype,
            "is_error": is_error,
            "result": result_text,
            "session_id": self.session_id,
            "num_turns": num_turns,
            "duration_ms": duration_ms,
            "usage": usage,
            "exit_code": exit_code,
        }
        if command is not None:
            payload["command"] = command
        if tool_call_count is not None:
            payload["tool_call_count"] = tool_call_count
        if structured_output is not None:
            payload["structured_output"] = structured_output
        if total_cost_usd is not None:
            payload["total_cost_usd"] = total_cost_usd
        self._writeln(payload)

    # -- event mapping ----------------------------------------------------
    @staticmethod
    def _map_event(event: Any) -> dict[str, Any] | None:  # noqa: PLR0911 — event dispatch
        """Map a ui_event to an NDJSON dict, or None to skip it.

        Streaming deltas and spinner/status noise are intentionally dropped;
        only committed, meaningful events are surfaced.
        """
        if isinstance(event, ev.AssistantMessage):
            return {
                "type": "assistant",
                "subtype": "text",
                "text": event.text,
                "agent": event.agent_name,
                "is_subagent": event.is_subagent,
            }
        if isinstance(event, ev.ToolCall):
            line = {
                "type": "tool_use",
                "name": event.name,
                "input": event.args,
                "id": event.call_id,
                "display": event.display_str,
            }
            if event.parent_tool_use_id:
                line["parent_tool_use_id"] = event.parent_tool_use_id
            return line
        if isinstance(event, ev.ToolResult):
            line = {
                "type": "tool_result",
                "tool_use_id": event.call_id,
                "is_error": event.is_error,
                "content": event.full_output or event.preview,
            }
            if event.parent_tool_use_id:
                line["parent_tool_use_id"] = event.parent_tool_use_id
            return line
        if isinstance(event, ev.SubagentTask):
            line = {
                "type": "subagent_task",
                "task_id": event.task_id,
                "status": event.status,
                "subagent_type": event.subagent_type,
                "label": event.label,
                "description": event.description,
            }
            if event.phase_id:
                line["phase_id"] = event.phase_id
            if event.phase_kind:
                line["phase_kind"] = event.phase_kind
            if event.model:
                line["model"] = event.model
            if event.error:
                line["error"] = event.error
            if event.duration_ms is not None:
                line["duration_ms"] = event.duration_ms
            return line
        if isinstance(event, ev.TeamNote):
            return {
                "type": "team_note",
                "from": event.sender,
                "to": event.to,
                "kind": event.kind,
                "text": event.text,
            }
        if isinstance(event, ev.SubagentPreview):
            line = {
                "type": "subagent_preview",
                "task_id": event.task_id,
                "kind": event.kind,
                "text": event.text,
            }
            if event.call_id:
                line["call_id"] = event.call_id
            return line
        if isinstance(event, ev.SubagentActivity):
            line = {
                "type": "subagent_activity",
                "kind": event.kind,
                "subagent_type": event.subagent_type,
                "message": event.message,
            }
            if event.detail:
                line["detail"] = event.detail
            if event.call_id:
                line["call_id"] = event.call_id
            return line
        if isinstance(event, ev.SubagentCompaction):
            return {
                "type": "subagent_compaction",
                "task_id": event.task_id,
                "compacting": event.compacting,
            }
        if isinstance(event, ev.FileOp):
            record = event.record
            return {
                "type": "file_op",
                "operation": getattr(record, "operation", None) or getattr(record, "op", None),
                "path": str(getattr(record, "path", "") or getattr(record, "file_path", "")),
            }
        if isinstance(event, ev.TodoUpdate):
            return {"type": "todo", "todos": event.todos}
        if isinstance(event, ev.ErrorOutput):
            return {"type": "error_output", "text": event.text}
        if isinstance(event, ev.ContextMessage):
            return {
                "type": "system",
                "subtype": "context",
                "message": event.message,
                "event_type": event.event_type,
                **(
                    {"record_id": event.record_id, "data": event.data}
                    if event.record_id is not None
                    else {}
                ),
            }
        if isinstance(event, ev.Error):
            return {
                "type": "error",
                "message": event.message,
                "is_provider_notice": event.is_provider_notice,
            }
        # StatusUpdate / TextDelta / ReasoningDelta / TextDiscard / UsageUpdate /
        # SubagentActivity / CompactionNotice / Cancelled / Done — handled by the
        # runner or deliberately not surfaced as their own NDJSON line.
        return None
