"""Deferred tools: only core / frequent / loaded schemas reach the model."""

from __future__ import annotations

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

import novacode_cli.skills.retrieval as R
from novacode_cli.agents.tool_search import (
    CORE_TOOLS,
    LOADED_MARKER,
    ToolSearchMiddleware,
    loaded_names,
)
from tests.tool_search_helpers import SearchHarness
from tests.tool_search_helpers import history as search_history

_REAL_WARM = ToolSearchMiddleware._warm  # the autouse fixture stubs the class attribute


@tool
def read_file(path: str) -> str:
    """Read a file."""
    return path


@tool
def task(description: str) -> str:
    """Launch a subagent.

    Available agent types:
    - reviewer: Reviews code.
    - rust-reviewer: Expert Rust code reviewer for ownership and lifetimes.
    """
    return description


def _mcp(name: str, doc: str):
    @tool(name)
    def _t(x: str) -> str:
        """placeholder"""
        return x

    _t.description = doc
    return _t


BROWSER = [
    _mcp("playwright_browser_navigate", "Navigate the browser to a URL."),
    _mcp("playwright_browser_click", "Click an element on the page."),
    _mcp("playwright_browser_snapshot", "Capture an accessibility snapshot of the page."),
]
TOOLS = [read_file, task, *BROWSER]


@pytest.fixture(autouse=True)
def _bm25_only(monkeypatch):
    monkeypatch.setattr(R, "_model", lambda: None)
    R._index_cache.clear()


def _request(messages: list) -> ModelRequest:
    return ModelRequest(
        model=None,  # type: ignore[arg-type]
        messages=messages,
        system_message=SystemMessage(content="base"),
        tools=list(TOOLS),
        state={"messages": messages},
        runtime=None,  # type: ignore[arg-type]
    )


def _mw() -> ToolSearchMiddleware:
    mw = SearchHarness(
        deferred_subagents={
            "rust-reviewer": "Expert Rust code reviewer for ownership and lifetimes."
        }
    )
    mw._frequent = set()
    return mw


def _names(req: ModelRequest) -> set[str]:
    return {t.name for t in req.tools}


def test_only_core_tools_are_bound_until_loaded() -> None:
    req = _mw()._apply(_request([HumanMessage("hi")]))
    assert _names(req) == {"read_file", "task"}
    note = req.system_message.content_blocks[-1]["text"]
    assert "`playwright_*` (3 tools)" in note


def test_frequent_tools_stay_bound() -> None:
    mw = _mw()
    mw._frequent = {"playwright_browser_click"}
    assert "playwright_browser_click" in _names(mw._apply(_request([HumanMessage("hi")])))


def test_async_start_check_and_wait_are_bound_and_the_rest_are_found() -> None:
    """Starting, checking and waiting are bound; the rarely used rest is searchable."""
    core = {"start_async_task", "check_async_task"}
    rare = {"update_async_task", "cancel_async_task", "list_async_tasks"}
    req = _request([HumanMessage("review this change in the background")])
    req = req.override(tools=[*TOOLS, *[_mcp(name, "Async subagent tool") for name in core | rare]])
    mw = _mw()
    bound = _names(mw._apply(req))
    assert core <= bound and not rare & bound
    assert "playwright_browser_navigate" not in bound
    found = mw.text("list_async_tasks, cancel_async_task")
    assert "Loaded tools:" in found and "list_async_tasks" in found and "cancel_async_task" in found
    # A session without an async server must not acquire nonexistent tools.
    assert not core & _names(_mw()._apply(_request([HumanMessage("hi")])))


def test_hidden_subagents_leave_the_task_description() -> None:
    req = _mw()._apply(_request([HumanMessage("hi")]))
    desc = next(t for t in req.tools if t.name == "task").description
    assert "rust-reviewer" not in desc and "- reviewer: Reviews code." in desc
    assert "1 more specialist subagents" in desc
    assert "rust-reviewer" in task.description, "the shared tool itself is untouched"


def test_create_artifact_is_bound_and_its_result_loads_update_artifact() -> None:
    """The prompt asks for artifacts proactively, so create_artifact is bound;
    update_artifact, its natural next step, is loaded by create_artifact's result."""
    from langchain_core.messages import AIMessage, ToolMessage

    assert "create_artifact" in CORE_TOOLS
    assert not {"update_artifact", "list_artifacts"} & CORE_TOOLS
    arts = [_mcp(n, "d") for n in ("create_artifact", "update_artifact", "list_artifacts")]
    req = _request([HumanMessage("hi")]).override(tools=[*TOOLS, *arts])
    bound = _names(_mw()._apply(req))
    assert "create_artifact" in bound and "update_artifact" not in bound

    created = [
        HumanMessage("make a dashboard"),
        AIMessage("", tool_calls=[{"name": "create_artifact", "args": {}, "id": "c1"}]),
        ToolMessage(
            "Artifact created.\nLoaded tools: update_artifact",
            tool_call_id="c1",
            name="create_artifact",
            artifact={
                "nova_tool_search": {
                    "version": 1,
                    "capabilities": [{"kind": "tool", "name": "update_artifact"}],
                }
            },
        ),
    ]
    req = _request(created).override(tools=[*TOOLS, *arts])
    assert "update_artifact" in _names(_mw()._apply(req))


def test_search_tools_loads_by_description_and_by_exact_name() -> None:
    mw = _mw()
    mw._apply(_request([HumanMessage("hi")]))  # builds the catalog
    by_meaning = mw.invoke({"query": "open a url in the browser"})
    assert by_meaning.startswith(LOADED_MARKER) and "playwright_browser_navigate" in by_meaning
    exact = mw.invoke({"query": "playwright_browser_click, playwright_browser_snapshot"})
    assert exact.splitlines()[0] == (
        f"{LOADED_MARKER} playwright_browser_click, playwright_browser_snapshot"
    )
    agent = mw.invoke({"query": "review rust ownership lifetimes"})
    assert 'task(subagent_type="rust-reviewer")' in agent


def test_loaded_tools_are_bound_from_then_on() -> None:
    mw = _mw()
    mw._apply(_request([HumanMessage("hi")]))
    result = mw.invoke({"query": "playwright_browser_click"})
    history = [
        HumanMessage("click the button"),
        AIMessage("", tool_calls=[{"id": "1", "name": "search_tools", "args": {}}]),
        search_history(result, tool_call_id="1")[1],
    ]
    assert "playwright_browser_click" in _names(mw._apply(_request(history)))


def test_every_registered_tool_is_searchable_even_when_already_bound() -> None:
    mw = _mw()
    mw._frequent = {"playwright_browser_click"}
    history = [
        AIMessage("", tool_calls=[{"id": "1", "name": "playwright_browser_snapshot", "args": {}}])
    ]
    mw._apply(_request(history))
    for t in TOOLS:
        result = mw.invoke({"query": t.name.upper()})
        assert result.splitlines()[0] == f"{LOADED_MARKER} {t.name}"
        assert t.name in loaded_names(search_history(result))


def test_search_keeps_loaded_subagents_discoverable() -> None:
    mw = _mw()
    mw._apply(_request([]))
    result = mw.text("rust-reviewer")
    mw._apply(_request(search_history(result)))
    assert 'task(subagent_type="rust-reviewer")' in mw.text("rust-reviewer")


@pytest.mark.parametrize("query", ["browser click", "browser_click", "playwright_browser_clik"])
def test_partial_names_and_typos_find_the_tool(query: str) -> None:
    mw = _mw()
    mw._apply(_request([]))
    assert "playwright_browser_click" in mw.text(query).splitlines()[0]


def test_exact_name_does_not_hide_other_requested_capabilities() -> None:
    capture = _mcp("capture_screen", "Capture a screenshot image of the browser.")
    mw = _mw()
    mw._apply(_request([]).override(tools=[*TOOLS, capture]))
    result = mw.text("read_file and capture a screenshot of the browser?")
    assert "read_file" in result.splitlines()[0]
    assert "capture_screen" in result.splitlines()[0]


def test_wildcards_can_page_through_every_tool_and_load_later_results() -> None:
    extras = [_mcp(f"server_action_{i:02d}", "A server action.") for i in range(35)]
    mw = SearchHarness()
    mw._apply(_request([]).override(tools=extras))
    found = set()
    history = []
    for offset in range(0, len(extras), 5):
        result = mw.invoke({"query": "server_*", "offset": offset})
        pair = search_history(result, tool_call_id=str(offset))
        found.update(loaded_names(pair))
        history.extend(pair)
    assert found - {"search_tools"} == {t.name for t in extras}
    assert "Showing 1-5 of 35 matches" in mw.text("*", limit=5)
    assert _names(mw._apply(_request(history).override(tools=extras))) == found - {"search_tools"}
    assert "server_action_34" in mw.text("server_action_34")


def test_capability_search_can_retrieve_more_than_twenty_matches() -> None:
    extras = [_mcp(f"integration_{i:02d}", "Encrypt stored backups securely.") for i in range(35)]
    mw = SearchHarness()
    mw._apply(_request([]).override(tools=extras))
    result = mw.text("encrypt backups", limit=50)
    assert loaded_names(search_history(result)) - {"search_tools"} == {t.name for t in extras}


def test_catalog_tracks_added_and_removed_tools_even_when_nothing_is_deferred() -> None:
    mw = SearchHarness()
    mw._apply(_request([]))
    added = _mcp("new_integration", "Upload a report.")
    updated = mw._apply(_request([]).override(tools=[read_file, added]))
    assert "`new_*` (1 tools)" in updated.system_message.content_blocks[-1]["text"]
    assert "new_integration" in mw.text("new_integration")
    mw._apply(_request([]).override(tools=[read_file]))
    assert "playwright_browser_click" not in mw.text("*")
    assert "new_integration" not in mw.text("*")
    assert mw.text("read_file").startswith(LOADED_MARKER)


def test_function_dict_tools_are_discoverable() -> None:
    tools = [
        {
            "type": "function",
            "function": {"name": "checksum_file", "description": "Checksum a file."},
        },
        {"type": "function", "name": "check_signature", "description": "Verify a signature."},
    ]
    mw = SearchHarness()
    mw._apply(_request([]).override(tools=tools))
    result = mw.text("`CHECKSUM_FILE`, check_signature")
    assert "check_signature, checksum_file" in result.splitlines()[0]


def test_search_still_works_if_the_retrieval_index_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import novacode_cli.agents.tool_search as mod

    def unavailable(_catalog: list) -> None:
        message = "index unavailable"
        raise RuntimeError(message)

    monkeypatch.setattr(mod, "get_index", unavailable)
    mw = _mw()
    mw._apply(_request([]))
    assert "playwright_browser_navigate" in mw.text("navigate to a url")
    assert "playwright_browser_click" in mw.text("playwright_browser_click")
    assert "rust-reviewer" in mw.text("*", limit=50)


def test_search_results_name_the_correct_sync_or_async_dispatch_tool() -> None:
    mw = SearchHarness(
        deferred_subagents={
            "sync-review": "Review code now.",
            "background-review": "Review code in the background.",
        },
        async_subagents={"background-review"},
    )
    mw._apply(_request([]))
    assert 'task(subagent_type="sync-review")' in mw.text("sync-review")
    result = mw.text("background-review")
    assert 'start_async_task(subagent_type="background-review")' in result
    assert 'use `task(subagent_type="background-review")' not in result


def test_tool_found_in_structured_message_is_loaded_on_next_call() -> None:
    mw = _mw()
    mw._apply(_request([]))
    result = mw.text("playwright_browser_click")
    message = ToolMessage(
        content=[{"type": "text", "text": result}],
        artifact=result.artifact,
        name="search_tools",
        tool_call_id="search",
    )
    assert "playwright_browser_click" in _names(
        mw._apply(_request([search_history(result)[0], message]))
    )


def test_empty_and_unmatched_queries_offer_catalog_browsing() -> None:
    mw = _mw()
    mw._apply(_request([]))
    for query in ("", " ", "zzzz_unknown_capability", "absent_*"):
        result = mw.text(query)
        assert "browse" in result
        assert not result.startswith(LOADED_MARKER)


def test_page_beyond_last_match_explains_how_to_retry_without_loading() -> None:
    mw = _mw()
    mw._apply(_request([]))
    result = mw.text("playwright_browser_click", offset=1)
    assert "offset smaller than 1" in result
    assert not result.startswith(LOADED_MARKER)


def test_empty_inventory_reports_no_registered_tools() -> None:
    mw = SearchHarness()
    mw._apply(_request([]).override(tools=[]))
    assert "No tools are currently registered" in mw.text("*")


@pytest.mark.parametrize(("limit", "offset"), [(0, 0), (51, 0), (5, -1)])
def test_invalid_page_parameters_are_rejected(limit: int, offset: int) -> None:
    with pytest.raises(ValueError, match="limit must be"):
        _mw().text("*", limit=limit, offset=offset)


def test_a_tool_called_without_loading_stays_bound() -> None:
    history = [
        AIMessage("", tool_calls=[{"id": "1", "name": "playwright_browser_navigate", "args": {}}])
    ]
    assert "playwright_browser_navigate" in loaded_names(history)


def test_the_note_is_frozen_so_the_prompt_cache_holds() -> None:
    mw = _mw()
    first = mw._apply(_request([HumanMessage("hi")])).system_message.content_blocks[-1]["text"]
    history = [
        AIMessage("", tool_calls=[{"id": "1", "name": "playwright_browser_click", "args": {}}])
    ]
    later = mw._apply(_request(history)).system_message.content_blocks[-1]["text"]
    assert first == later


def test_task_and_discovery_note_remain_stable_after_everything_is_loaded() -> None:
    mw = _mw()
    first = mw._apply(_request([]))
    history = []
    for index, name in enumerate([t.name for t in BROWSER]):
        history.append(AIMessage("", tool_calls=[{"id": str(index), "name": name, "args": {}}]))
    history.extend(search_history(mw.invoke({"query": "rust-reviewer"})))
    later = mw._apply(_request(history))
    assert first.system_message == later.system_message
    assert next(t.description for t in first.tools if t.name == "task") == next(
        t.description for t in later.tools if t.name == "task"
    )


# ── the canonical names and the full-roster deferral ───────────────────────


def test_the_search_tools_are_named_search_tools_and_skills_search() -> None:
    """The two progressive-disclosure entry points are always bound."""
    assert {"search_tools", "skills_search"} <= CORE_TOOLS
    assert mw_tool_name() == "search_tools"


def mw_tool_name() -> str:
    return _mw().tools[0].name


def test_a_result_from_the_old_name_still_loads() -> None:
    """Checkpoints written before the rename keep working."""
    mw = _mw()
    mw._apply(_request([HumanMessage("hi")]))
    result = mw.invoke({"query": "playwright_browser_click"})
    history = [
        AIMessage("", tool_calls=[{"id": "1", "name": "tool_search", "args": {}}]),
        search_history(result, name="tool_search", tool_call_id="1")[1],
    ]
    assert "playwright_browser_click" in _names(mw._apply(_request(history)))


def test_the_whole_subagent_roster_is_deferred() -> None:
    """core_agent must hide every subagent except LISTED_SUBAGENTS.

    Read as text: importing core_agent pulls the full agent stack.
    """
    from pathlib import Path

    import novacode_cli
    from novacode_cli.agents.default_subagents.subagents import LISTED_SUBAGENTS

    assert "general-purpose" in LISTED_SUBAGENTS
    source = (Path(novacode_cli.__file__).parent / "agents" / "core_agent.py").read_text(
        encoding="utf-8"
    )
    assert 's["name"] not in LISTED_SUBAGENTS' in source, (
        "the full subagent roster is still billed in the task description"
    )


def test_start_async_task_lists_each_agent_in_one_line() -> None:
    """deepagents' roster repeats every agent's whole description; one line each remains."""
    from langchain_core.tools import StructuredTool

    roster = (
        "Start an async subagent.\n\nAvailable async agent types:\n"
        "- general-purpose-async: Does anything. In the background.\n"
        "- reviewer-async: Reviews code. Thoroughly.\n\nUse this agent when:\n"
        "- You changed code\n- A PR needs review\n\n"
        "## Usage notes:\n1. Returns a task ID."
    )
    start = StructuredTool.from_function(
        lambda description: description, name="start_async_task", description=roster
    )
    mw = SearchHarness(async_subagents={"general-purpose-async", "reviewer-async"})
    desc = mw._compact_async_roster(start).description
    assert "- general-purpose-async: Does anything." in desc
    assert "- reviewer-async: Reviews code." in desc
    assert "A PR needs review" not in desc and "Use this agent when" not in desc
    assert desc.endswith("## Usage notes:\n1. Returns a task ID.")


async def test_frequent_tools_come_from_recent_history_not_all_time_counts() -> None:
    import time
    from types import SimpleNamespace

    now = time.time()
    entries = [{"tool": "serena_read_file", "timestamp": now - 90 * 86400}] * 500  # old habit
    entries += [{"tool": "get_task_logs", "timestamp": now}] * 25
    entries += [{"tool": "execute", "timestamp": now}] * 50  # a duplicate of shell

    class Store:
        async def alist_namespaces(self, **_kw):
            return [("nova", "s1", "tool_history"), ("nova", "s1", "tool_stats")]

        async def aget(self, space, key):
            return (
                SimpleNamespace(value={"entries": entries}) if space[-1] == "tool_history" else None
            )

    mw = SearchHarness()
    await mw._read_frequent(SimpleNamespace(runtime=SimpleNamespace(store=Store())))
    assert mw._frequent == {"get_task_logs"}


def test_search_index_warms_once_per_inventory_and_matches_the_search(monkeypatch):
    """The background build lands in the cache the search reads from."""
    import threading

    from langchain_core.tools import StructuredTool

    built = threading.Event()
    seen = []
    real = R.get_index

    def spy(catalog):
        seen.append([item["name"] for item in catalog])
        built.set()
        return real(catalog)

    monkeypatch.setattr("novacode_cli.agents.tool_search.get_index", spy)
    middleware = ToolSearchMiddleware()
    tools = [
        StructuredTool.from_function(lambda: "x", name=name, description=f"{name} things")
        for name in ("alpha_tool", "beta_tool")
    ]
    _REAL_WARM(middleware, tools)
    assert built.wait(10)
    for thread in threading.enumerate():
        if thread.name == "nova-tool-index":
            thread.join(10)
    _REAL_WARM(middleware, tools)  # the same inventory: nothing more to build
    assert not [t for t in threading.enumerate() if t.name == "nova-tool-index"]
    assert seen == [[item["name"] for item in middleware._catalog_for(tools)]]


def test_name_check_and_fuzzy_prefilter_match_the_unoptimized_versions():
    """The speed-ups skip work; they must never change an answer."""
    import re
    from difflib import get_close_matches

    names = sorted(
        {"web_search", "list_memories", "terminate_task", "mcp__github__create_issue", "ls", "x"}
    )
    for query in ("list my memories", "list_memory", "web search", "x", "terminate task now", "ls"):
        folded = query.casefold()
        plausible = [n for n in names if 2 * len(folded) <= 3 * len(n) <= 4.5 * len(folded)]
        assert get_close_matches(folded, plausible, n=3, cutoff=0.8) == get_close_matches(
            folded, names, n=3, cutoff=0.8
        )
        for name in names:
            slow = bool(
                re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", query, re.IGNORECASE)
            )
            assert R._named(query, name) == slow


def test_parameter_text_is_computed_once_per_tool(monkeypatch):
    from novacode_cli.agents import tool_search_variants as variants

    calls = []
    real = variants._parameter_text
    monkeypatch.setattr(variants, "_parameter_text", lambda t: (calls.append(1), real(t))[1])

    @tool
    def sample(query: str) -> str:
        """Find a sample."""
        return query

    assert variants.parameter_text(sample) == variants.parameter_text(sample)
    assert len(calls) == 1


class _Writer:
    """A chat model that answers every synonym request with fixed JSON."""

    def __init__(self, reply: str) -> None:
        self.reply, self.calls = reply, 0

    def with_config(self, **_kw):
        return self

    def invoke(self, _messages):
        self.calls += 1
        return AIMessage(self.reply)


@pytest.fixture
def synonym_cache():
    import novacode_cli.agents.tool_synonyms as syn

    return syn  # the autouse home fixture already points the cache file at a temp dir


def test_synonyms_are_written_once_kept_on_disk_and_only_for_asked_tools(synonym_cache):
    syn = synonym_cache
    items = [{"name": "alpha", "description": "Does alpha."}, {"name": "beta", "description": "B."}]
    writer = _Writer('Here: {"alpha": "first, one  of  them", "stranger": "nope"}')
    assert syn.generate(writer, items) == 1
    assert syn.synonyms_for("alpha", "Does alpha.") == "first, one of them"
    assert syn.synonyms_for("stranger", "") == ""
    assert [i["name"] for i in syn.missing(items)] == ["beta"]
    syn._loaded_from = None  # a new process reads the file
    assert syn.synonyms_for("alpha", "Does alpha.") == "first, one of them"
    assert syn.synonyms_for("alpha", "Does something else now.") == ""  # edited tool: rewrite


def test_a_model_that_cannot_answer_costs_two_calls_not_a_run(synonym_cache):
    syn = synonym_cache
    items = [{"name": f"t{i}", "description": "d"} for i in range(100)]
    writer = _Writer("sorry, I cannot")
    assert syn.generate(writer, items) == 0
    assert writer.calls == 2
    assert not syn.cache_file().exists()


def test_synonyms_let_a_search_find_a_tool_that_never_says_the_word(synonym_cache):
    syn = synonym_cache
    kill = _mcp("terminate_task", "Stop a background command and its child processes.")
    other = _mcp("list_artifacts", "List saved artifact pages.")
    mw = SearchHarness()
    mw._apply(_request([]).override(tools=[kill, other]))
    assert "No registered tools match" in mw.text("zzkillzz the devserver")
    writer = _Writer('{"terminate_task": "zzkillzz, devserver, halt a server"}')
    syn.generate(writer, syn.missing(mw._catalog_for([kill, other])))
    result = mw.text("zzkillzz the devserver")
    assert result.splitlines()[1].startswith("- `terminate_task`")


def test_write_synonyms_uses_the_model_once_then_stops_after_a_failure(synonym_cache, monkeypatch):
    monkeypatch.setattr(
        "novacode_cli.config.model_create.build_role_model", lambda _role: None
    )
    monkeypatch.setattr(
        "novacode_cli.config.nova_config.live_tool_synonyms_enabled", lambda: True
    )
    tool_ = _mcp("terminate_task", "Stop a background command.")
    mw = ToolSearchMiddleware()
    writer = _Writer('{"terminate_task": "kill, halt"}')
    mw._write_synonyms(writer, mw._catalog_for([tool_]), [tool_])
    assert synonym_cache.synonyms_for("terminate_task", "Stop a background command.") == "kill, halt"
    assert not mw._synonyms_failed
    broken = _Writer("no json")
    new = _mcp("other_tool", "Something else entirely.")
    mw._write_synonyms(broken, mw._catalog_for([new]), [new])
    assert mw._synonyms_failed


def test_several_phrasings_in_one_call_rank_what_they_agree_on_first() -> None:
    web = _mcp("web_search", "Search the web for current information.")
    news = _mcp("news_feed", "Read the latest news headlines.")
    wiki = _mcp("wiki_read", "Read a wiki page.")
    mw = SearchHarness()
    mw._apply(_request([]).override(tools=[web, news, wiki]))
    one = mw.invoke({"query": "headlines"})
    assert one.splitlines()[1].startswith("- `news_feed`")
    many = mw.invoke({"query": "headlines", "queries": ["search the web", "news headlines"]})
    names = [line.split("`")[1] for line in many.splitlines()[1:] if line.startswith("- `")]
    assert names[0] == "news_feed"  # two of the three phrasings find it
    assert "web_search" in names
    too_many = mw.invoke({"query": "a", "queries": ["b", "c", "d", "e", "f"]})
    assert "at most" in too_many
