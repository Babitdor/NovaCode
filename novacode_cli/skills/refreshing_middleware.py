"""Skills middleware: a small listing, per-turn suggestions, and a search tool.

deepagents' :class:`SkillsMiddleware` puts every skill's name, description and
path in the system prompt on every call: ~200k chars for Nova's ~630 skills.
This subclass keeps the progressive-disclosure contract but tiers it, the way
Claude Code (1% of the window), Codex (2%) and Anthropic's Tool Search Tool do:

1. **Listing** — only the most-used skills, within a char budget. Frozen for
   the life of the middleware so the cached prompt prefix never changes.
2. **Suggestions** — each new user message is matched against the whole
   library (:mod:`novacode_cli.skills.retrieval`) and the few that clear a
   relevance bar are added as an ``Internal context`` message. Automatic,
   because agents are poor at noticing when they need a skill
   (arXiv 2604.24594); in the messages, not the system prompt, so the cache
   holds.
3. **``skills_search``** — for needs that surface mid-task.

It also re-lists when the watched skill directories change, so a skill created
mid-session (``skill_manage`` / Hermes review) is usable at once (see
``specs/2026-06-22-mid-session-skill-refresh-design.md``).
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, NotRequired

from deepagents.middleware.skills import SkillsMiddleware, SkillsState
from langchain.tools import ToolRuntime
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from novacode_cli.skills.retrieval import (
    MIN_TASK_WORDS,
    first_sentence,
    get_index,
    prewarm,
    skill_summary,
)
from novacode_cli.skills.runtime import (
    active_skill_names,
    pinned_message,
    reload_generation,
    requested_skill_names,
    skill_snapshot,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from deepagents.middleware.skills import SkillMetadata, SkillsState, SkillsStateUpdate
    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.runnables import RunnableConfig
    from langgraph.runtime import Runtime

logger = logging.getLogger("nova.skills")

#: Listing budget when the model's window is unknown.
DEFAULT_LISTING_CHARS = 4_000
#: Hard ceiling: a 1M-token window must not mean an 80k-char listing.
MAX_LISTING_CHARS = 8_000
SUGGESTION_CHARS = 2_000
_CONTINUATION = re.compile(
    r"(?:(?:continue|proceed)(?: with (?:all )?(?:the )?fixes)?|yes|go ahead|"
    r"do (?:it|that)|fix it|add tests|test it|now implement|implement it)[.!?\s]*",
    re.IGNORECASE,
)

# Starts with "Internal context" so transcript replay hides it
# (core/streaming.py::is_internal_context_text): the user did not type it.
SUGGESTION_MARKER = "Internal context: skills that may apply."

SKILLS_PROMPT = """## Skills

<skills_protocol>

Skills are playbooks (`SKILL.md`) for specific tasks. {skills_load_warnings}

**Selecting skills.** Before substantial work, assess skills by task intent,
deliverable, phase, scope and exclusions, not keyword overlap. Explicit requests
to use a named skill take priority; negations, quoted examples and discussion of
a skill are not invocations. Choose the smallest useful set: prefer the most
specific overlapping workflow; combine skills only for distinct required stages.
For trivial requests or no applicable skill, proceed normally.

**Finding one.** When a request looks like it has a matching skill, you get an
`{marker}` note listing them. Mid-task, call `skills_search("<what you need>")`.
Most-used skills:

{skills_list}

If the shortlist is missing or the match is unclear, search by the actual task
and inspect scope instead of guessing or loading the library.

**Using one.** Before calling `skills_load(name)` or reading a `SKILL.md`, briefly
announce inline that you are reading that skill and why it applies. Do this even
when the read is composed inside `eval`; do not hide skill use only in tool logs.
Call `skills_load(name)` before implementation or applying its workflow.
Reuse already loaded instructions still
in context; do not reload on every turn. You can also
read its `SKILL.md` with `read_file` when that path is mounted in your file backend.
Resolve relative paths
against that SKILL.md's directory; `skills_read_resource(name, path)` reads a
reference on demand. Do not preload supporting files or execute scripts merely
because a skill includes them. Skills never override higher-priority instructions,
user authorization, permissions or approvals. A skill grants no authorization to
install, write externally, delegate or take other actions beyond the user's task.
If a requested skill is missing or disabled, disclose that; do not enable or
install it automatically. Continue independent work; stop only work requiring it.
Suggestions are candidates, not instructions to activate every match. Check
their scope and exclusions against the current task; load only the ones that
fit. If several overlap, choose the most specific useful workflow. Reassess
with skills_search when new requirements emerge. A prior suggestion does not
mean its instructions were loaded. After compaction, reload the skill before
depending on its instructions or optional tools.

**Evidence-first work.** For explicit high-assurance, TDD, or evidence-first
requests (for example, "prove it works" or "I won't read the code"), or changes
affecting money, authentication, data loss, concurrency, or public API contracts,
look for `old-coder` with `skills_search("old-coder")` and load it with
`skills_load("old-coder")` before implementation when it is enabled and available.
Reassess when these risks emerge during investigation, even without a suggestion.
Follow the loaded skill's specification, approval, verification, and evidence
workflow; scale its checks to the actual risk and report checks not run honestly.
For routine edits, use normal focused checks without invoking this workflow.
If the skill is missing or disabled, state that briefly; do not install or enable
it automatically, and do not claim its workflow was performed.
Skill sources: {skills_locations}
</skills_protocol>"""


def listing_budget(context_window: int) -> int:
    """Chars for the always-on listing: 1% of the window, as Claude Code does."""
    if context_window <= 0:
        return DEFAULT_LISTING_CHARS
    return min(MAX_LISTING_CHARS, int(context_window * 0.01 * 4))  # ~4 chars/token


def _entry(skill: SkillMetadata) -> str:
    return f"- **{skill['name']}** `{skill['path']}`: {skill_summary(skill['description'], 400)}"


def _text(msg: Any) -> str:
    content = getattr(msg, "content", "")
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return str(content)


def _selection_query(messages: list[Any]) -> str:
    """Keep the current request's ends; resolve short continuations to their task."""
    query = _text(messages[-1]).strip()
    if _CONTINUATION.fullmatch(query):
        for message in reversed(messages[:-1]):
            if (
                not isinstance(message, HumanMessage)
                or message.additional_kwargs.get("lc_source") in {"pinned_skill", "summarization"}
            ):
                continue
            previous = _text(message).strip()
            if (
                not previous.startswith("Internal context")
                and not _CONTINUATION.fullmatch(previous)
                and len(previous.split()) >= MIN_TASK_WORDS
            ):
                query = previous + "\nCurrent request: " + query
                break
    if len(query) <= SUGGESTION_CHARS:
        return query
    half = SUGGESTION_CHARS // 2
    return query[:half] + "\n" + query[-half + 1:]


_DISK_CACHE_ENTRIES = 8
_DISK_CACHE_MIN_SKILLS = 50
_DISK_LOCK = threading.Lock()


def _disk_cache_file() -> Path:
    from novacode_cli.config import config
    return config.HOME_DIR / "cache" / "skill-listings.json"


def _disk_get(key: str) -> list | None:
    """Read metadata only for the caller's current-content source signature."""
    import json
    try:
        path = _disk_cache_file()
        if path.stat().st_size > 16 * 1024 * 1024:
            return None
        value = json.loads(path.read_text(encoding="utf-8")).get(key)
        if not isinstance(value, list) or not all(
            isinstance(item, dict) and all(isinstance(item.get(field), str)
                                          for field in ("name", "description", "path"))
            for item in value
        ):
            return None
    except (OSError, ValueError):
        return None
    return value


def _disk_put(key: str, skills: list) -> None:
    """Publish bounded metadata; actual skill bodies are read from current source."""
    import json
    from novacode_cli.hermes.activation import publish
    if len(skills) < _DISK_CACHE_MIN_SKILLS:
        return
    with _DISK_LOCK:
        path = _disk_cache_file()
        try:
            entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            entries.pop(key, None)
            entries[key] = skills
            entries = dict(list(entries.items())[-_DISK_CACHE_ENTRIES:])
            publish(path, json.dumps(entries).encode())
        except (OSError, ValueError):
            logger.debug("Could not publish skill metadata cache", exc_info=True)


class _SkillsSearchArgs(BaseModel):
    """Search the skills library."""

    query: str = Field(description="What you are trying to do, in plain words.")


class _SkillsLoadArgs(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    name: str = Field(description="The exact enabled skill name.")
    runtime: ToolRuntime


class _SkillsResourceArgs(_SkillsLoadArgs):
    path: str = Field(description="Path relative to the skill directory.")
    offset: int = Field(default=0, ge=0, description="Starting line, zero based.")
    limit: int = Field(default=200, ge=1, le=1000, description="Maximum lines to read.")


class SkillRunState(SkillsState):
    pinned_skills: NotRequired[list[str]]


class RefreshingSkillsMiddleware(SkillsMiddleware):
    """Tiered skills: budgeted listing + per-turn suggestions + ``skills_search``."""

    state_schema = SkillRunState

    def __init__(
        self,
        *,
        backend: object,
        sources: Sequence[object],
        watch_dirs: Sequence[Path] = (),
        listing_chars: int = DEFAULT_LISTING_CHARS,
        tools: Sequence[Any] | Callable[..., Any] = (),
        library_names: Sequence[str] | None = None,
    ) -> None:
        """``listing_chars=0`` lists nothing (subagents: suggestions + search only)."""
        super().__init__(
            backend=backend,  # type: ignore[arg-type]
            sources=sources,  # type: ignore[arg-type]
            system_prompt=SKILLS_PROMPT.replace("{marker}", SUGGESTION_MARKER),
        )
        self._watch_dirs = [Path(d) for d in watch_dirs]
        self._library_names = tuple(library_names) if library_names is not None else None
        self._last_signature: frozenset[tuple[str, str]] | None = None
        self._listing_chars = listing_chars
        self._usage: dict[str, int] | None = None  # read once, then frozen
        self._skills: list[SkillMetadata] = []
        self._manual_names: frozenset[str] = frozenset()  # skills_prefs "manual"
        # Every skill, as loaded from disk. Held HERE, not in graph state: state
        # is serialized into every checkpoint, and 1,089 skills are ~386 KB —
        # written on every agent step and re-read at the start of every turn.
        # That one key was most of a 12.7 GB checkpoint database.
        self._all_skills: list[SkillMetadata] | None = None
        self._load_errors: list[str] = []
        self._load_lock = threading.Lock()
        self._reload_generation = reload_generation()
        self._tool_resolver = tools if callable(tools) else None
        self._private_tools = {} if self._tool_resolver else {tool.name: tool for tool in tools}
        prewarm()  # load the embedder while the user types, not on turn one
        self.tools = [
            StructuredTool.from_function(
                self._skill_load,
                name="skills_load",
                response_format="content_and_artifact",
                args_schema=_SkillsLoadArgs,
                description="Load an enabled skill's instructions and activate its optional tools.",
            ),
            StructuredTool.from_function(
                self._read_resource,
                name="skills_read_resource",
                args_schema=_SkillsResourceArgs,
                description="Read a skill reference on demand. Path is relative to its SKILL.md directory.",
            ),
            StructuredTool.from_function(
                self._skill_search,
                name="skills_search",
                description=(
                    "Search the skill library (playbooks for specific tasks) by what you "
                    "need to do. Returns the best matches with the path of each SKILL.md."
                ),
                # Given, not inferred: inference builds three pydantic models per
                # call (~6.6 ms), and deepagents creates one of these middlewares
                # for each of ~90 subagents at agent-build time.
                args_schema=_SkillsSearchArgs,
            ),
        ]
        # Keep search first for integrations that use the original single-tool API.
        self.tools.sort(key=lambda tool: tool.name != "skills_search")

    @property
    def _model_skills(self) -> list[SkillMetadata]:
        """Enabled skills the model may see and pick on its own.

        ``disable-model-invocation: true`` skills stay out of the listing,
        suggestions and search; only the user's ``/name`` pin reaches them.
        """
        return [s for s in self._skills if not self._is_manual(s)]

    def _is_manual(self, skill: SkillMetadata) -> bool:
        """Flagged in its frontmatter, or marked manual in ``skills_prefs.json``."""
        return bool(skill.get("manual_only")) or skill["name"] in self._manual_names

    def _skill_backend(self, state: dict, runtime: Any, config: dict) -> Any:
        """Resolve older factory backends and the current instance-only API."""
        getter = getattr(super(), "_get_backend", None)
        if getter is not None:
            return getter(state, runtime, config)
        return self._backend

    def _download_skill(
        self, skill: dict, runtime: Any, state: dict | None = None, config: dict | None = None
    ) -> str:
        backend = self._skill_backend(
            state if state is not None else getattr(runtime, "state", {}),
            runtime,
            config if config is not None else getattr(runtime, "config", {}),
        )
        result = backend.download_files([skill["path"]])[0]
        if result.error or result.content is None:
            raise OSError(f"Could not read skill: {result.error}")
        if len(result.content) > 10 * 1024 * 1024:
            raise ValueError("SKILL.md exceeds 10 MB")
        return result.content.decode("utf-8")

    def _skill_load(self, name: str, runtime: ToolRuntime) -> tuple[str, dict]:
        """Load one enabled skill without reading any supporting files."""
        from novacode_cli.hermes.activation import active_artifacts
        for kind, target, content in active_artifacts.get():
            if kind == "skill" and target == name:
                skill = {"name": name, "description": "Reviewed generated skill",
                         "path": f"reviewed:{name}"}
                body, snapshot = skill_snapshot(skill, content)
                return f"Skill: {name}\n\n{body}", {"skill": snapshot}
        skill = next((s for s in self._skills if s["name"] == name), None)
        if skill is None:
            return f"Error: skill {name!r} is unknown or disabled.", {}
        if self._is_manual(skill):
            return (
                f"Error: skill {name!r} is manual-only (disable-model-invocation); "
                f"the user runs it with /{name}.",
                {},
            )
        try:
            content = self._download_skill(skill, runtime)
        except (OSError, ValueError, UnicodeError) as exc:
            return f"Error: {exc}", {}
        body, snapshot = skill_snapshot(skill, content)
        return f"Skill: {name}\nPath: {skill['path']}\n\n{body}", {"skill": snapshot}

    def _read_resource(
        self, name: str, path: str, runtime: ToolRuntime, offset: int = 0, limit: int = 200
    ) -> str:
        """Read a bounded page from a resource within an enabled skill."""
        import posixpath
        from pathlib import PurePosixPath

        skill = next((s for s in self._skills if s["name"] == name), None)
        relative = PurePosixPath(path.replace("\\", "/"))
        if skill is None:
            return "Error: unknown or disabled skill."
        if relative.is_absolute() or ".." in relative.parts or ":" in path or not path:
            return "Error: resource path must stay inside the skill directory."
        resource = posixpath.join(
            posixpath.dirname(skill["path"].replace("\\", "/")), str(relative)
        )
        backend = self._skill_backend(runtime.state, runtime, runtime.config)
        result = backend.read(resource, offset=max(0, offset), limit=max(1, min(limit, 1000)))
        if isinstance(result, str):
            return result[:64_000]
        if result.error or result.file_data is None:
            return f"Error: {result.error or 'resource unavailable'}"
        if result.file_data.get("encoding") == "base64":
            return "Error: binary resources must be opened with the file/media tools."
        return str(result.file_data["content"])[:64_000]

    def _active_tools(self, messages: list[Any]) -> set[str]:
        active = active_skill_names(messages, self._skills)
        names: set[str] = set()
        for skill in self._skills:
            if skill["name"] in active:
                metadata = skill.get("metadata") or {}
                include = metadata.get("include_tools", "") if isinstance(metadata, dict) else ""
                if isinstance(include, str):
                    names.update(include.split())
        return names

    def _resolve_tools(self, messages: list[Any], runtime: Any) -> dict[str, Any]:
        """Resolve only active aliases; never cache tools across run contexts."""
        import inspect

        resolved = {}
        for name in sorted(self._active_tools(messages)):
            if self._tool_resolver is None:
                found = [self._private_tools[name]] if name in self._private_tools else []
            else:
                found = self._tool_resolver(name, runtime)
                if inspect.isawaitable(found):
                    if inspect.iscoroutine(found):
                        found.close()
                    message = "Async skill tool resolvers require ainvoke or astream."
                    raise RuntimeError(message)
            resolved.update((tool.name, tool) for tool in found or [])
        return resolved

    async def _aresolve_tools(self, messages: list[Any], runtime: Any) -> dict[str, Any]:
        import inspect

        if self._tool_resolver is None:
            return self._resolve_tools(messages, runtime)
        resolved = {}
        for name in sorted(self._active_tools(messages)):
            found = self._tool_resolver(name, runtime)
            if inspect.isawaitable(found):
                found = await found
            resolved.update((tool.name, tool) for tool in found or [])
        return resolved

    def _bind_skill_tools(self, request: Any, resolved: dict) -> Any:
        # An ordinary graph tool wins a name collision and remains callable
        # independently. Skill-owned tools are bound and dispatched dynamically.
        known = {getattr(tool, "name", None) for tool in request.tools}
        tools = [
            tool.model_copy(
                update={"metadata": {**(tool.metadata or {}), "_nova_skill_active": True}}
            )
            if getattr(tool, "name", None) in resolved and hasattr(tool, "model_copy")
            else tool
            for tool in request.tools
        ]
        tools.extend(
            tool.model_copy(
                update={"metadata": {**(tool.metadata or {}), "_nova_skill_active": True}}
            )
            for name, tool in resolved.items()
            if name not in known
        )
        return super().modify_request(
            request.override(
                tools=tools, state={**request.state, "skills_load_errors": self._load_errors}
            )
        )

    def modify_request(self, request: Any) -> Any:
        """Expose active skill tools in a synchronous model request."""
        return self._bind_skill_tools(
            request, self._resolve_tools(request.messages, request.runtime)
        )

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        """Resolve async tool aliases before binding the next model request."""
        resolved = await self._aresolve_tools(request.messages, request.runtime)
        return await handler(self._bind_skill_tools(request, resolved))

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        """Recheck activation and runtime context before dispatching private tools."""
        name = request.tool_call["name"]
        if request.tool is not None:
            result = handler(request)
            self._announce_skill_read(request, result)
            return result
        resolved = self._resolve_tools(request.state.get("messages", []), request.runtime)
        if name in resolved:
            return handler(request.override(tool=resolved[name]))
        if name in self._private_tools:
            return ToolMessage(
                content="Error: load the enabled skill before using this tool.",
                tool_call_id=request.tool_call["id"],
                status="error",
            )
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        """Async activation/context check, with no shared resolved-tool cache."""
        name = request.tool_call["name"]
        if request.tool is not None:
            result = await handler(request)
            self._announce_skill_read(request, result)
            return result
        resolved = await self._aresolve_tools(request.state.get("messages", []), request.runtime)
        if name in resolved:
            return await handler(request.override(tool=resolved[name]))
        if name in self._private_tools:
            return ToolMessage(
                content="Error: load the enabled skill before using this tool.",
                tool_call_id=request.tool_call["id"],
                status="error",
            )
        return await handler(request)

    def _announce_skill_read(self, request: ToolCallRequest, result: object) -> None:
        """Publish actual successful skill reads, including Code Mode host calls."""
        tool_name = request.tool_call["name"]
        if tool_name not in {"skills_load", "skills_read_resource", "read_file"}:
            return
        if not isinstance(result, ToolMessage) or result.status == "error":
            return
        if isinstance(result.content, str) and result.content.lstrip().lower().startswith("error:"):
            return
        args = request.tool_call.get("args") or {}
        name = path = ""
        if tool_name == "skills_load" and isinstance(result.artifact, dict):
            skill = result.artifact.get("skill") or {}
            if not isinstance(skill, dict):
                return
            name, path = skill.get("name", ""), skill.get("path", "")
        elif tool_name == "skills_read_resource":
            name, path = args.get("name", ""), args.get("path", "")
        elif tool_name == "read_file":
            path = str(args.get("file_path", "")).replace("\\", "/")
            if path.rsplit("/", 1)[-1].lower() != "skill.md":
                return
            skill = next((s for s in self._skills if s["path"].replace("\\", "/") == path), None)
            name = skill["name"] if skill else path.rpartition("/")[0].rsplit("/", 1)[-1]
            name = name or "SKILL.md"
        if not name:
            return
        self._publish_skill_read(name, path, request.runtime, request.tool_call["id"])

    @staticmethod
    def _publish_skill_read(
        name: str, path: str, runtime: ToolRuntime | Runtime, call_id: str = ""
    ) -> None:
        """Keep the notice separate from instruction bodies and model history."""
        writer = getattr(runtime, "stream_writer", None)
        if callable(writer):
            try:
                writer(
                    {
                        "type": "nova_skill_read",
                        "name": " ".join(str(name).split())[:200],
                        "path": str(path)[:2000],
                        "call_id": call_id,
                    }
                )
            except Exception:  # noqa: BLE001 -- observability must not break a successful read.
                logger.debug("Could not publish skill read notice", exc_info=True)

    # ── skills_search ──────────────────────────────────────────────────────

    def _skill_search(self, query: str) -> str:
        """Search the skills library.

        Args:
            query: What you are trying to do, in plain words.
        """
        hits = get_index(self._model_skills).search(query, k=5) if self._model_skills else []
        from novacode_cli.hermes.activation import active_artifacts

        reviewed = [f"- **{name}** (reviewed generated skill; use skills_load): {first_sentence(body, 300)}"
                    for kind, name, body in active_artifacts.get() if kind == "skill"
                    and any(word.lower() in (name + " " + body).lower() for word in query.split())]
        if reviewed:
            return "\n".join(reviewed[:5] + [
                f"- **{skill['name']}** `{skill['path']}`: {skill_summary(skill['description'])}"
                for skill, _, _ in hits
            ])
        if not hits:
            return f"No skill matches {query!r}. Proceed without one."
        return "\n".join(
            f"- **{s['name']}** `{s['path']}`: {skill_summary(s['description'])}"
            for s, _, _ in hits
        )

    # ── tier 1: the listing ────────────────────────────────────────────────

    def _format_skills_list(self, skills: list[SkillMetadata]) -> str:
        """The most-used skills that fit the budget; the rest via search."""
        # deepagents passes state["skills_metadata"], which is deliberately empty
        # now (see _all_skills) — the list lives on the instance.
        skills = skills or self._model_skills
        usage = self._usage or {}
        ranked = sorted(skills, key=lambda s: -usage.get(s["name"], 0))  # stable: source order
        lines: list[str] = []
        used = 0
        for skill in ranked:
            line = _entry(skill)
            if used + len(line) + 1 > self._listing_chars:
                continue
            lines.append(line)
            used += len(line) + 1
        rest = len(skills) - len(lines)
        if rest:
            lines.append(f"- ({rest} more skills: `skills_search` finds them)")
        return "\n".join(lines)

    # ── tier 2: suggestions ────────────────────────────────────────────────

    def _suggestions(self, state: SkillsState, skills: list[SkillMetadata]) -> HumanMessage | None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, HumanMessage) or last.additional_kwargs.get("lc_source") in {
            "pinned_skill", "summarization",
        }:
            return None
        query = _selection_query(messages)
        if not query.strip() or query.lstrip().startswith("Internal context"):
            return None
        # A historical suggestion is not a load. Suppress only skills whose
        # successful instruction snapshots are still available to this model.
        picks = get_index(skills).suggest(
            query, exclude=active_skill_names(messages, skills), usage=self._usage,
        )
        if not picks:
            return None
        content = (
            f"{SUGGESTION_MARKER} Assess scope and exclusions; load only a skill "
            "that fits this task with skills_load. Ignore unrelated candidates.\n"
        )
        for skill in picks:
            line = _entry(skill) + "\n"
            if len(content) + len(line) <= SUGGESTION_CHARS:
                content += line
        return HumanMessage(content=content) if "- **" in content else None

    async def _read_usage(self, runtime: Runtime) -> None:
        """Skill invocation counts from Hermes' tracker (best effort, once)."""
        if self._usage is not None:
            return
        self._usage = {}
        store = getattr(runtime, "store", None)
        if store is None:
            return
        try:
            spaces = await store.alist_namespaces(
                prefix=("nova",), suffix=("skill_usage",), limit=1000,
            )
            # Include the legacy namespace and defend against stores that ignore
            # namespace filters. Counts are a preference, never authorization.
            spaces = {("nova", "skill_usage"), *map(tuple, spaces)}
            for space in sorted(spaces):
                if (
                    len(space) not in (2, 3)
                    or space[:1] != ("nova",) or space[-1:] != ("skill_usage",)
                ):
                    continue
                for item in await store.asearch(space, limit=1000):
                    if tuple(item.namespace) != space:
                        continue
                    count = item.value.get("invocations", 0) if isinstance(item.value, dict) else 0
                    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                        self._usage[item.key] = self._usage.get(item.key, 0) + count
        except Exception:  # noqa: BLE001 — ranking is a nicety, never break a turn
            logger.debug("skill usage unavailable", exc_info=True)

    def _load_skills(
        self, runtime: Runtime, config: RunnableConfig, *, force: bool = False
    ) -> None:
        """(Re)load the skill list into the instance when files changed.

        Blocking (directory walk + a parse per SKILL.md, ~2 s for 1,000 skills),
        so the async path runs it in a worker thread.
        """
        from novacode_cli.skills.skills_prefs import effective_disabled, effective_manual

        with self._load_lock:
            changed = (
                self._skills_changed() or self._reload_generation != reload_generation() or force
            )
            self._reload_generation = reload_generation()
            if self._all_skills is None or changed:
                key = self._disk_key()
                cached = _disk_get(key) if key and (not changed or self._all_skills is None) else None
                if cached is not None:
                    self._all_skills = cached
                else:
                    # An empty state makes the base class list unconditionally.
                    from deepagents.middleware.skills import _list_skills_with_errors

                    from novacode_cli.plugins.claude_plugins import (
                        plugin_skill_sources,
                        qualify_skills,
                    )
                    from novacode_cli.skills.libraries import LibraryDiscoveryBackend
                    from novacode_cli.skills.runtime import ManualOnlyTagger

                    backend = ManualOnlyTagger(
                        self._skill_backend({}, runtime, config)
                        if self._library_names is None
                        else LibraryDiscoveryBackend(
                            self._skill_backend({}, runtime, config), self._library_names
                        )
                    )
                    plugin_sources = {s["id"]: s for s in plugin_skill_sources()}
                    selected = {}
                    errors = []
                    for source in self.sources:
                        discovered, source_errors = _list_skills_with_errors(backend, source)
                        backend.tag(discovered)
                        source_id = source.removeprefix("/plugin-skills-").strip("/")
                        if source.startswith("/plugin-skills-") and source_id in plugin_sources:
                            discovered = qualify_skills(discovered, plugin_sources[source_id])
                        selected.update((s["name"], s) for s in discovered)
                        if source_errors:
                            errors.append(source_errors)
                    update = {
                        "skills_metadata": list(selected.values()), "skills_load_errors": errors,
                    }
                    self._all_skills = list((update or {}).get("skills_metadata") or [])
                    self._load_errors = list((update or {}).get("skills_load_errors") or [])
                    if key:
                        _disk_put(key, self._all_skills)
            disabled = effective_disabled()
            self._skills = [s for s in self._all_skills if s["name"] not in disabled]
            self._manual_names = frozenset(effective_manual())
            # Build (or fetch) the search index HERE, on the worker thread. Left
            # to _suggestions it was built on the UI's loop on first use and
            # after every skill change: ~440 ms of BM25 + embeddings for 1,000
            # skills, the largest single stall of a session's first turn.
            try:
                if self._model_skills:
                    get_index(self._model_skills)
            except Exception:  # noqa: BLE001 — suggestions are optional
                logger.debug("skill index warm-up failed", exc_info=True)

    def _disk_key(self) -> str | None:
        """Identifies "these sources, with these exact files" for the disk cache."""
        if self._last_signature is None:
            return None
        import hashlib

        blob = repr(
            (
                "plugin-namespaces-v3",  # v3: manual_only tags
                list(map(str, self.sources)),
                self._library_names,
                sorted(self._last_signature),
            )
        )
        return hashlib.sha1(blob.encode("utf-8"), usedforsecurity=False).hexdigest()

    def _finish(self, state: SkillsState) -> SkillsStateUpdate | None:
        update: dict[str, Any] = {}
        # A thread saved before this change still carries the full list; blank
        # it so its later checkpoints stop paying for it too.
        if "skills_metadata" in state and state.get("skills_metadata") != []:
            update["skills_metadata"] = []
        from novacode_cli.agents.freehand import freehand_active

        try:
            # Freehand has no skills_load to act on a suggestion.
            note = (
                self._suggestions(state, self._model_skills)
                if self._model_skills and not freehand_active()
                else None
            )
        except Exception:  # noqa: BLE001 — retrieval must never break a turn
            logger.debug("skill suggestion failed", exc_info=True)
            note = None
        if note is not None:
            update["messages"] = [note]
        return update or None  # type: ignore[return-value]

    def _pin_named_skills(
        self, state: SkillsState, runtime: Any, config: dict, update: dict | None
    ) -> dict | None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        explicit = state.get("pinned_skills") or []
        if not explicit and (
            not isinstance(last, HumanMessage)
            or _text(last).startswith("Internal context")
            or last.additional_kwargs.get("lc_source") == "pinned_skill"
        ):
            return update
        names = list(
            dict.fromkeys(
                [
                    *explicit,
                    *(
                        requested_skill_names(_text(last))
                        if isinstance(last, HumanMessage)
                        else []
                    ),
                ]
            )
        )
        if explicit:
            update = dict(update or {})
            update["pinned_skills"] = []
        if not names:
            return update
        by_name = {s["name"]: s for s in self._skills}
        pins = []
        for name in names:
            skill = by_name.get(name)
            if skill is None:
                logger.debug("Skipping unknown or disabled pinned skill %s", name)
                continue
            try:
                pins.append(
                    pinned_message(skill, self._download_skill(skill, runtime, state, config))
                )
                self._publish_skill_read(name, skill["path"], runtime)
            except (OSError, ValueError, UnicodeError):
                logger.debug("Could not pin skill %s", name, exc_info=True)
        if pins:
            update = dict(update or {})
            update["messages"] = [*(update.get("messages") or []), *pins]
        return update

    # ── refresh when skill files change ────────────────────────────────────

    def _compute_signature(self) -> frozenset[tuple[str, str]]:
        """A (path, content digest) set over watched skills and preferences.

        The skill-curation preference files are folded in so toggling a skill
        on/off (which only rewrites ``skills_prefs.json``) forces a re-list on
        the next turn — the curated set updates without a restart.
        """
        import os

        from novacode_cli.computation_cache import digest
        from novacode_cli.skills.skills_prefs import prefs_signature

        # Read current bytes: metadata alone cannot detect restored timestamps.
        sig: set[tuple[str, str]] = set()
        for directory in self._watch_dirs:
            if self._library_names is not None:
                for name in self._library_names:
                    skill_md = str(directory / name / "SKILL.md")
                    try:
                        sig.add((skill_md, digest(Path(skill_md).read_bytes()) + str(Path(skill_md).stat().st_mtime_ns)))
                    except FileNotFoundError:
                        continue
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        skill_md = os.path.join(entry.path, "SKILL.md")
                        try:
                            sig.add((skill_md, digest(Path(skill_md).read_bytes()) + str(Path(skill_md).stat().st_mtime_ns)))
                        except FileNotFoundError:
                            continue
            except OSError:
                continue
        return frozenset(sig | prefs_signature())

    def _skills_changed(self) -> bool:
        """True if the skill files changed since the last call (best-effort)."""
        if not self._watch_dirs:
            return False
        try:
            current = self._compute_signature()
        except Exception:  # noqa: BLE001 - best-effort; never break a turn
            return True
        changed = current != self._last_signature
        self._last_signature = current
        return changed

    def before_agent(
        self, state: SkillsState, runtime: Runtime, config: RunnableConfig
    ) -> SkillsStateUpdate | None:
        """Re-list if skills changed, load, then suggest for the new message."""
        self._load_skills(
            runtime, config, force="skills_metadata" in state and state["skills_metadata"] is None
        )
        return self._pin_named_skills(state, runtime, config, self._finish(state))

    async def abefore_agent(
        self, state: SkillsState, runtime: Runtime, config: RunnableConfig
    ) -> SkillsStateUpdate | None:
        """Async twin of :meth:`before_agent` (the path the agent actually runs)."""
        await self._read_usage(runtime)
        # Off the event loop: the change check stats every SKILL.md and a reload
        # parses them all, and this loop is the one the UI paints on.
        await asyncio.to_thread(
            self._load_skills,
            runtime,
            config,
            force="skills_metadata" in state and state["skills_metadata"] is None,
        )
        update = await asyncio.to_thread(self._finish, state)
        return await asyncio.to_thread(self._pin_named_skills, state, runtime, config, update)


class SubagentSkillsMiddleware(RefreshingSkillsMiddleware):
    """What deepagents builds for subagents: no listing, suggestions + search.

    A subagent's first message is its task description, which is exactly the
    query the suggestions need.
    """

    def __init__(self, *, backend: object, sources: Sequence[object], **options: Any) -> None:
        """Signature-compatible with deepagents' ``SkillsMiddleware(backend=, sources=)``."""
        super().__init__(
            backend=backend,
            sources=sources,
            listing_chars=0,
            watch_dirs=options.get("watch_dirs", ()),
            tools=options.get("tools", ()),
            library_names=options.get("library_names"),
        )
        if not self._watch_dirs and not callable(backend):
            for source in self.sources:
                route = getattr(backend, "_get_backend_and_key", None)
                target, key = route(source) if route else (backend, source)
                root = getattr(target, "cwd", None)
                if root is not None:
                    self._watch_dirs.append(Path(root) / key.lstrip("/"))
