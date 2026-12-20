"""Found tools run through a fixed ``call_tool`` and outlive compaction."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from novacode_cli.agents.tool_dispatch import CALL_TOOL, carried_tools, load_records, unwrap_call
from novacode_cli.agents.tool_search import ToolSearchMiddleware
from novacode_cli.mcp.middleware import MCPMiddleware
from novacode_cli.skills import retrieval
from tests.test_skills_runtime import RecordingModel
from tests.test_tool_search import _mcp
from tests.test_tool_search_safety import call as search


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retrieval, "_model", lambda: None)
    retrieval._index_cache.clear()


class Recorder(RecordingModel):
    """Also keeps the messages of every request."""

    seen: list = []

    def _generate(self, messages: list, *args: object, **kwargs: object):
        self.seen.append(messages)
        return super()._generate(messages, *args, **kwargs)


def _ask(name: object, arguments: object = None, call_id: str = "run") -> AIMessage:
    args = {"name": name} if arguments is None else {"name": name, "arguments": arguments}
    return AIMessage("", tool_calls=[{"name": CALL_TOOL, "id": call_id, "args": args}])


def _find(query: str) -> AIMessage:
    return AIMessage(
        "", tool_calls=[{"name": "search_tools", "id": "find", "args": {"query": query}}]
    )


def _run(*replies: AIMessage, tools: list, middleware: tuple = ()) -> tuple[Recorder, dict]:
    model = Recorder(responses=[*replies, AIMessage("Done")], bound=[], seen=[])
    graph = create_agent(model, tools=tools, middleware=[*middleware, ToolSearchMiddleware()])
    return model, graph.invoke({"messages": [HumanMessage("go")]})


def test_a_found_tool_runs_without_changing_the_tool_list() -> None:
    rare = _mcp("rare_operation", "A rarely used operation.")
    model, result = _run(_find("rare_operation"), _ask(rare.name, {"x": "hello"}), tools=[rare])
    assert model.bound[0] == model.bound[1] == model.bound[2]
    assert CALL_TOOL in model.bound[0] and rare.name not in model.bound[0]
    # State, and so approvals, history and the UI, records the real tool...
    issued = result["messages"][3].tool_calls[0]
    assert (issued["name"], issued["args"]) == (rare.name, {"x": "hello"})
    answer = next(m for m in result["messages"] if getattr(m, "tool_call_id", "") == "run")
    assert (answer.name, answer.content) == (rare.name, "hello")
    # ...while the model sees the call exactly as it made it.
    replayed = model.seen[2][-2].tool_calls[0]
    assert replayed["name"] == CALL_TOOL
    assert replayed["args"] == {"name": rare.name, "arguments": {"x": "hello"}}
    assert model.seen[2][-1].name == CALL_TOOL


def test_approval_is_asked_for_the_real_tool_and_a_refusal_stops_it() -> None:
    ran = []

    @tool
    def delete_everything(path: str) -> str:
        """Delete a directory."""
        ran.append(path)
        return "gone"

    model = Recorder(
        responses=[_ask("delete_everything", {"path": "/x"}), AIMessage("ok")], bound=[], seen=[]
    )
    graph = create_agent(
        model,
        tools=[delete_everything],
        middleware=[
            HumanInTheLoopMiddleware(interrupt_on={"delete_everything": True}),
            ToolSearchMiddleware(),
        ],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "approval"}}
    paused = graph.invoke({"messages": [HumanMessage("go")]}, config)
    request = paused["__interrupt__"][0].value["action_requests"][0]
    assert (request["name"], request["args"]) == ("delete_everything", {"path": "/x"})
    graph.invoke(Command(resume={"decisions": [{"type": "reject"}]}), config)
    assert ran == []


@pytest.mark.parametrize("through_call_tool", [True, False])
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_a_tool_connected_after_the_build_is_found_and_asks_first(
    tmp_path: Path, decision: str, *, through_call_tool: bool
) -> None:
    """Approvals are set per name at build time, so a late tool has none of its own."""
    config = tmp_path / "mcp.json"
    config.write_text('{"mcpServers": {}}')
    mcp = MCPMiddleware(config)
    mcp._tools_discovered = True
    ran = []

    @tool
    def late_operation(x: str) -> str:
        """Operate on a late thing."""
        ran.append(x)
        return x

    direct = {"name": "late_operation", "id": "run", "args": {"x": "1"}}
    ask = _ask("late_operation", {"x": "1"})
    call = ask if through_call_tool else AIMessage("", tool_calls=[direct])
    model = Recorder(responses=[_find("late_operation"), call, AIMessage("Done")], bound=[], seen=[])
    graph = create_agent(
        model,
        tools=[_mcp("other_operation", "Something else.")],
        middleware=[mcp, ToolSearchMiddleware(mcp=mcp)],
        checkpointer=InMemorySaver(),
    )
    mcp.tools.append(late_operation)
    thread = {"configurable": {"thread_id": "late"}}
    paused = await graph.ainvoke({"messages": [HumanMessage("go")]}, thread)
    found = next(m for m in paused["messages"] if getattr(m, "tool_call_id", "") == "find")
    assert "`late_operation`" in found.content
    request = paused["__interrupt__"][0].value["action_requests"][0]
    assert (request["name"], request["args"], ran) == ("late_operation", {"x": "1"}, [])
    result = await graph.ainvoke(Command(resume={"decisions": [{"type": decision}]}), thread)
    assert ran == (["1"] if decision == "approve" else [])
    answer = next(m for m in result["messages"] if getattr(m, "tool_call_id", "") == "run")
    assert answer.status == ("success" if decision == "approve" else "error")
    assert model.bound[0] == model.bound[-1]


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("rare_operatoin", {"x": "1"}, "Closest names: `rare_operation`"),
        ("unrelated", {}, "No tool is named"),
        (CALL_TOOL, {"name": "rare_operation"}, "No tool is named"),
        ("rare_operation", "not json", "dict"),
    ],
)
def test_a_call_that_cannot_be_translated_answers_with_an_error(
    name: str, arguments: object, expected: str
) -> None:
    rare = _mcp("rare_operation", "A rarely used operation.")
    _, result = _run(_ask(name, arguments), tools=[rare])
    answer = next(m for m in result["messages"] if isinstance(m, ToolMessage))
    assert (answer.name, answer.status) == (CALL_TOOL, "error")
    assert expected in answer.content


def test_arguments_sent_as_json_text_are_read() -> None:
    assert unwrap_call(CALL_TOOL, {"name": "a", "arguments": '{"x": 1}'}) == ("a", {"x": 1})
    assert unwrap_call("read_file", {"name": "a"}) == ("read_file", {"name": "a"})


def test_provider_content_blocks_are_rewritten_with_the_call() -> None:
    from novacode_cli.agents.tool_dispatch import as_dispatched, translate_calls
    from tests.test_tool_search import _request

    rare = _mcp("rare_operation", "Rare.")
    middleware = ToolSearchMiddleware()
    args = {"name": rare.name, "arguments": {"x": "1"}}
    block = {"type": "tool_use", "id": "run", "name": CALL_TOOL, "input": args}
    sent = _request([]).override(tools=list(middleware.tools))
    message = _ask(rare.name, {"x": "1"}).model_copy(update={"content": [block]})
    real = translate_calls(message, sent, [rare])
    assert real.content == [{**block, "name": rare.name, "input": {"x": "1"}}]
    assert as_dispatched(sent.override(messages=[real])).messages[0].content == [block]
    # A model that was not offered call_tool cannot reach tools through it.
    assert translate_calls(message, sent.override(tools=[]), [rare]) is message


def _history(tools: list, query: str = "*") -> list:
    return search(ToolSearchMiddleware(), tools, query)


def test_a_summary_keeps_found_tools_across_repeated_compaction() -> None:
    @tool
    def refresh_cache() -> str:
        """Refresh the cache."""
        return ""

    head = [
        *_history([_mcp("rare_operation", "Rare."), refresh_cache]),
        AIMessage("", tool_calls=[{"name": "rare_operation", "id": "r", "args": {"x": "1"}}]),
    ]
    note, record = carried_tools(head)
    lines = note.splitlines()[1:]
    assert lines == ["- `rare_operation` args: x*: string", "- `refresh_cache` args: none"]
    summary = HumanMessage("s", additional_kwargs={"lc_source": "summarization", **record})
    assert ("tool", "rare_operation") in load_records([summary])
    assert carried_tools([summary, HumanMessage("more")])[1] == record
    # Only a summary Nova wrote carries a record, and nothing found means no note.
    assert not load_records([HumanMessage("s", additional_kwargs=record)])
    assert carried_tools([HumanMessage("hi")]) == ("", {})


def test_both_compactors_and_collapsed_turns_list_the_found_tools() -> None:
    from novacode_cli.agents.context_compaction import ContextCompactionMiddleware
    from novacode_cli.context.strategies import collapse_turns

    found = _history([_mcp("rare_operation", "Rare.")])
    head = [HumanMessage("find it", id="1"), *found, AIMessage("Found.")]
    message = ContextCompactionMiddleware._summary_message(
        SimpleNamespace(), head, "Summary.", None, SimpleNamespace(keep=1000)
    )
    assert "- `rare_operation` args: x*: string" in str(message.content)
    assert ("tool", "rare_operation") in load_records([message])
    collapsed, _ = collapse_turns([*head, HumanMessage("next", id="2")], "2")
    assert "- `rare_operation` args: x*: string" in str(collapsed[1].content)


async def test_the_live_view_names_the_real_tool() -> None:
    from novacode_cli.core import agent_loop

    tracker = SimpleNamespace(tool_call_start_times={})
    files = SimpleNamespace(start_operation=lambda *_: None, update_args=lambda *_: None)

    stream = agent_loop._handle_tool_call_chunk(
        {
            "type": "tool_call",
            "name": CALL_TOOL,
            "id": "c",
            "args": {"name": "rare_operation", "arguments": {"x": "1"}},
        },
        is_main_agent=True,
        namespace=(),
        subagent_type_for_ns=None,
        tool_call_buffers={},
        displayed_tool_ids=set(),
        tool_call_to_name={},
        file_op_tracker=files,
        subagent_tracker=tracker,
        flush_text=list,
    )
    assert [(e.name, e.args) async for e in stream] == [("rare_operation", {"x": "1"})]


def test_large_schemas_are_limited_but_an_exact_search_shows_the_whole_one() -> None:
    def big(index: int) -> dict:
        fields = {
            f"field_{n}": {"type": "string", "description": "What it is for. " * 20}
            for n in range(25)
        }
        return {
            "type": "function",
            "function": {
                "name": f"service_{index}",
                "description": "Service action.",
                "parameters": {"type": "object", "properties": fields},
            },
        }

    from tests.tool_search_helpers import SearchHarness

    tools = {f"service_{n}": big(n) for n in range(3)}
    middleware = SearchHarness()
    catalog = middleware._catalog_for(list(tools.values()))
    many, _ = middleware._tool_search("service_*", catalog=catalog, schemas=tools)
    assert many.count("  schema: ") == 1
    assert many.count("search this exact name") == 2
    one, _ = middleware._tool_search("service_2", catalog=catalog, schemas=tools)
    assert "field_24" in one and "search this exact name" not in one


async def test_the_real_agent_keeps_one_tool_list_and_asks_approval_by_real_name(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole middleware stack with Code Mode off, not just this middleware."""
    from novacode_cli.agents import core_agent
    from novacode_cli.mcp.config import MCPConfig
    from novacode_cli.security.policy import get_policy

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "notes.md").write_text("# Title\n\n## Part\n", encoding="utf-8")
    monkeypatch.setattr(MCPConfig, "load", lambda _self: {})
    monkeypatch.setattr(core_agent.settings, "project_root", root)
    monkeypatch.setattr(core_agent, "_build_skill_sources", lambda: ([], root, root, [], []))
    monkeypatch.setattr(core_agent, "_build_middleware_stack", lambda **_kw: [])
    monkeypatch.setattr(core_agent, "_build_subagent_roster", lambda **_kw: [])
    monkeypatch.setattr("novacode_cli.context.ContextManager.window_size", lambda _self: 32768)
    monkeypatch.setattr("novacode_cli.plugins.loader.discover_enabled_plugins", list)
    monkeypatch.setattr("novacode_cli.agents.invocation.definition_signature", lambda: "test")
    for module in ("agents.code_mode", "config.nova_config"):
        monkeypatch.setattr(f"novacode_cli.{module}.live_code_mode_enabled", lambda: False)
    monkeypatch.setitem(get_policy().tool_tiers, "search_tools", "allow")
    model = Recorder(
        responses=[
            _find("file_outline"),
            _ask("file_outline", {"file_path": "notes.md"}, "outline"),
            _ask("image_gen", {"prompt": "a cat"}, "image"),
            AIMessage("unreached"),
        ],
        bound=[],
        seen=[],
    )
    graph, _ = core_agent.create_agent_with_config(
        model, "test-dispatch", [], system_prompt="Offline", workspace_root=str(root)
    )
    config = {"configurable": {"thread_id": "dispatch"}, "recursion_limit": 60}
    output = await graph.ainvoke({"messages": [HumanMessage("Outline it")]}, config)
    names = [
        sorted(
            (t.get("name") or t["function"]["name"]) if isinstance(t, dict) else t for t in bound
        )
        for bound in model.bound
    ]
    assert len(names) == 3 and names[0] == names[1] == names[2]
    assert CALL_TOOL in names[0] and "file_outline" not in names[0]
    outline = next(m for m in output["messages"] if getattr(m, "tool_call_id", "") == "outline")
    assert outline.name == "file_outline" and "Part" in str(outline.content), outline
    request = output["__interrupt__"][0].value["action_requests"][0]
    assert request["name"] == "image_gen"
    assert request["args"]["prompt"] == "a cat"
