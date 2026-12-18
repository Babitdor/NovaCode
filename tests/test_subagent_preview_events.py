"""A subagent's calls reach its preview with the data the main page draws a tool row from."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain_core.messages import ToolMessage

from novacode_cli import ui_events as ev
from novacode_cli.core.agent_loop import _handle_tool_call_chunk, _handle_tool_message
from novacode_cli.core.subagent_tasks import MAX_PREVIEW_OUTPUT
from novacode_cli.core.subagent_tracking import SubagentTracker
from novacode_cli.file_ops import FileOpTracker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _flush() -> list:
    return []  # No pending streamed text to flush before the call.


async def _collect(generator: AsyncIterator[Any]) -> list:
    return [event async for event in generator]


async def _run_call_and_result(output: str, *, status: str = "success") -> list:
    tracker, files = SubagentTracker(), FileOpTracker(assistant_id="t", backend=None)
    seen: dict[str, Any] = {"names": {}, "displayed": set(), "messages": set()}
    events = await _collect(
        _handle_tool_call_chunk(
            {"name": "grep", "args": {"pattern": "todo", "path": "src"}, "id": "c1", "index": 0},
            is_main_agent=False,
            namespace=("tools:sub",),
            subagent_type_for_ns="reviewer",
            tool_call_buffers={},
            displayed_tool_ids=seen["displayed"],
            tool_call_to_name=seen["names"],
            file_op_tracker=files,
            subagent_tracker=tracker,
            flush_text=_flush,
            preview_task_id="task-1",
        )
    )
    events += await _collect(
        _handle_tool_message(
            ToolMessage(content=output, tool_call_id="c1", name="grep", status=status),
            namespace=("tools:sub",),
            is_main_agent=False,
            is_subagent=True,
            tool_call_to_name=seen["names"],
            displayed_tool_ids=seen["displayed"],
            seen_message_ids=seen["messages"],
            file_op_tracker=files,
            subagent_tracker=tracker,
            agent_display_name="reviewer",
            flush_text=_flush,
            preview_task_id="task-1",
        )
    )
    return [event for event in events if isinstance(event, ev.SubagentPreview)]


async def test_a_call_carries_its_name_and_arguments_and_its_result_the_output():
    call, result = await _run_call_and_result("src/a.py:3: todo\nsrc/b.py:9: todo")
    assert (call.kind, call.name, call.call_id) == ("tool", "grep", "c1")
    assert call.args == {"pattern": "todo", "path": "src"}
    assert (result.kind, result.call_id) == ("result", "c1")
    assert result.output == "src/a.py:3: todo\nsrc/b.py:9: todo"


async def test_a_failed_result_is_marked_and_a_huge_output_is_cut():
    _, failed = await _run_call_and_result("Error: bad pattern", status="error")
    assert failed.kind == "error"
    assert failed.output == "Error: bad pattern"
    _, huge = await _run_call_and_result("x" * (MAX_PREVIEW_OUTPUT * 3))
    assert len(huge.output) < MAX_PREVIEW_OUTPUT + 100
    assert huge.output.endswith("[output cut for the preview]")
