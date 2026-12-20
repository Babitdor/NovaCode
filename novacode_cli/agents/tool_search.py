"""Load rarely used tools and subagents on demand, not on every model call.

Tool schemas and specialist rosters load on demand, independently of provider:

* Only **core** tools (file, shell, todos, plan mode, search), the user's
  **most-used** tools (Hermes ``tool_stats``, read once per session) and tools
  already **loaded** in this thread are bound.
* Every subagent except the always-listed general-purpose one drops out of the
  ``task`` description the same way.
* ``search_tools`` finds the rest (one tool: names, wildcards, ``re:`` regex and
  plain-language hybrid search shared with skills) and loads them: a tool is loaded once a ``search_tools`` result names it or the model
  has called it. Successful structured results are matched to their calls and
  retained in checkpoints. Search uses the owning execution's inventory.
* The bound list stays fixed, so the provider's prompt cache holds: a found tool
  runs through ``call_tool``, which is rewritten to the real tool before anything
  else sees it (see ``tool_dispatch``). Where ``call_tool`` is not offered, loaded
  tools are bound instead.
* A compaction summary lists the found tools with their arguments, so they stay
  callable without another search.

Every tool stays registered with the graph, so a call to one that is not bound
still executes; only the schemas sent to the model shrink.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from difflib import get_close_matches
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware
from langchain.tools import ToolRuntime  # noqa: TC002 - Pydantic resolves runtime annotations.
from langchain_core.messages import SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import ConfigDict, Field, StrictStr

from novacode_cli.agents.provider_caching import (
    breakpoint_count,
    native_tool_search,
    public_provider,
    unsupported_native_feature,
)
from novacode_cli.agents.serena_mode import serena_mode_enabled
from novacode_cli.agents.tool_dispatch import (
    CALL_TOOL,
    LOAD_RECORD,
    as_dispatched,
    build_call_tool,
    load_records,
    translate_calls,
)
from novacode_cli.agents.tool_search_variants import (
    REGEX_TOOL,
    SearchInput,
    parameter_text,
    regex_matches,
    signature,
)
from novacode_cli.agents.tool_synonyms import generate, missing, synonyms_for
from novacode_cli.config.browser_mode import (
    browser_mode_enabled,
    browser_tool_allowed,
    trusted_browser_servers,
)
from novacode_cli.skills.retrieval import MIN_COSINE, first_sentence, get_index

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.tools import BaseTool

    from novacode_cli.mcp.middleware import MCPMiddleware
    from novacode_cli.skills.refreshing_middleware import RefreshingSkillsMiddleware

logger = logging.getLogger("nova.tool_search")

#: Always bound: the tools a coding turn cannot do without. Chosen from real
#: use (2026-10 audit: 5,089 calls over 40 threads, 93% of them shell,
#: read_file, edit_file and grep); a tool called a few times a month is cheaper
#: as one search_tools round-trip than as a schema resent on every call.
#: `think`, `code_search`, `web_search`, `eval`, `skills_read_resource`, the rarer async and artifact
#: tools and `list_waiters` are found by search.
CORE_TOOLS = frozenset(
    {
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "execute",
        "shell",  # Compatibility fallback for agents without the canonical backend tool.
        "bash",
        "write_todos",
        "compress",
        "decompress",
        "search_context",
        "acp_status",
        "task",
        "ask_user_question",
        "enter_plan_mode",
        "exit_plan_mode",
        "summon_agent",
        "autoresearch_playbook",
        "prime_checkpoint",
        "prime_check",
        "SendMessage",
        "list_sessions",
        "EnterWorktreeTool",
        "ExitWorktreeTool",
        "fetch_url",
        "skills_search",
        "skills_load",
        "search_tools",
        CALL_TOOL,
        "memory_search",
        # The prompt delegates background work proactively and collects it with
        # one short wait, so starting, checking and waiting stay bound.
        "start_async_task",
        "check_async_task",
        "wait_for_task",
        # The prompt asks for artifacts proactively.
        "create_artifact",
        # Surface the opt-in guest and its readiness without loading input schemas.
        "computer_status",
        "computer_start",
        "knowledge_lookup",
    }
)
#: Compatibility aliases do not gain visibility through usage ranking.
NEVER_FREQUENT = frozenset({"shell", "bash"})
#: Also bound: up to this many of the user's most-used other tools...
FREQUENT_TOOLS = 10
#: ...called at least this often in the last FREQUENT_DAYS days. All-time counts
#: kept tools from a month-old workflow (Serena, Playwright) on every call.
FREQUENT_MIN_USES = 20
FREQUENT_DAYS = 30

#: Shorter descriptions for third-party tools whose defaults are long (the
#: rules live in the system prompt). ``write_todos``: deepagents' 3.9k-char
#: text, which also contradicts Nova's one-item-in-progress rule.
DESCRIPTIONS = {
    "write_todos": (
        "Create or replace the task list for multi-step work: a list of todos, each "
        "with `content` and a `status` of pending, in_progress or completed. Follow "
        "the rules in <todo_management>. Never call it twice in parallel."
    ),
}

LOADED_MARKER = "Loaded tools:"
MAX_SEARCH_LIMIT = 50
MAX_QUERIES = 5
MAX_SIGNATURE_HITS = 8
MAX_ANTHROPIC_BREAKPOINTS = 4
MAX_INVENTORY_CHARS = 2_000
MAX_INVENTORY_GROUPS = 10
MAX_GROUP_CHARS = 1_000
#: Full schemas one search may list; a hit past it keeps its one-line signature.
MAX_SCHEMA_CHARS = 12_000


class RuntimeSearchInput(SearchInput):
    """Runtime inventory is injected by the graph, never supplied by the model."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    query: StrictStr = ""
    queries: list[StrictStr] = Field(default_factory=list)
    runtime: ToolRuntime


def _name(tool: Any) -> str:
    if isinstance(tool, dict):
        return tool.get("name") or tool.get("function", {}).get("name", "")
    return getattr(tool, "name", "")


def _description(tool: Any) -> str:
    if isinstance(tool, dict):
        return tool.get("description") or tool.get("function", {}).get("description", "")
    return getattr(tool, "description", "") or ""


def _alias(tool: Any) -> str:
    """An MCP tool's own name: models say ``COMPOSIO_SEARCH_TOOLS``, the registry says
    ``nova-desktop_COMPOSIO_SEARCH_TOOLS``."""
    metadata = tool.get("metadata") if isinstance(tool, dict) else getattr(tool, "metadata", None)
    server = (metadata or {}).get("nova_mcp_server")
    name = _name(tool)
    return name[len(server) + 1 :] if server and name.startswith(f"{server}_") else ""


def _full_schema(tool: Any, shown: str) -> str:
    """A tool's parameter schema as JSON, or "" when the signature already says it all."""
    if tool is None:
        return ""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    try:
        schema = convert_to_openai_tool(tool).get("function", {}).get("parameters", {})
    except (TypeError, ValueError):
        return ""
    text = json.dumps(schema, ensure_ascii=False, separators=(",", ":"), default=str)
    complete = '"description"' not in text and not any(c in shown for c in "{…")
    return "" if complete else text


def _tool_lines(hits: list[dict], schemas: dict[str, Any], *, arguments: bool) -> list[str]:
    """One entry per tool hit, with its arguments and, while there is room, its schema."""
    lines: list[str] = []
    room = MAX_SCHEMA_CHARS
    for h in hits:
        lines.append(f"- `{h['name']}`: {first_sentence(h['description'], 200)}")
        if not (arguments and h.get("signature")):
            continue
        lines.append(f"  args: {h['signature']}")
        schema = _full_schema(schemas.get(h["name"]), h["signature"])
        # The first one always fits, however large: searching its exact name must work.
        if schema and (len(schema) <= room or room == MAX_SCHEMA_CHARS):
            lines.append(f"  schema: {schema}")
            room -= len(schema)
        elif schema:
            lines.append("  (search this exact name for its full schema)")
    return lines


def _with_description(tool: BaseTool | dict, description: str) -> BaseTool | dict:
    """Copy descriptions without mutating registered objects or function schemas."""
    if isinstance(tool, dict):
        if isinstance(tool.get("function"), dict):
            return {**tool, "function": {**tool["function"], "description": description}}
        return {**tool, "description": description}
    return tool.model_copy(update={"description": description})


def loaded_capabilities(messages: list[Any]) -> set[tuple[str, str]]:
    """Typed capabilities loaded by calls and their successful structured results."""
    return set(load_records(messages))


def loaded_names(messages: list[Any]) -> set[str]:
    """Compatibility projection; binding uses typed capabilities."""
    return {name for _, name in loaded_capabilities(messages)}


def _group(names: list[str]) -> str:
    """Bounded capability groups; full member names stay behind search."""
    groups: dict[str, list[str]] = {}
    for name in sorted(names):
        prefix = name.split("_", 1)[0] if "_" in name else ""
        groups.setdefault(prefix, []).append(name)
    lines: list[str] = []
    shown = 0
    for prefix, members in groups.items():
        label = f"{prefix}_*" if prefix else "other names"
        line = f"- `{label[:80]}` ({len(members)} tools)"
        if len(lines) >= MAX_INVENTORY_GROUPS or sum(map(len, lines)) + len(line) > MAX_GROUP_CHARS:
            break
        lines.append(line)
        shown += len(members)
    if shown < len(names):
        lines.append(f"- {len(names) - shown} further tools; search to inspect.")
    return "\n".join(lines)


class _AccountingRequest:
    """Just enough of a ModelRequest for :func:`sent_tools`."""

    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)

    def override(self, **changes: Any) -> _AccountingRequest:
        return _AccountingRequest(**{**self.__dict__, **changes})


def sent_tools(tools: Sequence[Any], messages: Sequence[Any]) -> list[Any]:
    """The schemas a request binds for ``messages``: selected and trimmed as sent.

    For accounting before any request exists (``/context`` at startup), where the
    registered schemas overstate the request several times: the ``task`` tool
    alone lists every subagent (~39k chars) until this middleware trims it. The
    deferred roster is read back from the ``task`` and ``start_async_task``
    descriptions; the user's frequently used tools are left out.
    """
    from novacode_cli.agents.default_subagents.subagents import LISTED_SUBAGENTS

    def roster(name: str) -> list[str]:
        tool = next((t for t in tools if _name(t) == name), None)
        if tool is None:
            return []
        lines = _description(tool).splitlines()
        return [m.group(1) for line in lines if (m := re.match(r"^[ \t]*- ([^:\s]+):", line))]

    middleware = ToolSearchMiddleware(
        deferred_subagents={n: "" for n in roster("task") if n not in LISTED_SUBAGENTS},
        async_subagents=set(roster("start_async_task")),
    )
    middleware._frequent = set()
    request = _AccountingRequest(
        tools=list(tools),
        messages=list(messages),
        system_message=SystemMessage(""),
        state={},
        model=None,
        model_settings={},
    )
    return list(middleware._apply(request).tools)  # type: ignore[arg-type]


class ToolSearchMiddleware(AgentMiddleware):
    """Bind core + frequent + loaded tools; ``search_tools`` loads the rest."""

    def __init__(
        self,
        *,
        deferred_subagents: dict[str, str] | None = None,
        async_subagents: set[str] | None = None,
        skills: RefreshingSkillsMiddleware | None = None,
        mcp: MCPMiddleware | None = None,
    ) -> None:
        """``deferred_subagents``: name -> description, hidden from ``task`` until found."""
        super().__init__()
        self._deferred_subagents = deferred_subagents or {}
        self._async_subagents = async_subagents or set()
        self._skills = skills
        self._mcp = mcp
        self._frequent: set[str] | None = None  # read once, then frozen
        self._warmed: tuple[str, ...] | None = None
        self._synonyms_failed = False
        self._portable_routes: set[tuple[str, str]] = set()
        self.tools = [
            StructuredTool.from_function(
                func=self._search,
                coroutine=self._asearch,
                name="search_tools",
                args_schema=RuntimeSearchInput,
                response_format="content_and_artifact",
                description=(
                    "Find tools/subagents by capability, exact or partial name (a server's "
                    "prefix is optional), wildcard (`github_*`) or regex (`re:^git_.*`). "
                    "Searches names, descriptions and parameters. query='*' browses; limit "
                    "and offset page results. Each hit lists its arguments (* = required). "
                    "If unsure of the wording, send other phrasings in `queries` "
                    "(synonyms, verbs): one call searches all of them. "
                    "Run a found tool with call_tool (inside eval: tools.call, or mcp.call "
                    "for MCP tools); approvals still apply."
                ),
            ),
            build_call_tool(),
        ]

    def _with_late(self, tools: Sequence[Any]) -> list[Any]:
        """``tools`` plus those of MCP servers that connected after the graph was built."""
        names = {_name(tool) for tool in tools}
        late = self._mcp.tools if self._mcp else ()
        return [*tools, *(tool for tool in late if tool.name not in names)]

    @staticmethod
    def _discovery_tools(tools, *, browsing: bool) -> list[Any]:
        trusted = trusted_browser_servers() if browsing else frozenset()
        return [
            tool
            for tool in tools
            if _name(tool) not in {"", CALL_TOOL}
            and (
                not browsing
                or browser_tool_allowed(
                    _name(tool),
                    metadata=tool.get("metadata")
                    if isinstance(tool, dict)
                    else getattr(tool, "metadata", None),
                    trusted_servers=trusted,
                )
            )
        ]

    def _catalog_for(self, tools: Sequence[Any]) -> list[dict]:
        """Discovery metadata belongs to this invocation's current inventory."""
        from novacode_cli.shell.tool_surface import execution_tools

        browsing = browser_mode_enabled()
        visible = self._discovery_tools(execution_tools(list(tools)), browsing=browsing)
        return [
            {
                "name": _name(tool),
                "description": _description(tool),
                "kind": "tool",
                "parameters": parameter_text(tool),
                "signature": signature(tool),
                "alias": _alias(tool),
                "synonyms": synonyms_for(_name(tool), _description(tool)),
            }
            for tool in sorted(visible, key=_name)
        ] + [
            {
                "name": name,
                "description": description,
                "kind": "subagent",
                "synonyms": synonyms_for(name, description),
            }
            for name, description in sorted(self._deferred_subagents.items())
            if not browsing
        ]

    @staticmethod
    def _schemas(tools: dict[str, Any]) -> dict[str, Any] | None:
        """Tools whose full schemas a result should list: none when ``eval`` describes them."""
        from novacode_cli.config.nova_config import live_code_mode_enabled

        return None if "eval" in tools and live_code_mode_enabled() else tools

    def _warm(self, tools: Sequence[Any], model: Any = None) -> None:  # noqa: ANN401
        """Build the search index in the background, once per inventory.

        The first search otherwise pays for it: ~1 s with a few hundred MCP tools.
        The index is cached by content, so a differing catalog at search time just
        misses the cache and builds as before. With a *model*, tools that have no
        saved synonyms get them written now, so later searches find them by the
        words people use; the index is then rebuilt with them.
        """
        names = tuple(sorted(_name(tool) for tool in tools))
        if names == self._warmed:
            return
        self._warmed = names

        def build() -> None:
            try:
                catalog = self._catalog_for(list(tools))
                get_index(catalog)
                if model is not None and not self._synonyms_failed:
                    self._write_synonyms(model, catalog, tools)
            except Exception:  # noqa: BLE001 - warming is an optimization only
                logger.debug("Tool index warm-up failed", exc_info=True)

        threading.Thread(target=build, name="nova-tool-index", daemon=True).start()

    def _write_synonyms(self, model: Any, catalog: list[dict], tools: Sequence[Any]) -> None:  # noqa: ANN401
        """Have a model write synonyms for tools that lack them, then reindex."""
        from novacode_cli.config.nova_config import live_tool_synonyms_enabled

        todo = missing(catalog)
        if not todo or not live_tool_synonyms_enabled():
            return
        try:  # the configured subagent model is the cheaper choice, when there is one
            from novacode_cli.config.model_create import build_role_model

            writer = build_role_model("subagent") or model
        except Exception:  # noqa: BLE001
            writer = model
        if generate(writer, todo):
            get_index(self._catalog_for(list(tools)))
        else:
            self._synonyms_failed = True  # do not spend a model call per inventory change

    def _search(
        self,
        query: str,
        runtime: ToolRuntime,
        limit: int = 5,
        offset: int = 0,
        queries: list[str] | None = None,
    ) -> tuple[str, dict]:
        """Use the owning run's inventory, including its activated skill aliases."""
        tools = {_name(tool): tool for tool in self._with_late(runtime.tools)}
        if self._skills is not None:
            resolved = self._skills._resolve_tools(runtime.state.get("messages", []), runtime)
            for name, tool in resolved.items():
                tools.setdefault(name, tool)
        return self._tool_search(
            query,
            limit,
            offset,
            catalog=self._catalog_for(list(tools.values())),
            queries=queries,
            schemas=self._schemas(tools),
        )

    async def _asearch(
        self,
        query: str,
        runtime: ToolRuntime,
        limit: int = 5,
        offset: int = 0,
        queries: list[str] | None = None,
    ) -> tuple[str, dict]:
        """Resolve async skill aliases in the same invocation context."""
        tools = {_name(tool): tool for tool in self._with_late(runtime.tools)}
        if self._skills is not None:
            resolved = await self._skills._aresolve_tools(
                runtime.state.get("messages", []), runtime
            )
            for name, tool in resolved.items():
                tools.setdefault(name, tool)
        return self._tool_search(
            query,
            limit,
            offset,
            catalog=self._catalog_for(list(tools.values())),
            queries=queries,
            schemas=self._schemas(tools),
        )

    #: ``re:<pattern>`` (or ``regex:``) matches names, descriptions and parameters by regex.
    _REGEX_QUERY = re.compile(r"\s*re(?:gex)?:\s*(.+)", re.IGNORECASE | re.DOTALL)

    @staticmethod
    def _labels(item: dict) -> set[str]:
        """The names an entry answers to: its registered name and an MCP tool's own name."""
        return {n.casefold() for n in (item["name"], item.get("alias") or "") if n}

    @staticmethod
    def _search_matches(query: str, catalog: list[dict]) -> list[dict]:
        """Rank the full catalog: exact names, then partial and fuzzy names, then meaning.

        An identifier (``COMPOSIO_MULTI_EXECUTE_TOOL``, ``github.create_issue``) names a
        tool, so it matches by name only: its words would otherwise pull in unrelated
        tools whose descriptions happen to say "search" or "tool".
        """
        regex = ToolSearchMiddleware._REGEX_QUERY.fullmatch(query)
        if regex:
            return regex_matches(catalog, regex.group(1).strip())
        labels = ToolSearchMiddleware._labels
        tokens = re.findall(r"[\w.:-]+", query.casefold())
        names = {n for item in catalog for n in labels(item)}
        exact = [item for item in catalog if labels(item) & set(tokens)]
        patterns = [
            word.strip("`\"'") for word in re.split(r"[,\s]+", query.casefold()) if "*" in word
        ]
        if patterns:
            return [
                item
                for item in catalog
                if item in exact
                or any(fnmatchcase(n, pattern) for n in labels(item) for pattern in patterns)
            ]
        if tokens and set(tokens) <= names:
            return exact
        normalized = re.sub(r"[^\w]+|_", " ", query.casefold()).strip()
        partial = [
            item
            for item in catalog
            if normalized
            and any(normalized in re.sub(r"[^\w]+|_", " ", n).strip() for n in labels(item))
        ]
        # A ratio of 0.8 needs lengths within 2/3 of each other; difflib would reject the
        # rest one by one (~10 ms per 600 names), so only the plausible names go to it.
        folded = query.casefold()
        plausible = sorted(n for n in names if 2 * len(folded) <= 3 * len(n) <= 4.5 * len(folded))
        fuzzy_names = set(get_close_matches(folded, plausible, n=3, cutoff=0.8))
        fuzzy = [item for item in catalog if labels(item) & fuzzy_names]
        if len(query.split()) == 1 and re.search(r"[_.:/]", query):
            return list({(i["kind"], i["name"]): i for i in [*exact, *partial, *fuzzy]}.values())
        try:
            ranked = [
                item
                for item, cosine, bm25 in get_index(catalog).search(query, k=len(catalog))
                if bm25 > 0 or cosine >= MIN_COSINE
            ]
        except Exception:  # noqa: BLE001 - discovery still works without the optional index
            logger.debug("Tool retrieval index unavailable; using lexical search", exc_info=True)
            ranked = [
                item
                for item in catalog
                if set(tokens)
                & set(
                    re.findall(
                        r"[\w]+",
                        (
                            item["name"]
                            + " "
                            + item["description"]
                            + " "
                            + item.get("parameters", "")
                        ).casefold(),
                    )
                )
            ]
        hits: dict[tuple[str, str], dict] = {}
        for item in [*exact, *partial, *fuzzy, *ranked]:
            hits.setdefault((item["kind"], item["name"]), item)
        return list(hits.values())

    @staticmethod
    def _fuse(lists: list[list[dict]]) -> list[dict]:
        """One ranking from several: a hit several phrasings find comes first.

        Reciprocal rank fusion, as the index uses for words and meaning. One list
        is returned as it is, so a single query behaves exactly as before.
        """
        if len(lists) == 1:
            return lists[0]
        score: dict[tuple[str, str], float] = {}
        first: dict[tuple[str, str], dict] = {}
        for matches in lists:
            for rank, item in enumerate(matches):
                key = (item["kind"], item["name"])
                first.setdefault(key, item)
                score[key] = score.get(key, 0.0) + 1 / (60 + rank)
        return [first[key] for key in sorted(score, key=lambda k: -score[k])]

    @staticmethod
    def _near(query: str, catalog: list[dict]) -> list[str]:
        """Real names closest to a query that found nothing, for a "did you mean"."""
        by_label = {n: item["name"] for item in catalog for n in ToolSearchMiddleware._labels(item)}
        close = get_close_matches(query.casefold().strip(), sorted(by_label), n=3, cutoff=0.5)
        return list(dict.fromkeys(by_label[n] for n in close))

    def _tool_search(
        self,
        query: str,
        limit: int = 5,
        offset: int = 0,
        *,
        catalog: list[dict],
        queries: list[str] | None = None,
        schemas: dict[str, Any] | None = None,
    ) -> tuple[str, dict]:
        """Find and load available tools and subagents.

        Args:
            query: A capability, exact or partial names, a wildcard, or ``re:<regex>``;
                '*' lists everything.
            queries: More phrasings of the same need; hits found by several rank first.
            limit: Results per page (1-50).
            offset: Number of matches to skip to reach another page.
            catalog: Metadata from the owning invocation's current tool inventory.
            schemas: Tools by name, to list the full schema a signature abbreviates.
        """
        if not 1 <= limit <= MAX_SEARCH_LIMIT or offset < 0:
            message = "limit must be between 1 and 50, and offset must be nonnegative."
            raise ValueError(message)
        asked = list(dict.fromkeys(q.strip() for q in [query, *(queries or [])] if q.strip()))
        if len(asked) > MAX_QUERIES:
            return f"Send at most {MAX_QUERIES} queries at once.", {}
        query = " | ".join(asked)
        if not query:
            return (
                "Enter a capability or tool name, or use query='*' to browse all available tools."
            ), {}
        if not catalog:
            return "No tools are currently registered for discovery.", {}
        try:
            matches = self._fuse([self._search_matches(q, catalog) for q in asked])
        except (ValueError, re.error, TimeoutError) as exc:
            return f"Tool search failed: {exc}", {}
        if not matches:
            near = self._near(query, catalog)
            closest = f" Closest names: {', '.join(f'`{n}`' for n in near)}." if near else ""
            return (
                f"No registered tools match {query!r}.{closest} "
                "Describe what you need in words, or use query='*' to browse."
            ), {}
        hits = matches[offset : offset + limit]
        if not hits:
            return (
                f"There are {len(matches)} matches. Retry with offset smaller than {len(matches)}."
            ), {}
        tools = [h for h in hits if h["kind"] == "tool"]
        agents = [h for h in hits if h["kind"] == "subagent"]
        # Arguments let a hit be called without a describe; a long browse would bloat.
        lines = _tool_lines(tools, schemas or {}, arguments=len(hits) <= MAX_SIGNATURE_HITS)
        for agent in agents:
            name = agent["name"]
            dispatch = "start_async_task" if name in self._async_subagents else "task"
            lines.append(
                f'- subagent `{name}` (use `{dispatch}(subagent_type="{name}")`): '
                f"{first_sentence(agent['description'], 200)}"
            )
        loaded = ", ".join(h["name"] for h in hits)
        result = f"{LOADED_MARKER} {loaded}\n" + "\n".join(lines)
        if offset or len(matches) > len(hits):
            result += f"\nShowing {offset + 1}-{offset + len(hits)} of {len(matches)} matches."
            if offset + len(hits) < len(matches):
                result += (
                    f" Continue with the same query, limit={limit}, offset={offset + len(hits)}."
                )
        return result, {
            LOAD_RECORD: {
                "version": 1,
                "capabilities": [
                    {"kind": h["kind"], "name": h["name"], "signature": h.get("signature", "")}
                    for h in hits
                ],
            }
        }

    # ── binding ────────────────────────────────────────────────────────────

    async def _read_frequent(self, request: ModelRequest) -> None:
        """Rank tools by recent use: Hermes's per-session ``tool_history``."""
        if self._frequent is not None:
            return
        self._frequent = set()
        store = getattr(request.runtime, "store", None)
        if store is None:
            return
        since = time.time() - FREQUENT_DAYS * 86400
        uses: dict[str, int] = {}
        try:
            spaces = await store.alist_namespaces(
                prefix=("nova",), suffix=("tool_history",), limit=1000
            )
            # Filtered here too: Nova's stdlib fallback store ignores prefix/suffix.
            for space in (s for s in spaces if s[:1] == ("nova",) and s[-1:] == ("tool_history",)):
                item = await store.aget(space, "history")
                for entry in ((item.value or {}).get("entries") or []) if item else []:
                    name = entry.get("tool")
                    if name and float(entry.get("timestamp") or 0) >= since:
                        uses[name] = uses.get(name, 0) + 1
        except Exception:  # noqa: BLE001 — ranking is a nicety, never break a turn
            logger.debug("tool_history unavailable", exc_info=True)
            return
        ranked = sorted(
            (n for n in uses if n not in CORE_TOOLS and n not in NEVER_FREQUENT),
            key=lambda n: (-uses[n], n),
        )
        self._frequent = {n for n in ranked[:FREQUENT_TOOLS] if uses[n] >= FREQUENT_MIN_USES}

    def _trim_task(self, tool: Any, hidden: list[str]) -> Any:
        """Drop hidden subagents from the ``task`` description (a request-local copy).

        One pass over the description's lines: with the whole roster deferred
        (~90 names) a per-name regex would rescan the whole string 90 times on
        every model call. Matching the ``- name:`` prefix keeps the agent name
        authoritative even when a description contains regex metacharacters.
        """
        hidden_set = set(hidden)
        kept: list[str] = []
        skip_lines = 0
        for line in _description(tool).splitlines():
            if skip_lines:
                skip_lines -= 1
                continue
            match = re.match(r"^[ \t]*- ([^:]+):", line)
            if match and match.group(1).strip() in hidden_set:
                name = match.group(1).strip()
                # deepagents inserts each source description verbatim after
                # the roster heading. Remove its complete block, not just line 1.
                skip_lines = max(0, len(self._deferred_subagents[name].splitlines()) - 1)
                continue
            kept.append(line)
        text = "\n".join(kept)
        text += (
            f"\n\n{len(hidden)} more specialist subagents are not listed here: "
            "`search_tools` finds them by what they do."
        )
        return _with_description(tool, text)

    def _compact_async_roster(self, tool: Any) -> Any:
        """One line per agent in ``start_async_task``'s roster (a request-local copy).

        deepagents lists each async agent with its whole description, "Use this
        agent when:" bullets included (~6.5k chars for 13 agents). The names and
        first sentences keep proactive delegation possible; ``search_tools``
        returns any agent's full description.
        """
        lines, in_roster = [], False
        for line in _description(tool).splitlines():
            if line.startswith("Available async agent types"):
                in_roster = True
                lines.append(line)
                continue
            if in_roster and line.startswith("#"):
                in_roster = False
                lines.append("")
            if not in_roster:
                lines.append(line)
                continue
            match = re.match(r"^- ([^:\s]+): (.*)", line)
            if match and match.group(1) in self._async_subagents:
                lines.append(f"- {match.group(1)}: {first_sentence(match.group(2), 160)}")
        return _with_description(tool, "\n".join(lines))

    def _shorten(self, tool: Any, hidden: list[str]) -> Any:
        """The request-local copy of a bound tool with its description trimmed."""
        name = _name(tool)
        if name == "task" and hidden:
            return self._trim_task(tool, hidden)
        if name == "start_async_task" and self._async_subagents:
            return self._compact_async_roster(tool)
        if name in DESCRIPTIONS:
            return _with_description(tool, DESCRIPTIONS[name])
        return tool

    def _apply(self, request: ModelRequest) -> ModelRequest:
        from novacode_cli.config.nova_config import live_code_mode_enabled
        from novacode_cli.shell.tool_surface import execution_tools

        request = request.override(tools=execution_tools(request.tools))

        if any(_name(t) == "eval" for t in request.tools) and live_code_mode_enabled():
            from novacode_cli.agents.code_mode import code_mode_surface

            # Provider search must never reintroduce the host-only inventory.
            return request.override(tools=code_mode_surface(request.tools))
        self._warm(request.tools, request.model)
        # With call_tool on offer the list stays fixed; found tools run through it.
        dispatch = any(_name(tool) == CALL_TOOL for tool in request.tools)
        loaded = (
            set()
            if dispatch
            else {name for kind, name in loaded_capabilities(request.messages) if kind == "tool"}
        )
        # Skill snapshots activate their optional schemas without a second search.
        # Ordinary registered tools remain independently searchable.
        for message in request.messages:
            extra = getattr(message, "additional_kwargs", {})
            snapshot = extra.get("skill", {}) if extra.get("lc_source") == "pinned_skill" else {}
            if (
                isinstance(message, ToolMessage)
                and message.name == "skills_load"
                and message.status != "error"
                and isinstance(message.artifact, dict)
            ):
                snapshot = message.artifact.get("skill", {})
            if isinstance(snapshot, dict):
                include = snapshot.get("include_tools", [])
                if isinstance(include, list):
                    loaded.update(name for name in include if isinstance(name, str))
        keep = set(CORE_TOOLS) | (self._frequent or set()) | loaded
        keep.update(
            _name(tool)
            for tool in request.tools
            if (getattr(tool, "metadata", None) or {}).get("_nova_skill_active")
        )
        # Serena mode binds every remaining schema directly: the mode's whole
        # point is that the MCP toolset IS the toolset, nothing sits behind a
        # search step.
        from novacode_cli.agents.profiles import active_profile

        serena = serena_mode_enabled()
        if serena:
            keep.update(_name(tool) for tool in request.tools)
        elif active_profile() == "serena":
            # The agent Serena keeps every tool, but her symbol tools are her main
            # instruments: bind those directly and leave the rest on demand.
            keep.update(
                _name(tool)
                for tool in request.tools
                if str((getattr(tool, "metadata", None) or {}).get("nova_mcp_server", ""))
                .lower()
                .startswith("serena")
            )
        bound: list[Any] = []
        deferred: list[Any] = []
        for tool in sorted(request.tools, key=_name):
            (bound if _name(tool) in keep else deferred).append(tool)
        if not deferred:
            bound = [tool for tool in bound if _name(tool) != CALL_TOOL]
        browsing = browser_mode_enabled()
        # Search results carry specialist details; discovery never rewrites task's schema.
        hidden = [] if (browsing or serena) else sorted(self._deferred_subagents)
        bound = [self._shorten(t, hidden) for t in bound]
        if serena:
            # Everything visible is meant to be bound; no "load on demand" note.
            return self._native(request.override(tools=bound), request.tools)
        optional_names = [
            _name(tool) for tool in request.tools if _name(tool) and _name(tool) not in CORE_TOOLS
        ]
        if not optional_names and not hidden:
            return self._native(request.override(tools=bound), request.tools)
        note = (
            "\n\n## More tools (load on demand)\n\n"
            f"{len(optional_names)} optional tools and "
            f"{0 if browsing else len(self._deferred_subagents)} "
            "specialist subagents are searchable. Capability groups:\n"
            f"{_group(optional_names)}\n\n"
            'Call search_tools("<capability>") or use exact names. query="*" browses; '
            f'wildcards such as "{"*snapshot*" if browsing else "playwright_*"}", '
            "limit and offset inspect further results. "
            'A "re:<pattern>" query matches by regex. '
            + (
                "Run a found tool with call_tool(name, arguments); it is not added to your "
                "tool list. "
                if dispatch
                else "Search loads schemas, not permission. "
            )
            + "Normal approvals and execution policy still apply. "
            "Never guess arguments: search first."
        )[:MAX_INVENTORY_CHARS]
        blocks = (
            [dict(block) for block in request.system_message.content_blocks]
            if request.system_message
            else []
        )
        return self._native(
            request.override(
                tools=bound,
                system_message=SystemMessage(content=[*blocks, {"type": "text", "text": note}]),
            ),
            request.tools,
        )

    @staticmethod
    def _route_key(request: ModelRequest) -> tuple[str, str]:
        metadata = getattr(request.model, "metadata", None) or {}
        return str(metadata.get("nova_provider", "")), str(metadata.get("nova_model", ""))

    def _native(self, request: ModelRequest, inventory: Sequence[Any]) -> ModelRequest:
        """Keep native authorized inventories stable; portable routes bind discovered tools."""
        if self._route_key(request) in self._portable_routes:
            return request
        route = native_tool_search(request.model)
        settings = dict(request.model_settings or {})
        if route == "anthropic":
            blocks = [m.content for m in request.messages]
            if request.system_message:
                blocks.append(request.system_message.content)
            explicit = breakpoint_count(blocks)
            explicit += sum(
                breakpoint_count(t if isinstance(t, dict) else getattr(t, "extras", None))
                for t in inventory
            )
            if explicit < MAX_ANTHROPIC_BREAKPOINTS:
                settings.setdefault("cache_control", {"type": "ephemeral"})
        if not route:
            return request.override(model_settings=settings)
        from langchain_core.utils.function_calling import convert_to_openai_tool

        always = CORE_TOOLS | (self._frequent or set())
        tools = []
        hidden = [] if browser_mode_enabled() else sorted(self._deferred_subagents)
        for tool in sorted(inventory, key=_name):
            if _name(tool) == CALL_TOOL:  # the provider loads found tools itself
                continue
            if route == "anthropic" and _name(tool) == REGEX_TOOL:
                continue
            shortened = self._shorten(tool, hidden)
            if not isinstance(shortened, dict):
                extras = {**(getattr(shortened, "extras", None) or {})}
                extras["defer_loading"] = _name(tool) not in always
                tools.append(shortened.model_copy(update={"extras": extras}))
                continue
            definition = convert_to_openai_tool(shortened)
            if "function" in definition:
                definition = {**definition, "defer_loading": _name(tool) not in always}
            tools.append(definition)
        if route == "anthropic":
            tools.append({"type": REGEX_TOOL, "name": "tool_search_tool_regex"})
        else:
            tools.append({"type": "tool_search"})
        return request.override(tools=tools, model_settings=settings)

    def _send(self, request: ModelRequest, handler: Callable) -> Any:  # noqa: ANN401
        sent = as_dispatched(self._apply(request))
        return translate_calls(handler(sent), sent, self._with_late(request.tools))

    async def _asend(self, request: ModelRequest, handler: Callable) -> Any:  # noqa: ANN401
        sent = as_dispatched(self._apply(request))
        return translate_calls(await handler(sent), sent, self._with_late(request.tools))

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Bind only core, frequent and loaded tools (sync: no usage ranking)."""
        if self._frequent is None:
            self._frequent = set()
        try:
            return self._send(request, handler)
        except Exception as exc:
            if (
                self._route_key(request) in self._portable_routes
                or not (
                    native_tool_search(request.model)
                    or public_provider(request.model) == "anthropic"
                )
                or not unsupported_native_feature(exc)
            ):
                raise
            self._portable_routes.add(self._route_key(request))
            return self._send(request, handler)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Bind only core, frequent and loaded tools."""
        await self._read_frequent(request)
        try:
            return await self._asend(request, handler)
        except Exception as exc:
            if (
                self._route_key(request) in self._portable_routes
                or not (
                    native_tool_search(request.model)
                    or public_provider(request.model) == "anthropic"
                )
                or not unsupported_native_feature(exc)
            ):
                raise
            self._portable_routes.add(self._route_key(request))
            return await self._asend(request, handler)
