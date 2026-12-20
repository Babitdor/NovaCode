"""One search tool: names, regex, precision, argument shapes and schema loading."""

from typing import Annotated

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool, tool
from pydantic import Field, ValidationError

from novacode_cli.agents.tool_search import loaded_names
from novacode_cli.agents.tool_search_variants import regex_matches, signature
from tests.tool_search_helpers import SearchHarness, history


@tool
def database_records(
    collection_id: Annotated[str, Field(description="Solstice collection identifier")],
) -> str:
    """Query records from a database collection."""
    return collection_id


@tool
def browser_click(element: str) -> str:
    """Click a visible browser element."""
    return element


def prepare(extra=()):
    middleware = SearchHarness(deferred_subagents={"sql-reviewer": "Reviews database queries"})
    middleware._frequent = set()
    request = ModelRequest(
        model=FakeListChatModel(responses=["ok"]),
        tools=[database_records, browser_click, *extra, *middleware.tools],
        messages=[HumanMessage("hi")],
        state={},
        system_message=SystemMessage(""),
    )
    middleware._apply(request)
    return middleware, request


def test_there_is_one_search_tool_not_three():
    middleware, _ = prepare()
    assert [t.name for t in middleware.tools] == ["search_tools", "call_tool"]


@pytest.mark.parametrize("query", ["Solstice", "re:Solstice"])
def test_results_load_real_schemas_and_parameter_descriptions(query):
    middleware, request = prepare()
    result = middleware.invoke({"query": query})
    assert "database_records" in result
    messages = history(result)
    assert "database_records" in loaded_names(messages)
    assert "Solstice collection identifier" in result
    before = [t.name for t in middleware._apply(request).tools]
    after = middleware._apply(request.override(messages=messages)).tools
    assert [t.name for t in after] == before  # found tools run through call_tool


def test_regex_is_case_insensitive_and_searches_independent_fields():
    middleware, _ = prepare()
    result = middleware.regex(r"^BROWSER_.*click$")
    assert "Loaded tools: browser_click" in result
    assert "database_records" not in result
    result = middleware.regex("sql-reviewer")
    assert "subagent `sql-reviewer`" in result
    assert "Loaded tools: browser_click" in middleware.text("regex: ^browser_")


@pytest.mark.parametrize("pattern", ["(", "a" * 201])
def test_invalid_patterns_never_load_tools(pattern):
    middleware, _ = prepare()
    result = middleware.regex(pattern)
    assert result.startswith("Tool search failed:")
    assert not loaded_names([ToolMessage(result, tool_call_id="s", name="search_tools")])


def test_pathological_regex_has_a_time_limit():
    with pytest.raises(TimeoutError):
        regex_matches([{"name": "test", "description": "a" * 100000 + "!"}], r"(a|aa)+$")


@pytest.mark.parametrize(
    "arguments", [{"query": 2}, {"query": "tool", "limit": "2"}, {"query": "tool", "offset": True}]
)
def test_search_arguments_never_coerce_strings_or_booleans(arguments):
    middleware, _ = prepare()
    with pytest.raises(ValidationError):
        middleware.invoke(arguments)


def test_pagination_covers_all_matches_and_rebuilds_for_inventory_change():
    middleware, _ = prepare()
    middleware.test_tools = [
        {"name": f"service_{n}", "description": "service actions", "kind": "tool"} for n in range(9)
    ]
    seen = []
    for offset in (0, 3, 6):
        result = middleware.text("service", limit=3, offset=offset)
        seen.extend(loaded_names(history(result)))
    assert len(set(seen) - {"search_tools"}) == 9
    middleware.test_tools = [
        {"name": "replacement", "description": "service action", "kind": "tool"}
    ]
    assert "Loaded tools: replacement" in middleware.text("service")


def test_an_exact_name_finds_only_that_tool():
    middleware, _ = prepare()
    result = middleware.text("browser_click")
    assert result.splitlines()[0] == "Loaded tools: browser_click"


def test_a_name_that_matches_nothing_says_so_instead_of_returning_look_alikes():
    middleware, _ = prepare()
    # Every word of these is in some description; none is a tool, so nothing is loaded.
    result = middleware.text("nova_desktop_database_records_tool")
    assert result.startswith("No registered tools match")
    assert "Closest names: `database_records`" in result
    # Only the search call itself is on record: no look-alike was loaded.
    assert loaded_names(history(result)) == {"search_tools"}
    assert middleware.text("zzz_not_a_tool").startswith("No registered tools match")


def test_an_mcp_tool_is_found_by_its_own_name_without_its_server_prefix():
    composio = StructuredTool.from_function(
        lambda queries: "x",
        name="nova-desktop_COMPOSIO_SEARCH_TOOLS",
        description="Discover app actions.",
        metadata={"nova_mcp_server": "nova-desktop"},
    )
    middleware, _ = prepare(extra=[composio])
    for query in (
        "COMPOSIO_SEARCH_TOOLS",
        "composio_search_tools",
        "nova-desktop_COMPOSIO_SEARCH_TOOLS",
    ):
        result = middleware.text(query)
        assert result.splitlines()[0] == "Loaded tools: nova-desktop_COMPOSIO_SEARCH_TOOLS", query


def test_each_hit_shows_its_arguments_with_the_required_ones_marked():
    middleware, _ = prepare()
    assert "  args: element*: string" in middleware.text("browser_click")
    assert signature(database_records) == "collection_id*: string"


def test_a_long_browse_leaves_the_arguments_out():
    middleware, _ = prepare()
    catalog = [
        {
            "name": f"service_{n}",
            "description": "service actions",
            "kind": "tool",
            "signature": "a*: string",
        }
        for n in range(12)
    ]
    browse, _ = middleware._tool_search("*", 12, catalog=catalog)
    assert "args:" not in browse
    one, _ = middleware._tool_search("service_1", 1, catalog=catalog)
    assert "  args: a*: string" in one


def test_signatures_show_nested_fields_and_enums_compactly():
    from typing import Literal

    from pydantic import BaseModel

    class Query(BaseModel):
        use_case: str
        known_fields: str = ""

    class Session(BaseModel):
        id: str | None = None

    @tool
    def finder(
        queries: list[Query], mode: Literal["fast", "slow"], session: Session | None = None
    ) -> str:
        """Find things."""
        return ""

    assert (
        signature(finder)
        == "queries*: [{use_case*, known_fields}], mode*: fast|slow, session: {id}"
    )
