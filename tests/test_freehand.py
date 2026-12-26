"""Freehand: one bash tool, the model's own editable context, and a meter."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from novacode_cli.agents.freehand import BASH_SCHEMA, FreehandMiddleware
from tests.test_tui_app import _disable_live_update_checks  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path


class _Model(GenericFakeChatModel):
    def bind_tools(self, *args, **kwargs):
        return self


class _Recorder(AgentMiddleware):
    """Sits inside Freehand and keeps every request the model is sent."""

    def __init__(self) -> None:
        super().__init__()
        self.requests = []

    async def awrap_model_call(self, request, handler):
        self.requests.append(request)
        return await handler(request)


def _call(command: str, call_id: str, **args) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"id": call_id, "name": "bash", "args": {"command": command, **args}}],
    )


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script, *, enabled=True):
    transcript = tmp_path / "transcript.json"
    monkeypatch.setattr("novacode_cli.config.nova_config.live_freehand_enabled", lambda: enabled)
    monkeypatch.setattr("novacode_cli.agents.freehand.transcript_path", lambda _thread: transcript)
    seen: list[tuple[str, int | None]] = []

    @tool("bash")
    def bash(command: str, timeout_s: int | None = None) -> str:
        """Run a command."""
        seen.append((command, timeout_s))
        if command == "prune":
            entries = json.loads(transcript.read_text(encoding="utf-8"))
            entries[2]["content"] = "(pruned)"
            transcript.write_text(json.dumps(entries), encoding="utf-8")
        if command == "break":
            transcript.write_text('[{"role": "tool", "tool_call_id": "nope", "content": "x"}]')
        return "BIG OUTPUT " * 50 if command == "big" else "ok"

    recorder = _Recorder()
    agent = create_agent(
        _Model(messages=iter(script)),
        tools=[bash],
        middleware=[FreehandMiddleware(str(tmp_path)), recorder],
    )
    return agent, recorder, seen, transcript


async def test_model_prunes_its_own_context_through_the_transcript(tmp_path, monkeypatch):
    script = [_call("big", "c1"), _call("prune", "c2", timeout_s=600), AIMessage(content="done")]
    agent, recorder, seen, transcript = _run(tmp_path, monkeypatch, script)

    state = await agent.ainvoke(
        {"messages": [HumanMessage("go", id="h1")]}, {"configurable": {"thread_id": "t1"}}
    )

    first = recorder.requests[0]
    assert first.system_message.content.startswith("You are a coding agent.")
    assert transcript.as_posix() in first.system_message.content
    assert first.tools == [BASH_SCHEMA]
    # The model chooses each wait; an unset one gets the documented default.
    assert seen == [("big", 120), ("prune", 600)]
    # The edit made during turn 2 is what turn 3 is sent, and what is kept.
    third = [m.content for m in recorder.requests[2].messages]
    assert third[2] == "(pruned)"
    assert not any("BIG OUTPUT" in str(c) for c in third)
    assert state["messages"][0].id == "h1"  # untouched messages keep their identity
    assert state["messages"][-1].content == "done"
    results = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert results[-1].content.startswith("ok\n[harness] turn 2 | context ")
    assert "min elapsed" in results[-1].content
    assert json.loads(transcript.read_text(encoding="utf-8"))[2]["content"] == "(pruned)"


async def test_malformed_edit_is_reverted_with_feedback(tmp_path, monkeypatch):
    script = [_call("break", "c1"), AIMessage(content="done")]
    agent, recorder, _seen, _transcript = _run(tmp_path, monkeypatch, script)

    await agent.ainvoke({"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "t1"}})

    sent = recorder.requests[1].messages
    assert [type(m) for m in sent] == [HumanMessage, AIMessage, ToolMessage]
    assert "transcript.json edit rejected" in sent[-1].content
    assert "has no matching call" in sent[-1].content


async def test_edit_the_api_rejects_is_restored(tmp_path, monkeypatch):
    class _Refuses(AgentMiddleware):
        """Stands in for an API that refuses one kind of edited context."""

        async def awrap_model_call(self, request, handler):
            if any("POISON" in str(m.content) for m in request.messages):
                err = RuntimeError("invalid image data")
                err.status_code = 400
                raise err
            return await handler(request)

    script = [_call("poison", "c1"), AIMessage(content="done")]
    agent, recorder, _seen, transcript = _run(tmp_path, monkeypatch, script)
    agent = create_agent(
        _Model(messages=iter(script)),
        tools=[agent_tool(transcript)],
        middleware=[FreehandMiddleware(str(tmp_path)), _Refuses(), recorder],
    )

    state = await agent.ainvoke(
        {"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "t1"}}
    )

    sent = recorder.requests[-1].messages
    assert "POISON" not in str([m.content for m in sent])
    assert "API rejected your edited transcript.json" in sent[-1].content
    assert state["messages"][-1].content == "done"
    assert "POISON" not in str([m.content for m in state["messages"]])
    assert "POISON" not in transcript.read_text(encoding="utf-8")


def agent_tool(transcript):
    @tool("bash")
    def bash(command: str, timeout_s: int | None = None) -> str:
        """Run a command."""
        if command == "poison":
            entries = json.loads(transcript.read_text(encoding="utf-8"))
            entries[0]["content"] = "POISON"
            transcript.write_text(json.dumps(entries), encoding="utf-8")
        return "ok"

    return bash


def test_meter_shows_the_window_and_hides_an_unknown_cost():
    from novacode_cli.agents.freehand import _Meter

    meter = _Meter(turn=2, context=12345, tokens_in=20000, cached=500, tokens_out=300, cost=None)
    line = meter.line(200000)
    assert "context 12,345 / 200,000 tokens" in line
    assert "$" not in line
    assert "context 12,345 tokens" in meter.line(0)
    meter.cost = 1.5
    assert "out 300 | $1.50 |" in meter.line(0)


async def test_off_leaves_the_request_alone(tmp_path, monkeypatch):
    agent, recorder, seen, transcript = _run(
        tmp_path, monkeypatch, [_call("big", "c1"), AIMessage(content="done")], enabled=False
    )

    await agent.ainvoke({"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "t1"}})

    assert recorder.requests[0].tools != [BASH_SCHEMA]
    assert seen == [("big", None)]
    assert not transcript.exists()
    assert "[harness]" not in recorder.requests[1].messages[-1].content


async def test_shell_bash_tool_runs_under_the_requested_timeout(tmp_path):
    from novacode_cli.shell.middleware import MAX_TIMEOUT_S, ShellMiddleware

    shell = ShellMiddleware(workspace_root=str(tmp_path))
    bash = next(t for t in shell.tools if t.name == "bash")
    assert "timeout_s" in bash.tool_call_schema.model_json_schema()["properties"]
    assert shell._timed(None) is shell
    assert shell._timed(900)._timeout == 900
    assert shell._timed(10**9)._timeout == MAX_TIMEOUT_S
    assert shell._timeout == 120  # the shared shell keeps its own default


@pytest.mark.timeout(60)
@pytest.mark.parametrize("size", [(100, 30), (80, 30), (45, 25)])
async def test_composer_toggle_persists(size: tuple[int, int], monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import Mock

    from textual.widgets import Button

    from novacode_cli.config.nova_config import NovaConfig
    from tests.test_tui_home_preferences import _app

    app = _app()
    monkeypatch.setattr(type(app), "_sample_home_system", Mock())
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        button = app.query_one("#freehand-toggle", Button)
        assert not button.has_class("enabled")
        assert button.region.height == 1
        assert button.region.right <= size[0]
        assert await pilot.click(button)
        await pilot.pause()
        assert NovaConfig().get_freehand_enabled()
        assert button.has_class("enabled")
        assert app.query_one("#prompt").has_focus
        from novacode_cli.tui.app import FREEHAND_EXCLUSIVE

        others = [app.query_one(toggle, Button) for toggle in FREEHAND_EXCLUSIVE]
        assert all(other.disabled for other in others)
        plan = app.query_one("#plan-toggle", Button)
        await pilot.click(plan)
        await pilot.pause()
        assert not app.session_state.plan_mode_enabled
        await app._run_slash("/plan")
        await pilot.pause()
        assert not app.session_state.plan_mode_enabled
        for _ in range(3):  # shift+tab skips plan mode
            await app.action_cycle_edit_mode()
            assert not app.session_state.plan_mode_enabled
        assert await pilot.click(button)
        await pilot.pause()
        assert not NovaConfig().get_freehand_enabled()
        assert not any(other.disabled for other in others)


def test_trim_is_a_last_resort_that_keeps_the_task_and_pairs(tmp_path):
    from novacode_cli.agents.freehand import _check_tool_pairs, _trim

    big = "x " * 4_000
    messages = [HumanMessage("the task", id="h0")]
    for i in range(10):
        messages += [_call("cat big", f"c{i}"), ToolMessage(big, tool_call_id=f"c{i}")]
    assert _trim(messages, 1_000_000, tmp_path) is None  # fits: the model's job
    trimmed = _trim(messages, 20_000, tmp_path, lambda removed: f"SUMMARY of {len(removed)}")
    assert trimmed is not None
    assert trimmed[0].id == "h0"
    assert "SUMMARY of " in trimmed[1].content
    assert "saved in full" in trimmed[1].content
    assert len(trimmed) < len(messages)
    _check_tool_pairs(trimmed)
    saved = json.loads(next(tmp_path.glob("trimmed-*.json")).read_text(encoding="utf-8"))
    assert len(saved) == len(messages) - len(trimmed) + 1


def test_trim_falls_back_to_a_record_of_what_ran_when_summarizing_fails(tmp_path):
    from novacode_cli.agents.freehand import _trim

    messages = [HumanMessage("the task", id="h0")]
    for i in range(10):
        messages += [_call(f"cat big{i}", f"c{i}"), ToolMessage("x " * 4_000, tool_call_id=f"c{i}")]

    def broken(_removed):
        raise TimeoutError

    for summarize in (broken, None):
        trimmed = _trim(messages, 20_000, tmp_path, summarize)
        assert trimmed is not None
        assert "mechanical record" in trimmed[1].content
        assert "cat big" in trimmed[1].content


async def test_model_summarizes_what_the_window_edge_cuts(tmp_path, monkeypatch):
    """The async path summarizes on the running loop, with the model last used."""
    seen = []

    async def fake(_model, messages, **kwargs):
        seen.append(len(messages))
        return "SUMMARY"

    monkeypatch.setattr("novacode_cli.compaction.summarize_conversation", fake)
    monkeypatch.setattr("novacode_cli.config.nova_config.live_freehand_enabled", lambda: True)
    monkeypatch.setattr(
        "novacode_cli.agents.freehand.transcript_path", lambda _t: tmp_path / "transcript.json"
    )
    middleware = FreehandMiddleware(str(tmp_path), context_window=20_000)

    class _M:
        def with_config(self, **_kw):
            return self

    middleware._models["default"] = _M()
    messages = [HumanMessage("the task", id="h0")]
    for i in range(10):
        messages += [_call("cat", f"c{i}"), ToolMessage("x " * 4_000, tool_call_id=f"c{i}")]
    update = await middleware.abefore_model({"messages": messages}, None)

    assert seen
    assert "SUMMARY" in update["messages"][2].content


async def test_the_summary_gets_time_for_what_was_cut(tmp_path, monkeypatch):
    """Not a flat minute: the cap grows with the messages the window edge trimmed."""
    from novacode_cli.compaction import SUMMARY_TIMEOUT_SECONDS, summary_timeout

    asked = []

    async def fake(_model, _messages, **_kwargs):
        return "SUMMARY"

    def timeout(tokens):
        asked.append(tokens)
        return 5.0

    monkeypatch.setattr("novacode_cli.compaction.summarize_conversation", fake)
    monkeypatch.setattr("novacode_cli.compaction.summary_timeout", timeout)
    middleware = FreehandMiddleware(str(tmp_path), context_window=20_000)

    class _M:
        def with_config(self, **_kw):
            return self

    middleware._models["t"] = _M()
    removed = [ToolMessage("x " * 4_000, tool_call_id=f"c{i}") for i in range(10)]
    assert await middleware._summarize("t", removed) == "SUMMARY"
    assert asked
    assert asked[0] > 10_000, "it reads ~40k characters of trimmed output"
    assert summary_timeout(asked[0]) > SUMMARY_TIMEOUT_SECONDS


async def test_harness_nudges_are_not_sent(tmp_path, monkeypatch):
    agent, recorder, _seen, _transcript = _run(tmp_path, monkeypatch, [AIMessage(content="done")])
    hint = HumanMessage("Internal context: skills that may apply. load with skills_load")

    await agent.ainvoke(
        {"messages": [HumanMessage("go"), hint]}, {"configurable": {"thread_id": "t1"}}
    )

    assert [m.content for m in recorder.requests[0].messages] == ["go"]


def test_done_and_verify_gates_stand_aside(monkeypatch):
    from novacode_cli.agents.task_discipline import TaskDisciplineMiddleware

    state = {
        "messages": [HumanMessage("go"), AIMessage(content="finished")],
        "todos": [{"content": "ship it", "status": "in_progress"}],
    }
    gate = TaskDisciplineMiddleware()
    monkeypatch.setattr("novacode_cli.config.nova_config.live_freehand_enabled", lambda: False)
    assert gate.after_model(state, None)["jump_to"] == "model"
    monkeypatch.setattr("novacode_cli.config.nova_config.live_freehand_enabled", lambda: True)
    assert gate.after_model(state, None) is None


def test_freehand_has_the_last_word_on_prompt_and_tools(tmp_path, monkeypatch):
    """Freehand sits inside every middleware that adds prompt text or tools.

    Outside the skills middleware, the skills listing was appended after its
    prompt, and the model went looking for /project-skills-1/... paths.
    """
    from unittest.mock import Mock

    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from novacode_cli.agents import core_agent
    from novacode_cli.agents.arg_repair import ToolArgRepairMiddleware
    from novacode_cli.agents.caveman import CavemanMiddleware
    from novacode_cli.agents.strict_tools import StrictToolMiddleware
    from novacode_cli.mcp.config import MCPConfig
    from novacode_cli.skills.refreshing_middleware import RefreshingSkillsMiddleware

    monkeypatch.setattr(MCPConfig, "load", lambda _self: {})
    monkeypatch.setattr(core_agent.settings, "project_root", tmp_path)
    monkeypatch.setattr(
        core_agent, "_build_skill_sources", lambda: ([], tmp_path, tmp_path, [], [])
    )
    monkeypatch.setattr(
        core_agent, "_build_middleware_stack", lambda **_kw: [FreehandMiddleware(str(tmp_path))]
    )
    monkeypatch.setattr(core_agent, "_build_subagent_roster", lambda **_kw: [])
    monkeypatch.setattr("novacode_cli.context.ContextManager.window_size", lambda _self: 32768)
    monkeypatch.setattr("novacode_cli.plugins.loader.discover_enabled_plugins", list)
    monkeypatch.setattr("novacode_cli.agents.invocation.definition_signature", lambda: "test")
    build = Mock(wraps=core_agent.create_deep_agent)
    monkeypatch.setattr(core_agent, "create_deep_agent", build)
    core_agent.create_agent_with_config(
        FakeListChatModel(responses=["unused"]),
        "freehand-order",
        [],
        system_prompt="Offline",
        workspace_root=str(tmp_path),
    )
    stack = build.call_args.kwargs["middleware"]

    def at(kind: type) -> int:
        return next(i for i, m in enumerate(stack) if isinstance(m, kind))

    freehand = at(FreehandMiddleware)
    assert at(RefreshingSkillsMiddleware) < freehand
    assert at(CavemanMiddleware) < freehand
    assert freehand < at(ToolArgRepairMiddleware) < at(StrictToolMiddleware)
