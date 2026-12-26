"""Freehand: give the model a shell, its own memory, and a meter (arXiv:2612.02442).

When the Freehand toggle is on, the main agent's model sees a ~200-word prompt
that describes the runtime and prescribes nothing, and one tool,
``bash(command, timeout_s?)``. Its conversation is written to ``transcript.json``
before every model call. If the model edits that file, the edited conversation
becomes its context. After every command, one meter line reports the turn,
context size, tokens, cost and elapsed time.

What stays with Nova is the boundary around it: approvals, sandboxing and the
workspace policy. They key on the tool's name and run exactly as for ``bash``.
"""
# ruff: noqa: INP001, TRY003, EM101, EM102, ARG002
# Matches the agents namespace; validation messages go straight to the model.

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware, ExtendedModelResponse
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.utils import convert_to_messages, convert_to_openai_messages
from langgraph.config import get_config
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ModelRequest, ModelResponse

logger = logging.getLogger(__name__)

TOOL_NAME = "bash"
DEFAULT_TIMEOUT_S = 120

PROMPT = """You are a coding agent. You run inside a minimal framework: one loop that sends this \
conversation to you, executes the tools you call, and appends their results. Nothing else is \
decided for you. How you approach the task, how you use your context, and so on are all yours to \
manage. We do not restrict how you complete the task; your goal is to complete it as efficiently \
and accurately as possible, giving it your best effort.

Tool: bash{shell}. The working directory is {cwd}.

Your editable context is stored in {transcript}. The framework writes it after every turn. You \
can edit it to remove, shorten or reorganize anything; if the file changes, your version is what \
gets sent next. Good context management should reduce overhead and remove irrelevant information \
from the context so you can stay more focused and do better work. To view an image, add it as an \
image_url part ({{"type": "image_url", "image_url": {{"url": "data:image/png;base64,..."}}}}) of a \
user message in {transcript}; you will see it on the next turn.

After each turn the framework appends one line with the turn number, the current context size, \
tokens and cost so far, and elapsed time. When the task is done, reply without calling a tool: \
that reply ends the task, so say what was produced and where."""

#: Said on Windows, where the model otherwise assumes Linux: python3, a /tmp that
#: node and python share, /mnt/c paths. A fact about the machine, not a rule.
SHELL_NOTE = " (Git Bash on Windows)" if sys.platform == "win32" else ""

BASH_SCHEMA = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Run a command with bash in the working directory and return its combined "
            f"stdout/stderr and exit code. timeout_s defaults to {DEFAULT_TIMEOUT_S}; "
            "set it to how long this command deserves (1 to 86400)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": 86400},
            },
            "required": ["command"],
        },
    },
}


#: Provider exception names that mean "this request is invalid", for SDKs whose
#: errors carry no HTTP status.
_INVALID_REQUEST = frozenset({"BadRequestError", "InvalidRequestError", "InvalidArgument"})


def freehand_active() -> bool:
    """Freehand is on and this call is not a read-only planning turn."""
    from novacode_cli.config.nova_config import live_freehand_enabled
    from novacode_cli.config.plan_mode import active_plan_session

    if not live_freehand_enabled():
        return False
    return not getattr(active_plan_session.get(), "plan_mode_enabled", False)


def transcript_path(thread_id: str) -> Path:
    """Where one conversation's editable context lives."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", thread_id).strip("-.") or "default"
    return Path(tempfile.gettempdir()) / "nova-freehand" / safe / "transcript.json"


def _thread_id() -> str:
    try:
        return str(get_config().get("configurable", {}).get("thread_id") or "default")
    except RuntimeError:  # outside a graph run
        return "default"


def _key(entry: object) -> str:
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


@dataclass
class _Snapshot:
    """What was written last time, to tell the model's edits from our own copy."""

    text: str
    ids: set[str]
    #: Serialized entry -> the original messages it came from, in order. An entry
    #: the model left alone is restored as the original object, so ids, usage
    #: and provider metadata survive the round trip.
    originals: dict[str, list[AnyMessage]]


@dataclass
class _Meter:
    turn: int = 0
    started: float = field(default_factory=time.monotonic)
    context: int = 0
    tokens_in: int = 0
    cached: int = 0
    tokens_out: int = 0
    cost: float | None = 0.0

    def line(self, window: int = 0) -> str:
        """The meter; the window and the cost appear only when they are known."""
        cost = "" if self.cost is None else f" | ${self.cost:.2f}"
        size = f"{self.context:,} / {window:,}" if window > 0 else f"{self.context:,}"
        minutes = (time.monotonic() - self.started) / 60
        return (
            f"[harness] turn {self.turn} | context {size} tokens | total in "
            f"{self.tokens_in:,} (cached {self.cached:,}) out {self.tokens_out:,}{cost} | "
            f"{minutes:.1f} min elapsed"
        )


def _adopt(text: str, snap: _Snapshot, current: list[AnyMessage]) -> list[AnyMessage]:
    """The model's edited conversation, plus what arrived after the snapshot.

    Raises ``ValueError`` when the file is not a conversation the model API accepts.
    """
    data = json.loads(text)
    if not isinstance(data, list) or not all(isinstance(entry, dict) for entry in data):
        raise ValueError("transcript.json must be a JSON array of message objects")
    pool = {key: list(messages) for key, messages in snap.originals.items()}
    adopted: list[AnyMessage] = []
    for entry in data:
        kept = pool.get(_key(entry))
        adopted.append(kept.pop(0) if kept else convert_to_messages([entry])[0])
    adopted += [m for m in current if m.id not in snap.ids]
    if any(isinstance(m, SystemMessage) for m in adopted):
        raise ValueError("system messages are not part of the editable context")
    _check_tool_pairs(adopted)
    return adopted


def _check_tool_pairs(messages: list[AnyMessage]) -> None:
    """Every tool result answers an earlier call, and every call has its result."""
    open_calls: set[str] = set()
    for message in messages:
        if isinstance(message, AIMessage):
            if open_calls:
                break
            open_calls = {call["id"] for call in message.tool_calls if call.get("id")}
        elif isinstance(message, ToolMessage):
            if message.tool_call_id not in open_calls:
                raise ValueError(f"tool result {message.tool_call_id!r} has no matching call")
            open_calls.discard(message.tool_call_id)
        elif open_calls:
            break
    if open_calls:
        raise ValueError(f"tool call(s) {sorted(open_calls)} have no result")


def _internal(message: AnyMessage) -> bool:
    return isinstance(message, HumanMessage) and str(message.content).startswith("Internal context")


def _usage(message: AIMessage) -> tuple[int, int, int]:
    usage = message.usage_metadata or {}
    cached = (usage.get("input_token_details") or {}).get("cache_read") or 0
    return int(usage.get("input_tokens") or 0), int(cached), int(usage.get("output_tokens") or 0)


def _model_name(model: object) -> str:
    for attr in ("model_name", "model", "model_id"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value:
            return value
    return ""


class FreehandMiddleware(AgentMiddleware):
    """Swap the main agent's harness for Freehand's while the toggle is on."""

    def __init__(self, workspace_root: str, context_window: int = 0) -> None:
        """Run commands in *workspace_root*; one snapshot and meter per thread.

        *context_window* (tokens, 0 = unknown) sizes the last-resort trim.
        """
        super().__init__()
        self._cwd = workspace_root
        self._window = context_window
        self._snapshots: dict[str, _Snapshot] = {}
        self._meters: dict[str, _Meter] = defaultdict(_Meter)
        #: Per thread: the conversation as it was before the model's last edit was
        #: adopted, until a model call has accepted that edit.
        self._prior: dict[str, list[AnyMessage]] = {}
        #: Per thread: the chat model last used, to summarize with at the window's edge.
        self._models: dict[str, Any] = {}

    # ── memory as a file ───────────────────────────────────────────────────
    def _sync(
        self,
        messages: list[AnyMessage],
        summarize: Callable[[list[AnyMessage]], str] | None = None,
    ) -> dict[str, Any] | None:
        """Adopt the model's edits to transcript.json, then rewrite it."""
        thread = _thread_id()
        path = transcript_path(thread)
        update: dict[str, Any] | None = None
        snap = self._snapshots.get(thread)
        try:
            text = path.read_text(encoding="utf-8") if snap is not None else None
        except OSError:
            text = None  # deleted: nothing to adopt
        if snap is not None and text is not None and text != snap.text:
            try:
                adopted = _adopt(text, snap, messages)
            except (ValueError, TypeError, KeyError, NotImplementedError) as exc:
                update = _reject(messages, exc)
            else:
                self._prior[thread] = list(messages)
                messages = adopted
                update = {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *adopted]}
        trimmed = _trim(messages, self._window, path.parent, summarize)
        if trimmed is not None:
            messages = trimmed
            update = {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *trimmed]}
        try:
            self._write(thread, path, messages)
        except Exception:  # noqa: BLE001 -- the context file must never break a turn
            logger.warning("Could not write %s", path, exc_info=True)
        return update

    def _write(self, thread: str, path: Path, messages: list[AnyMessage]) -> None:
        entries: list[dict[str, Any]] = []
        originals: dict[str, list[AnyMessage]] = defaultdict(list)
        for message in messages:
            out = json.loads(json.dumps(convert_to_openai_messages([message]), default=str))
            if len(out) == 1:  # a message that splits in two is re-read as new ones
                originals[_key(out[0])].append(message)
            entries += out
        written = json.dumps(entries, indent=1, ensure_ascii=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(written, encoding="utf-8")
        tmp.replace(path)
        self._snapshots[thread] = _Snapshot(
            written, {m.id for m in messages if m.id}, dict(originals)
        )

    def before_model(self, state: dict[str, Any], runtime: object) -> dict[str, Any] | None:
        """Bring the model's own context edits into the conversation."""
        if not freehand_active():
            return None
        from novacode_cli.agents.context_compaction import _run_sync

        thread = _thread_id()
        return self._sync(
            list(state["messages"]),
            lambda removed: _run_sync(self._summarize(thread, removed)),
        )

    async def abefore_model(self, state: dict[str, Any], runtime: object) -> dict[str, Any] | None:
        """Async twin of :meth:`before_model`; file work stays off the UI loop."""
        if not freehand_active():
            return None
        loop, thread = asyncio.get_running_loop(), _thread_id()

        def summarize(removed: list[AnyMessage]) -> str:
            # The file work runs in a worker thread; the model's client belongs to this loop.
            future = asyncio.run_coroutine_threadsafe(self._summarize(thread, removed), loop)
            return future.result()

        return await asyncio.to_thread(self._sync, list(state["messages"]), summarize)

    async def _summarize(self, thread: str, removed: Sequence[AnyMessage]) -> str:
        """The model's own summary of the messages cut at the window's edge."""
        from novacode_cli.agents.context_compaction import SUMMARY_SOURCE, _request_size_tokens
        from novacode_cli.compaction import summarize_conversation, summary_timeout

        model = self._models.get(thread)
        if model is None:
            raise ValueError("no model to summarize with yet")
        # `nostream`: the summary must not reach the UI as the assistant's reply.
        quiet = model.with_config(tags=["nostream"], metadata={"lc_source": SUMMARY_SOURCE})
        # As long as it takes to read what was cut: a flat minute timed out on a full
        # window and left only the mechanical digest. ponytail: one cap for the whole
        # summary; a summary chunked into several calls shares it.
        return await asyncio.wait_for(
            summarize_conversation(
                quiet, list(removed), context_window=self._window or None, tail_kept=True
            ),
            summary_timeout(_request_size_tokens(list(removed))),
        )

    # ── a prompt that describes, one tool ──────────────────────────────────
    def _request(self, request: ModelRequest) -> ModelRequest:
        thread = _thread_id()
        self._models[thread] = request.model
        history = request.state.get("messages") or []
        if history and isinstance(history[-1], HumanMessage):
            self._meters[thread] = _Meter()  # a new request starts a new task
        prompt = PROMPT.format(
            shell=SHELL_NOTE, cwd=self._cwd, transcript=transcript_path(thread).as_posix()
        )
        return request.override(
            system_message=SystemMessage(prompt),
            tools=[BASH_SCHEMA],
            tool_choice=None,
            # Nova's nudges (skill hints, gates) are runtime reminders; Freehand sends none.
            messages=[m for m in request.messages if not _internal(m)],
        )

    def _count(self, request: ModelRequest, response: ModelResponse) -> None:
        from novacode_cli.tracking.usage_tree import estimate_cost

        meter = self._meters[_thread_id()]
        meter.turn += 1
        for message in response.result:
            if not isinstance(message, AIMessage):
                continue
            tokens_in, cached, tokens_out = _usage(message)
            meter.context = tokens_in  # the size of what was just sent, as in Freehand
            meter.tokens_in += tokens_in
            meter.cached += cached
            meter.tokens_out += tokens_out
            cost = estimate_cost(tokens_in, tokens_out, _model_name(request.model))
            meter.cost = None if cost is None or meter.cost is None else meter.cost + cost

    def _revert(
        self, request: ModelRequest, exc: Exception
    ) -> tuple[ModelRequest, list[AnyMessage]] | None:
        """The request again with the context from before the model's edit, or None.

        Only when an adopted edit has not yet been accepted by a model call and the
        API refused the request as invalid: then the edit is the likely cause.
        """
        thread = _thread_id()
        status = getattr(exc, "status_code", None)
        invalid = status in (400, 422) or type(exc).__name__ in _INVALID_REQUEST
        good = self._prior.get(thread)
        if good is None or not invalid:
            return None  # a network error says nothing about the edit
        del self._prior[thread]
        reason = " ".join(str(exc).split())[:300]
        note = HumanMessage(
            f"[harness] the API rejected your edited transcript.json ({reason}); "
            "the previous context was restored.",
            id=str(uuid.uuid4()),
        )
        restored = [*good, note]
        return request.override(messages=[m for m in restored if not _internal(m)]), restored

    def _recovered(
        self, request: ModelRequest, response: ModelResponse, restored: list[AnyMessage]
    ) -> ExtendedModelResponse:
        """Make the restored context the conversation, and rewrite the file to match."""
        for message in response.result:
            message.id = message.id or str(uuid.uuid4())
        kept = [*restored, *response.result]
        thread = _thread_id()
        try:
            self._write(thread, transcript_path(thread), kept)
        except Exception:  # noqa: BLE001 -- the context file must never break a turn
            logger.warning("Could not rewrite the restored transcript", exc_info=True)
        return ExtendedModelResponse(
            model_response=response,
            command=Command(update={"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept]}),
        )

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]
    ) -> ModelResponse:
        """Send Freehand's prompt and tool instead of Nova's."""
        if not freehand_active():
            return handler(request)
        request = self._request(request)
        try:
            response = handler(request)
        except Exception as exc:
            retry = self._revert(request, exc)
            if retry is None:
                raise
            response = handler(retry[0])
            self._count(retry[0], response)
            return self._recovered(retry[0], response, retry[1])
        self._prior.pop(_thread_id(), None)
        self._count(request, response)
        return response

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Async twin of :meth:`wrap_model_call`."""
        if not freehand_active():
            return await handler(request)
        request = self._request(request)
        try:
            response = await handler(request)
        except Exception as exc:
            retry = self._revert(request, exc)
            if retry is None:
                raise
            response = await handler(retry[0])
            self._count(retry[0], response)
            return self._recovered(retry[0], response, retry[1])
        self._prior.pop(_thread_id(), None)
        self._count(request, response)
        return response

    # ── a meter instead of rules ───────────────────────────────────────────
    def _metered(self, request: Any, result: Any) -> Any:  # noqa: ANN401
        if (
            request.tool_call.get("name") != TOOL_NAME
            or not isinstance(result, ToolMessage)
            or not isinstance(result.content, str)
            or not freehand_active()
        ):
            return result
        meter = self._meters[_thread_id()].line(self._window)
        return result.model_copy(update={"content": f"{result.content}\n{meter}"})

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:  # noqa: ANN401
        """Append the meter line to each command's output."""
        return self._metered(request, handler(_with_default_timeout(request)))

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:  # noqa: ANN401
        """Async twin of :meth:`wrap_tool_call`."""
        return self._metered(request, await handler(_with_default_timeout(request)))


def _with_default_timeout(request: Any) -> Any:  # noqa: ANN401
    """Freehand's documented default wait, whatever Nova's shell default is."""
    call = request.tool_call
    args = call.get("args") or {}
    if call.get("name") != TOOL_NAME or "timeout_s" in args or not freehand_active():
        return request
    return request.override(tool_call={**call, "args": {**args, "timeout_s": DEFAULT_TIMEOUT_S}})


#: The model prunes its own context. Only if it lets the conversation reach
#: GUARD_AT of the window does the harness cut the oldest turns, down to KEEP,
#: so the next call is not refused outright.
GUARD_AT = 0.95
KEEP = 0.5


def _trim(
    messages: list[AnyMessage],
    window: int,
    folder: Path,
    summarize: Callable[[list[AnyMessage]], str] | None = None,
) -> list[AnyMessage] | None:
    """The conversation cut to fit the window, or None when it already fits.

    The cut messages are saved in full and replaced by a summary: *summarize*'s,
    or a mechanical record of what was run when it fails or is not given.
    """
    from novacode_cli.agents.context_compaction import _request_size_tokens, mechanical_digest

    if window <= 0 or not messages:
        return None
    sizes = [_request_size_tokens([m]) for m in messages]
    total = sum(sizes)
    if total < window * GUARD_AT:
        return None
    task = 1 if isinstance(messages[0], HumanMessage) else 0  # the request stays
    cut, kept = len(messages) - 1, sum(sizes[task:])
    for i in range(task, len(messages)):
        if kept <= window * KEEP and not isinstance(messages[i], ToolMessage):
            cut = i
            break
        kept -= sizes[i]
    while cut > task and isinstance(messages[cut], ToolMessage):  # keep call/result pairs
        cut -= 1
    if cut <= task:
        return None
    removed = messages[task:cut]
    archive = folder / f"trimmed-{int(time.time())}.json"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        archive.write_text(
            json.dumps(convert_to_openai_messages(removed), indent=1, default=str),
            encoding="utf-8",
        )
    except OSError:
        logger.warning("Could not save trimmed context to %s", archive, exc_info=True)
    try:
        if summarize is None:
            raise ValueError("no summarizer")  # noqa: TRY301
        summary = summarize(removed)
    except Exception:  # noqa: BLE001 -- the cut must happen whatever the summary does
        logger.warning("Freehand could not summarize the trimmed context", exc_info=True)
        summary = mechanical_digest(removed)
    note = HumanMessage(
        f"[harness] Context reached ~{total} of {window} tokens, so the {len(removed)} oldest "
        f"messages were replaced by this summary. They are saved in full in "
        f"{archive.as_posix()}.\n\n{summary}"
    )
    logger.warning("Freehand context at ~%d/%d tokens; trimmed %d messages", total, window,
                   len(removed))
    return [*messages[:task], note, *messages[cut:]]


def _reject(messages: list[AnyMessage], exc: Exception) -> dict[str, Any] | None:
    """Keep the previous context and tell the model why its edit was not used."""
    note = f"\n[harness] transcript.json edit rejected ({exc}); the previous context was kept."
    last = messages[-1] if messages else None
    if isinstance(last, ToolMessage) and isinstance(last.content, str):
        fixed = last.model_copy(update={"content": last.content + note})
        messages[-1] = fixed
        return {"messages": [fixed]}
    return None
