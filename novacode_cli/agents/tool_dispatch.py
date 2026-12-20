"""Run found tools through one fixed ``call_tool``, and carry them past compaction.

Binding every tool a search finds changes the request's tool list, which
invalidates the provider's prompt cache for the whole conversation. Instead the
model calls ``call_tool(name, arguments)`` and the call is rewritten to the real
tool *before* it enters state, so approvals, plan mode, policies, history and
the UI only ever see the real name. ``call_tool`` itself never runs anything.

The design follows LangChain 1.7's ``ToolSearchMiddleware(loading="dispatch")``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from difflib import get_close_matches
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import ModelResponse
from langchain.tools import ToolRuntime  # noqa: TC002 - Pydantic resolves runtime annotations.
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, ToolException

from novacode_cli.agents.tool_search_variants import SEARCH_VARIANTS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from langchain.agents.middleware.types import ModelRequest

CALL_TOOL = "call_tool"
#: ``response_metadata`` key: ids of the calls the model made through ``call_tool``.
DISPATCHED = "nova_dispatched_calls"
LOAD_RECORD = "nova_tool_search"
#: Tools whose result can load others: the search, and create_artifact, whose
#: natural next step is update_artifact.
LOADING_TOOLS = frozenset({"search_tools", "tool_search", "create_artifact"}) | SEARCH_VARIANTS
#: Found tools a compaction summary lists; the ones actually used come first.
MAX_CARRIED = 20


# ── call_tool ──────────────────────────────────────────────────────────────


def unwrap_call(name: str, args: Any) -> tuple[str, Any]:  # noqa: ANN401
    """The real ``(tool, arguments)`` behind a ``call_tool`` call; others unchanged."""
    if name != CALL_TOOL or not isinstance(args, dict):
        return name, args
    target, arguments = args.get("name"), args.get("arguments") or {}
    if isinstance(arguments, str):  # some models send the object as a JSON string
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return name, args
    if not isinstance(target, str) or not target or not isinstance(arguments, dict):
        return name, args
    return target, arguments


def _rejected(name: str, runtime: ToolRuntime, arguments: dict[str, Any] | None = None) -> str:  # noqa: ARG001
    """Explain a call that could not be translated. Nothing is ever executed here."""
    names = sorted(t.name for t in runtime.tools or [] if t.name != CALL_TOOL)
    if name in names:
        message = f"Pass `{name}`'s arguments as an object, or call `{name}` directly."
    else:
        near = get_close_matches(name, names, n=3, cutoff=0.5)
        closest = f" Closest names: {', '.join(f'`{n}`' for n in near)}." if near else ""
        message = f"No tool is named {name!r}.{closest} Use search_tools to find tools."
    raise ToolException(message)


def build_call_tool() -> BaseTool:
    """The model-facing tool; a call that reaches it was not translated, so it errors."""
    return StructuredTool.from_function(
        _rejected,
        name=CALL_TOOL,
        description=(
            "Run a tool that search_tools found: its exact `name`, and its `arguments` as an "
            "object matching the arguments the search listed. Normal approvals still apply."
        ),
        handle_tool_error=True,
    )


def _with_calls(message: AIMessage, change: Callable[[Any], Any]) -> AIMessage:
    """``message`` with ``change`` applied to its calls and their provider content blocks."""
    calls = [change(call) for call in message.tool_calls]
    changed = {
        new["id"]: new
        for new, old in zip(calls, message.tool_calls, strict=True)
        if new is not old and new.get("id")
    }
    if all(new is old for new, old in zip(calls, message.tool_calls, strict=True)):
        return message

    def block(item: Any) -> Any:  # noqa: ANN401
        if not isinstance(item, dict) or "name" not in item:
            return item
        call = changed.get(item.get("call_id")) or changed.get(item.get("id"))
        if call is None:
            return item
        new = {**item, "name": call["name"]}
        new.update({key: call["args"] for key in ("input", "args") if key in item})
        if "arguments" in item:
            new["arguments"] = json.dumps(call["args"])
        return new

    content = message.content
    if isinstance(content, list):
        content = [block(item) for item in content]
    return message.model_copy(update={"tool_calls": calls, "content": content})


def _offers_call_tool(request: ModelRequest) -> bool:
    return any(getattr(tool, "name", "") == CALL_TOOL for tool in request.tools)


def as_dispatched(request: ModelRequest) -> ModelRequest:
    """Show the model its own ``call_tool`` calls as it made them.

    State records the real tool; replaying that would teach the model to call
    names it was never offered, and would not match what the provider cached.
    """
    if not _offers_call_tool(request):
        return request
    ids: set[str] = set()

    def wrap(call: Any) -> Any:  # noqa: ANN401
        if call.get("id") not in ids:
            return call
        args = {"name": call["name"], "arguments": call["args"]}
        return {**call, "name": CALL_TOOL, "args": args}

    messages: list[Any] = []
    for message in request.messages:
        if isinstance(message, AIMessage) and message.tool_calls:
            ids.update(message.response_metadata.get(DISPATCHED) or ())
            messages.append(_with_calls(message, wrap))
        elif isinstance(message, ToolMessage) and message.tool_call_id in ids:
            messages.append(message.model_copy(update={"name": CALL_TOOL}))
        else:
            messages.append(message)
    return request.override(messages=messages) if ids else request


def translate_calls(response: Any, sent: ModelRequest, inventory: Sequence[Any]) -> Any:  # noqa: ANN401
    """Turn ``call_tool`` calls in ``response`` into calls to the real tools.

    Only tools in ``inventory`` (this request's authorized tools) are reachable;
    anything else stays a ``call_tool`` call, which answers with an error.
    """
    if not _offers_call_tool(sent):
        return response
    known = {tool.name for tool in inventory if isinstance(tool, BaseTool)} - {CALL_TOOL}

    def translate(message: Any) -> Any:  # noqa: ANN401
        if not isinstance(message, AIMessage) or not message.tool_calls:
            return message
        ids: list[str] = []

        def real(call: Any) -> Any:  # noqa: ANN401
            name, args = unwrap_call(call["name"], call["args"])
            if call["name"] != CALL_TOOL or name not in known:
                return call
            if call.get("id"):
                ids.append(call["id"])
            return {**call, "name": name, "args": args}

        message = _with_calls(message, real)
        if not ids:
            return message
        metadata = {**message.response_metadata, DISPATCHED: ids}
        return message.model_copy(update={"response_metadata": metadata})

    if isinstance(response, ModelResponse):
        return replace(response, result=[translate(m) for m in response.result])
    return translate(response)


# ── what is loaded, and what outlives a compaction ─────────────────────────


def _capabilities(record: Any) -> Iterable[tuple[tuple[str, str], str | None]]:  # noqa: ANN401
    """Validated ``((kind, name), signature)`` entries of one load record."""
    if (
        not isinstance(record, dict)
        or type(record.get("version")) is not int
        or record["version"] != 1
        or not isinstance(record.get("capabilities"), list)
    ):
        return
    for item in record["capabilities"]:
        if (
            isinstance(item, dict)
            and isinstance(item.get("kind"), str)
            and item["kind"] in {"tool", "subagent"}
            and isinstance(item.get("name"), str)
            and item["name"]
        ):
            signature = item.get("signature")
            yield (item["kind"], item["name"]), signature if isinstance(signature, str) else None


def load_records(messages: Sequence[Any]) -> dict[tuple[str, str], str | None]:
    """Loaded capabilities and their argument signatures (``None``: never described).

    A search result counts only when it answers a recorded search call and
    succeeded; a marker embedded in tool output is never a loading instruction.
    A compaction summary carries the records of the messages it replaced.
    """
    loaded: dict[tuple[str, str], str | None] = {}
    calls: dict[str, str] = {}

    def add(record: Any) -> None:  # noqa: ANN401
        for key, signature in _capabilities(record):
            if signature is not None or key not in loaded:
                loaded[key] = signature

    for msg in messages:
        if isinstance(msg, AIMessage):
            for call in msg.tool_calls or []:
                name, args = unwrap_call(call["name"], call.get("args"))
                if isinstance(call.get("id"), str):
                    calls[call["id"]] = name
                loaded.setdefault(("tool", name), None)
                if name in {"task", "start_async_task"} and isinstance(args, dict):
                    agent = args.get("subagent_type")
                    if isinstance(agent, str):
                        loaded.setdefault(("subagent", agent), None)
        elif isinstance(msg, ToolMessage):
            expected = calls.pop(msg.tool_call_id, None)
            if (
                msg.status != "error"
                and msg.name in LOADING_TOOLS
                and expected == msg.name
                and isinstance(msg.artifact, dict)
            ):
                add(msg.artifact.get(LOAD_RECORD))
        elif isinstance(msg, HumanMessage) and (
            msg.additional_kwargs.get("lc_source") == "summarization"
        ):
            add(msg.additional_kwargs.get(LOAD_RECORD))
    return loaded


def carried_tools(head: Sequence[Any]) -> tuple[str, dict[str, Any]]:
    """What a summary of ``head`` must keep: a note for the model, and its load record.

    Only tools a search described are listed (the rest are always bound or were
    called by name); those the agent went on to use come first.
    """
    found = {
        name: signature
        for (kind, name), signature in load_records(head).items()
        if kind == "tool" and signature is not None
    }
    if not found:
        return "", {}
    used = {
        unwrap_call(call["name"], call.get("args"))[0]
        for msg in head
        if isinstance(msg, AIMessage)
        for call in msg.tool_calls or []
    }
    names = sorted(found, key=lambda name: name not in used)[:MAX_CARRIED]
    lines = "\n".join(f"- `{name}` args: {found[name] or 'none'}" for name in names)
    note = (
        "Tools found earlier that you can still run without searching again (with call_tool; "
        "inside eval: tools.call, or mcp.call for MCP tools; * = required argument). "
        f"For one's full schema, search its exact name:\n{lines}"
    )
    record = {
        "version": 1,
        "capabilities": [
            {"kind": "tool", "name": name, "signature": found[name]} for name in names
        ],
    }
    return note, {LOAD_RECORD: record}
