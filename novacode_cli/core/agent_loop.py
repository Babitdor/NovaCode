"""Shared LangGraph agent iteration loop.

``iterate_agent_events`` is the single canonical async generator for driving a
LangGraph agent stream. It yields :mod:`novacode_cli.ui_events` dataclass
instances that describe what happened — text, tool calls, interrupts, etc. —
without coupling to any particular rendering strategy.

Two consumers wrap it:

* :func:`novacode_cli.agent_stream.run_agent_stream` — forwards events directly
  (for the Textual TUI and test code).
* :func:`novacode_cli.ui.execution.execute_task` — consumes events and renders
  each to the ``rich`` console.

Bug fixes and feature additions belong *here* so both UIs benefit immediately.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.human_in_the_loop import HITLRequest
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.types import Command, Interrupt
from pydantic import TypeAdapter, ValidationError


from novacode_cli.config.config import COLORS, get_agent_color
from novacode_cli.file_ops import get_session_file_op_tracker
from novacode_cli.core.reasoning import reasoning_text
from novacode_cli.core.input_preparation import (
    build_agent_config,
    get_agent_display_name,
    prepare_input_content,
)
from novacode_cli.core.streaming import (
    TOOL_CATEGORIES,
    TOOL_ICONS,
    _could_be_session_intent_heading,
    format_condensed_activity,
    is_internal_context_text,
    looks_like_summarization_output,
)
from novacode_cli.tracking.loop_guard import TextRepetitionGuard
from novacode_cli.tracking.tracing import traced_stream
from novacode_cli.tracking.usage_tree import scoped_stream
from novacode_cli.ui import status_phrases
from novacode_cli.core.subagent_tracking import (
    SubagentTracker,
    get_status_icon,
)
from novacode_cli.core.subagent_tasks import (
    TASK_ID_METADATA_KEY,
    bounded_output,
    task_from_async_entry,
    task_from_custom_event,
    task_from_sync_completion,
    task_from_sync_dispatch,
)
from novacode_cli.ui.ui_elements import (
    format_tool_display,
    format_tool_message_content,
    format_tool_result_preview,
)
from novacode_cli import ui_events as ev

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from langchain_core.messages.tool import ToolCall

_HITL_REQUEST_ADAPTER = TypeAdapter(HITLRequest)


class _RepetitionLoop(Exception):
    """Raised to abort a turn whose model output has started cycling."""


#: Consecutive policy-rejected resumes (no human asked) before the turn is
#: aborted. Each resume is a fresh model call, so this bounds a runaway loop.
MAX_AUTO_REJECT_RESUMES = 3


async def _drain_flush(flush_text) -> AsyncIterator[Any]:
    """Yield events from a sync or async text-flush callback.

    The guardrail-aware flush is async because the optional safety review calls
    a model; tool handlers accept either so tests and callers that pass the
    plain ``_flush_events`` keep working.
    """
    result = flush_text()
    if inspect.isawaitable(result):
        result = await result
    for event in result or ():
        yield event


def format_interrupt_notification(kind: str, payload: Any) -> str:
    """Turn a raw interrupt payload into a short, human-readable line for
    notifications (desktop toast, badge, remote) — instead of a dumped dict.

    tool → ``"shell: docker ps --format …"`` (one line per action request);
    plan/question → a friendly sentence.
    """
    try:
        if kind == "tool":
            reqs = (payload or {}).get("action_requests") or []
            lines: list[str] = []
            for r in reqs:
                name = r.get("name") or "tool"
                args = r.get("args") or {}
                detail = (
                    args.get("command")
                    or args.get("file_path")
                    or args.get("path")
                    or args.get("url")
                    or r.get("description")
                )
                if not detail and args:
                    detail = ", ".join(f"{k}={v}" for k, v in list(args.items())[:3])
                detail = (
                    " ".join(str(detail).split()) if detail else ""
                )  # collapse whitespace/newlines
                lines.append(f"{name}: {detail}" if detail else str(name))
            msg = "  •  ".join(lines) or "A tool action needs your approval."
        elif kind == "plan":
            msg = "A plan is ready for your review and approval."
        elif kind == "question":
            q = (payload or {}).get("question") or (payload or {}).get("prompt") or ""
            msg = " ".join(str(q).split()) or "The agent is asking a question."
        else:
            msg = "Nova needs your input."
    except Exception:  # noqa: BLE001 — a formatter must never break the turn
        msg = "Nova needs your approval."
    return msg[:220]


def default_interrupt_response(kind: str) -> Any:
    """Safe fallback for an unresolved :class:`~novacode_cli.ui_events.InterruptRequest`.

    Consumers resolve the request's future in their own coroutines; if that
    handler raises before calling ``set_result``, the agent loop would await the
    future forever. Consumers should resolve with this value in a ``finally`` so
    the turn fails closed (reject) instead of hanging.
    """
    if kind == "tool":
        return {"decisions": [], "any_rejected": True}
    if kind == "plan":
        return {
            "response": {"approved": False, "action": "reject", "feedback": ""},
            "state_update": {},
        }
    # "question" and anything else: an empty response is benign.
    return {}


#: Written into the conversation when the user cancels a turn.
_CANCEL_NOTICE = "[The previous request was interrupted before it finished]"


async def _record_cancellation(
    agent: Any,
    config: Any,
    interrupted: dict[str, tuple[ToolCall, ToolMessage]] | None = None,
) -> None:
    """Record a cancelled turn in the agent's history, leaving it well-formed.

    Cancelling while a tool runs is the common case: the model's tool-calling
    message is already committed, but the tool never reports back. Appending
    the cancel notice straight after it left an assistant message whose
    ``tool_calls`` were followed by a *user* message — which OpenAI-strict
    endpoints reject ("An assistant message with 'tool_calls' must be followed
    by tool messages responding to each 'tool_call_id'"), killing every later
    turn in that conversation until something repaired it.

    Found in real history: of 514 saved conversations, 5 broke that rule, and
    4 of the 5 were followed by exactly this notice. So each unanswered call
    now gets an honest "cancelled" result first, then the notice.

    Complete the final tool-call group, including groups that already contain
    some parallel results. Older dangling calls belong to RepairToolCallsEachStep.
    Exit-only checkpoints may require recreating the interrupted Code Mode call.
    """
    from langchain_core.messages import AIMessage

    messages: list[Any] = [HumanMessage(content=_CANCEL_NOTICE)]
    try:
        snapshot = await agent.aget_state(config)
        history = (getattr(snapshot, "values", None) or {}).get("messages", []) or []
    except Exception:  # noqa: BLE001 — recording the notice must not depend on this
        history = []

    receipts = dict(interrupted or {})
    answered = {
        getattr(m, "tool_call_id", None) for m in history if getattr(m, "type", "") == "tool"
    }
    last = next(
        (message for message in reversed(history) if not isinstance(message, ToolMessage)), None
    )
    if isinstance(last, AIMessage) and last.tool_calls:
        results = []
        for call in last.tool_calls:
            call_id = call["id"]
            if not call_id or call_id in answered:
                continue
            receipt = receipts.pop(call_id, None)
            results.append(
                receipt[1]
                if receipt is not None
                else ToolMessage(
                    content="Cancelled by the user before it finished; no result.",
                    tool_call_id=call_id,
                    name=call.get("name") or "unknown",
                )
            )
        messages = [*results, *messages]
    missing = [
        (call, receipt) for call_id, (call, receipt) in receipts.items() if call_id not in answered
    ]
    if missing:
        # Exit-only checkpoints can lose the in-flight model message on Stop.
        recovered = AIMessage(content="", tool_calls=[call for call, _ in missing])
        messages[-1:-1] = [recovered, *(receipt for _, receipt in missing)]

    # Tool receipts complete the interrupted tool step and route back to the model.
    node = "tools" if len(messages) > 1 else "model"
    await agent.aupdate_state(config=config, values={"messages": messages}, as_node=node)


async def _safe_stream(stream_gen: AsyncGenerator[Any, None]) -> AsyncGenerator[Any, None]:
    """Wraps an async generator and swallows GraphInterrupt.

    This ensures that when the graph execution is suspended due to an interrupt,
    the resulting GraphInterrupt exception is caught and the stream completes
    normally instead of crashing the iteration loop.
    """
    try:
        async with aclosing(stream_gen):
            async for chunk in stream_gen:
                yield chunk
    except GraphInterrupt:
        pass


def _save_unresumed_plan(approved_plan: tuple[str, bool] | None, session_state: Any) -> str | None:
    """Persist an approved plan whose planner will not be resumed. Best-effort.

    User-approved → the project's ``.nova/plans/``; approved by Nova itself →
    the global ``~/.nova/plans/``. A planner that passed no inline plan wrote
    its own file under ``.nova/plans/`` (the one place plan mode lets it
    write): that is already the right home for a user-approved plan, and is
    read back so an auto-approved one still reaches the global folder.
    """
    if approved_plan is None:
        return None
    text, auto = approved_plan
    try:
        if not text.strip():
            if not auto:
                return None
            from novacode_cli.ui.interrupt_handlers import resolve_plan_content

            text = resolve_plan_content(None, session_state)[0] or ""
        from novacode_cli.tools.plan_mode_tools import persist_approved_plan

        return persist_approved_plan(text, auto_approved=auto)
    except Exception:  # noqa: BLE001 — saving a plan must never break the turn
        return None


async def iterate_agent_events(
    user_input: str,
    agent: Any,  # noqa: ANN401 - frontend agents include compiled and wrapped graphs.
    assistant_id: str | None,
    session_state: Any,  # noqa: ANN401 - TUI, headless, and remote session adapters.
    *,
    backend: Any = None,  # noqa: ANN401 - forwards the existing backend interface.
    image_tracker: Any = None,  # noqa: ANN401 - forwards the existing tracker interface.
    seen_message_ids: set[str] | None = None,
    skip_file_mentions: bool = False,
) -> AsyncGenerator[Any, None]:
    """Drive one turn with usage attribution shared by every frontend."""
    from novacode_cli.prime_factory.runtime import is_factory_request, iterate_factory_events
    from novacode_cli.agents.profiles import TEAMMATES, selected_profile
    from novacode_cli.core.profile_workers import current_workers

    profile = "ralph" if assistant_id == "ralph" else selected_profile(session_state)
    specialist = profile in TEAMMATES or current_workers.get() is not None
    if (
        not specialist
        and not getattr(session_state, "plan_mode_enabled", False)
        and is_factory_request(user_input, session_state)
    ):
        async for event in iterate_factory_events(user_input, session_state, agent=agent):
            yield event
        return
    from novacode_cli.tracking.usage_tree import (
        UsageTree,
        _current_tree,
        get_current_tree,
        persist_usage_tree,
    )

    previous = get_current_tree()
    tree = previous if previous is not None else UsageTree(session_state.thread_id)
    stream = _iterate_agent_events(
        user_input,
        agent,
        assistant_id,
        session_state,
        backend=backend,
        image_tracker=image_tracker,
        seen_message_ids=seen_message_ids,
        skip_file_mentions=skip_file_mentions,
        legacy_prime=specialist,
    )
    try:
        while True:
            # A consumer may close this generator from a different task. Bind
            # only while advancing it, and restore the caller before yielding.
            token = _current_tree.set(tree)
            try:
                event = await anext(stream)
            except StopAsyncIteration:
                break
            finally:
                _current_tree.reset(token)
            yield event
    finally:
        token = _current_tree.set(tree)
        try:
            await stream.aclose()
        finally:
            _current_tree.reset(token)
            if previous is None and tree.root.totals()["calls"]:
                await persist_usage_tree(tree)


async def _iterate_agent_events(  # noqa: C901, PLR0912, PLR0915
    user_input: str,
    agent,
    assistant_id: str | None,
    session_state,
    *,
    backend=None,
    image_tracker=None,
    seen_message_ids: set[str] | None = None,
    skip_file_mentions: bool = False,
    legacy_prime: bool = True,
) -> AsyncGenerator[Any, None]:
    """Run the agent and yield UI events.

    Yields instances from :mod:`novacode_cli.ui_events`. Terminates with a
    :class:`~novacode_cli.ui_events.Done`, :class:`~novacode_cli.ui_events.Cancelled`,
    or :class:`~novacode_cli.ui_events.Error` event.
    """
    from novacode_cli.agents.ponytail import helper_prompt, is_deactivation_command
    from novacode_cli.config.nova_config import NovaConfig

    compression_config = await asyncio.to_thread(NovaConfig)
    from novacode_cli.security.guardrails import (
        OUTPUT_BLOCKED,
        PIIRedactor,
        blocked_keyword_in,
        review_response,
        text_from_content,
    )

    guardrails = compression_config.get_guardrails()
    pii = PIIRedactor(guardrails.pii_rules) if guardrails.pii_enabled else None
    display_pii = pii if pii is not None and guardrails.apply_to_output else None
    tool_pii = pii if pii is not None and guardrails.apply_to_tool_results else None
    review_enabled = guardrails.safety_review_enabled
    # Nova commits the answer from streamed chunks, not from the post-model
    # state. Buffer prose whenever a display guard or the review needs the whole
    # answer, so a refused or partial value is never rendered first.
    buffer_output = display_pii is not None or review_enabled or bool(guardrails.blocked_keywords)

    if is_deactivation_command(user_input, compression_config.get_compression_mode()):
        try:
            await asyncio.to_thread(compression_config.set_compression_mode, "off")
        except OSError:
            yield ev.Error(message="Could not save compression preference.")
        yield ev.Done(had_response=False)
        return
    command = user_input.split(maxsplit=1)
    if command and command[0].lower() in {
        "/ponytail-" + name for name in ("review", "audit", "debt", "gain", "help")
    }:
        user_input = helper_prompt(user_input)
    loop = asyncio.get_running_loop()
    prime_original_input = user_input

    if getattr(session_state, "plan_mode_enabled", False):
        directive = (
            "[System Directive: You are entering a new planning phase. "
            "Any previous plan approvals have expired. You are currently restricted to "
            "read-only tools. Design a new plan for the request below, and call `exit_plan_mode(plan=...)` "
            "to request user approval. Do NOT call write_todos or attempt to implement yet.]\n\n"
        )
        if not user_input.startswith("[System Directive:"):
            user_input = directive + user_input

    active_goal = getattr(session_state, "active_goal", None)
    goal_in_scope = (
        bool(active_goal)
        and getattr(session_state, "goal_status", "active") == "active"
        and getattr(session_state, "goal_thread_id", session_state.thread_id)
        == session_state.thread_id
    )
    if (
        goal_in_scope
        and not user_input.startswith("[GOAL]")
        and not user_input.startswith("[System Directive:")
    ):
        user_input = f"[GOAL] {active_goal}\n\n{user_input}"

    message_content = await prepare_input_content(
        user_input, image_tracker, skip_file_mentions=skip_file_mentions
    )

    thread_id = session_state.thread_id
    config = build_agent_config(thread_id, assistant_id)
    from novacode_cli.config.config import settings
    from novacode_cli.session.runtime_identity import RuntimeIdentity

    project = getattr(agent, "project", None)
    if not isinstance(project, str):
        project = str(settings.get_workspace_root())
    runtime_session = RuntimeIdentity.from_config(project, config, "").session
    # Session-scoped approvals belong to the user's session, not to each thread: a
    # summoned worker inherits its owner's, so "allow for this session" on a
    # teammate's prompt covers the lead and every other teammate too.
    approval_session = getattr(session_state, "_approval_session", None) or runtime_session
    session_state._approval_session_effective = approval_session
    team_host = getattr(agent, "team_coordinator", None)
    if team_host is None:
        from novacode_cli.teams.host import TeamHost

        team_host = next(
            (
                resource
                for resource in getattr(agent, "runtime_resources", ())
                if isinstance(resource, TeamHost)
            ),
            None,
        )
    team_runtime = team_host.bind_session(session_state) if team_host is not None else None

    agent_display_name = get_agent_display_name(assistant_id)
    agent_colors = (
        get_agent_color(assistant_id)
        if assistant_id and assistant_id != "nova-agent"
        else (COLORS["success"] if assistant_id == "nova-agent" else COLORS["agent"])
    )
    if assistant_id in {"nova-agent", "nova"}:
        agent_display_name = "Nova"
    from novacode_cli.agents.profiles import selected_profile, speaker_identity

    profile = selected_profile(session_state)
    if assistant_id == "ralph":
        profile = "ralph"
    if profile is not None:
        agent_display_name, agent_colors = speaker_identity(profile)

    # Pre-flight guardrails: refuse before any model call. ContentFilterMiddleware
    # enforces the same rule inside the graph; this path gives both UIs a clean
    # refusal instead of a turn that silently jumps to the end.
    request_text = text_from_content(message_content)
    block_reason = None
    if blocked_keyword_in(request_text, guardrails.blocked_keywords):
        block_reason = "it contains a configured blocked term"
    elif guardrails.pii_enabled and guardrails.apply_to_input and pii is not None:
        blocking_type = pii.blocking_type(request_text)
        if blocking_type:
            block_reason = f"it contains {blocking_type} data configured to block"
    if block_reason:
        yield ev.AssistantMessage(
            text=f"Nova blocked this request because {block_reason}.",
            agent_name=agent_display_name,
            agent_color=agent_colors,
        )
        yield ev.Done(had_response=True)
        return

    if seen_message_ids is None:
        seen_message_ids = set()
    seen_before_turn = set(seen_message_ids)

    file_op_tracker = get_session_file_op_tracker(assistant_id=assistant_id, backend=backend)
    subagent_tracker = SubagentTracker()

    # Watches the model's own prose for a verbatim-repeat cycle — a failure
    # no tool-loop guard can see, because no tool is ever called.
    text_guard = TextRepetitionGuard()

    displayed_tool_ids: set[str] = set()
    tool_call_buffers: dict[str | int, dict] = {}
    streamed_reasoning_ids: set[tuple[str, str | None]] = set()
    tool_call_to_name: dict[str, str] = {}
    pending_text = ""
    current_ai_message_id: str | None = None
    _post_summarization = False
    compaction_status_started = False
    summary_preview_suppressed = False
    preview_started = False
    has_responded = False
    _streamed_pending = False  # whether TextDelta(s) were emitted for the buffer

    captured = ev.UsageUpdate()
    context_shown = None  # last call and count sent to the UI as ContextUsage
    usage_calls: dict[object, tuple[int, int, int, int]] = {}
    compacted = False
    compaction_finished = False
    usage_after_compaction = False

    # Drain any Nova events queued by the middleware (review cycles, skill
    # activity) into proper ContextMessage events for both UIs.
    def _drain_nova_events() -> list:
        try:
            from novacode_cli.events import nova_event_log

            events: list[ev.ContextMessage] = []
            for etype, icon, color, msg in nova_event_log.drain(runtime_session):
                events.append(
                    ev.ContextMessage(message=msg, event_type=etype, icon=icon, color=color)
                )
            if team_runtime is not None:
                events.extend(team_runtime.drain_events())
            return events
        except Exception:
            return []

    # Turn boundary: release any held phrases so this turn opens with fresh
    # wording, then hold this one for the rest of the turn. It must be the
    # *sticky* form: the TUI rebuilds its status on every streamed token behind
    # an `if self._activity != <phrase>` guard, and a phrase that re-rolled per
    # call would defeat that guard. Both UIs consume this one message, so a
    # reset here is what gives the console REPL per-turn variety too.
    status_phrases.reset()
    yield ev.StatusUpdate(
        status_phrases.status_line("thinking", agent_display_name, sticky_phrase=True)
    )
    for _ctx in _drain_nova_events():
        yield _ctx

    def _flush_events() -> list:
        """Finalize buffered prose into events.

        Returns ``[AssistantMessage]`` to commit, ``[TextDiscard]`` to drop a
        live preview that was suppressed (internal context / dedup), or ``[]``.
        A suppressed library-summarization block also appends a
        ``ContextMessage`` so the retraction is not silent.
        """
        nonlocal pending_text, current_ai_message_id, _post_summarization
        nonlocal has_responded, _streamed_pending
        nonlocal summary_preview_suppressed, preview_started, compaction_status_started

        def _discard(notice: str | None = None) -> list:
            nonlocal pending_text, current_ai_message_id, _streamed_pending
            nonlocal summary_preview_suppressed, preview_started
            pending_text = ""
            current_ai_message_id = None
            had = _streamed_pending
            _streamed_pending = False
            summary_preview_suppressed = False
            preview_started = False
            out: list = [ev.TextDiscard()] if had else []
            if notice:
                out.append(
                    ev.ContextMessage(
                        message=notice,
                        event_type="nova_auto_compact",
                        icon="✓",
                        color="dim",
                    )
                )
            return out

        if not pending_text.strip():
            return _discard()

        # A summarization block is recognizable on its own (it carries a
        # "Session Intent" section), so key off the TEXT rather than the
        # _post_summarization flag: that flag is only set from a main-agent
        # `updates` chunk, which does not always arrive before the summary
        # streams — and when it didn't, the block was announced as a plain
        # discard or shown outright.
        if looks_like_summarization_output(pending_text):
            _post_summarization = False
            # Fallback for providers that stream the summary before the graph's
            # state update. The TUI holds the heading prefix, so it can replace
            # the hidden internal block with the compaction animation.
            out = _discard()
            if not compaction_status_started:
                compaction_status_started = True
                out.append(
                    ev.ContextMessage(
                        message="Context is compacting",
                        event_type="nova_compaction_start",
                        icon="⟳",
                        color="dim",
                    )
                )
            return out

        if _post_summarization:
            _post_summarization = False

        if is_internal_context_text(pending_text):
            # Internal context echo — never shown to the user.
            return _discard()

        if current_ai_message_id and current_ai_message_id in seen_message_ids:
            return _discard()

        text = pending_text.rstrip()
        if display_pii is not None:
            text = display_pii.redact(text)
        if guardrails.blocked_keywords and blocked_keyword_in(text, guardrails.blocked_keywords):
            text = OUTPUT_BLOCKED
        msg = ev.AssistantMessage(
            text=text, agent_name=agent_display_name, agent_color=agent_colors
        )
        if current_ai_message_id:
            seen_message_ids.add(current_ai_message_id)
        current_ai_message_id = None
        pending_text = ""
        summary_preview_suppressed = False
        preview_started = False
        has_responded = True
        _streamed_pending = False
        return [msg]

    review_model: Any = None
    review_notice_shown = False

    async def _flush_events_checked() -> list:
        """Flush prose, running the optional model review before commit."""
        nonlocal review_model, review_notice_shown
        events = _flush_events()
        if not review_enabled:
            return events
        out: list = []
        for event in events:
            if not isinstance(event, ev.AssistantMessage) or not event.text.strip():
                out.append(event)
                continue
            if review_model is None:
                from novacode_cli.config.model_create import create_model

                review_model = await asyncio.to_thread(create_model)
            verdict = await review_response(
                request=prime_original_input,
                response=event.text,
                model=review_model,
            )
            if verdict.allowed:
                out.append(event)
                if verdict.skipped and not review_notice_shown:
                    review_notice_shown = True
                    out.append(
                        ev.ContextMessage(
                            message=f"Safety review skipped: {verdict.reason}.",
                            event_type="nova_guardrails",
                            icon="!",
                            color="yellow",
                        )
                    )
            else:
                out.append(
                    ev.AssistantMessage(
                        text=(
                            "Nova withheld this response.\n\n"
                            f"Reason: {verdict.reason or 'the safety review rejected it.'}"
                        ),
                        agent_name=event.agent_name,
                        agent_color=event.agent_color,
                        is_subagent=event.is_subagent,
                    )
                )
        return out

    # Seed dedup set with pre-existing messages.
    pre_stream_msg_count: int | None = None
    # A summarization event already present before this turn is not news; only a
    # NEW one means the library compacted during it (see compaction detection).
    _pre_summarization_event = None
    try:
        _pre_state = await agent.aget_state(config)
        _pre_msgs = _pre_state.values.get("messages", [])
        _pre_summarization_event = _pre_state.values.get("_summarization_event")
        pre_stream_msg_count = len(_pre_msgs)
        for _m in _pre_msgs:
            _mid = getattr(_m, "id", None)
            if _mid:
                seen_message_ids.add(_mid)
    except Exception:
        pass

    stream_input: Any = {"messages": [{"role": "user", "content": message_content}]}
    # Pair the active rubric (set via `/goal rubric <criteria>`) with the run so
    # RubricMiddleware's grader holds the output to those criteria. Absent ⇒ the
    # middleware is a no-op, so this adds nothing when no rubric is set.
    _active_rubric = (
        getattr(session_state, "active_rubric", None)
        if (not active_goal or goal_in_scope)
        and not getattr(session_state, "plan_mode_enabled", False)
        else None
    )
    # The checkpointer retains omitted fields; explicitly clear a rubric when
    # the goal pauses, completes, or is cleared so old criteria cannot leak.
    stream_input["rubric"] = _active_rubric or ""
    _current_stream_gen: Any = None

    from novacode_cli.tools.plan_mode_tools import _auto_approve_var

    auto_approve_val = bool(getattr(session_state, "auto_approve", False))
    token = _auto_approve_var.set(auto_approve_val)

    from novacode_cli.prime import PrimeRun, current_run, receipt

    prime_run = (
        PrimeRun(session_state, prime_original_input)
        if legacy_prime and getattr(session_state, "prime_enabled", False) is True
        else None
    )
    prime_token = current_run.set(prime_run)
    from novacode_cli.handoff import HandoffRun, current_handoff

    handoff_run = None
    handoff_token = current_handoff.set(None)
    from novacode_cli.config.plan_mode import active_plan_session

    plan_session_token = active_plan_session.set(session_state)
    from novacode_cli.agents.profiles import current_profile
    from novacode_cli.core.profile_workers import ProfileWorkers, current_workers

    profile_token = current_profile.set(profile)
    parent_workers = current_workers.get()
    workers = ProfileWorkers(agent, backend, assistant_id, session_state, parent_workers)
    workers_token = current_workers.set(workers)
    if parent_workers is None and workers.team:
        # Lets the UI hand a mid-turn "@serena ..." to that teammate (deliver_from_user).
        session_state._team_workers = workers
    from novacode_cli.security.approval_context import current_user_request

    owner_request = (
        current_user_request.get() or "" if parent_workers is not None else prime_original_input
    )
    approval_request_token = current_user_request.set(owner_request)
    from novacode_cli.core.code_approvals import CodeApprovals, current_code_approvals

    code_approvals = CodeApprovals(lambda: session_state.thread_id == thread_id)
    code_approvals_token = current_code_approvals.set(code_approvals)
    prime_outcome = "interrupted"

    # Resuming after an interrupt restarts LangGraph's recursion counter, so a
    # rejection the *policy* resolves on its own (plan-mode block, deny rule) can
    # spin forever: reject -> model retries the same call -> reject -> ... with no
    # user in the way and no step limit to hit. No tool-loop guard sees it
    # (the tool never executes), so cap the streak here.
    auto_reject_streak = 0
    announced_memories: set[tuple[str, str, str, str]] = set()

    try:
        if getattr(session_state, "handoff_enabled", False) is True:
            handoff_run = await asyncio.to_thread(
                HandoffRun,
                session_state,
                prime_original_input,
                assistant_id or "nova-agent",
            )
            current_handoff.set(handoff_run)
        if handoff_run is not None and handoff_run.error:
            yield ev.ContextMessage(handoff_run.error, event_type="nova_handoff_status")
        if handoff_run is not None and handoff_run.skill_warning:
            yield ev.ContextMessage(handoff_run.skill_warning, event_type="nova_handoff_status")
        if prime_run is not None:
            yield ev.ContextMessage(
                "Prime · Define · 0/6 checkpoints",
                event_type="nova_prime_progress",
                icon="◆",
                color="cyan",
                record_id=prime_run.report["id"],
                data=prime_run.progress(),
            )
        while True:
            interrupt_occurred = False
            user_prompted = False
            hitl_response: dict[str, Any] = {}
            command_state_update: dict = {}
            # Collected interrupts to resolve after the stream pauses:
            # list of (interrupt_id, kind, payload)
            pending_interrupts: list[tuple[str, str, Any]] = []
            subagent_tracker.clear()
            current_ai_message_id = None
            # task_id -> last status emitted for an async (remote) dispatch. The
            # launch/check/update tools each write the task back into graph state,
            # so the same entry arrives repeatedly; only a status change is news.
            emitted_async: dict[str, str] = {}
            # Subagent message ids whose text already streamed as chunks, so the
            # whole message that follows is not previewed a second time.
            preview_streamed: set = set()

            graph_stream = scoped_stream(
                traced_stream(
                    agent.astream(
                        stream_input,
                        # "custom" carries the quickjs eval bridge's per-dispatch
                        # subagent events, which is how a fan-out is visible while it
                        # runs. Anything else on that stream is ignored downstream.
                        stream_mode=["updates", "messages", "custom"],
                        subgraphs=True,
                        config=config,
                        durability="exit",
                    )
                ),
                "main",
            )

            _current_stream_gen = workers.merge_stream(_safe_stream(graph_stream))
            async for chunk in _current_stream_gen:
                # Surface any Nova learning events (review cycles) as they happen
                # so the UI's live indicator updates mid-turn rather than only at
                # turn boundaries.
                for _ctx in _drain_nova_events():
                    yield _ctx

                if isinstance(
                    chunk, (ev.SubagentTask, ev.SubagentPreview, ev.TeamNote, ev.InterruptRequest)
                ):
                    if not isinstance(chunk, ev.InterruptRequest) or not chunk.future.done():
                        yield chunk
                    continue
                if not isinstance(chunk, tuple) or len(chunk) != 3:
                    continue
                _namespace, current_stream_mode, data = chunk

                if current_stream_mode == "custom":
                    if isinstance(data, dict) and data.get("type") == "nova_memory_read":
                        name = " ".join(str(data.get("name") or "").split())[:200]
                        path = " ".join(str(data.get("path") or "").split())[:2000]
                        action = str(data.get("action") or "")
                        key = (str(_namespace), action, name, path)
                        if name and action in {"recall", "read"} and key not in announced_memories:
                            announced_memories.add(key)
                            verb = "Recalling" if action == "recall" else "Reading"
                            yield ev.ContextMessage(
                                message=f"{verb} memory: {name}" + (f" · {path}" if path else ""),
                                event_type="nova_memory_read",
                                icon="📖",
                                color="cyan",
                            )
                        continue
                    if isinstance(data, dict) and data.get("type") == "nova_skill_read":
                        name = " ".join(str(data.get("name") or "").split())[:200]
                        if name:
                            yield ev.ContextMessage(
                                message=f"Reading skill: {name}",
                                event_type="nova_skill_read",
                                icon="📖",
                                color="cyan",
                            )
                        continue
                    if isinstance(data, dict) and data.get("type") == "nova_code_approval":
                        pending = code_approvals.pending.get(data.get("id"))
                        if pending is not None and code_approvals.active:
                            payload, future = pending
                            if not future.done():
                                if session_state.thread_id != thread_id:
                                    code_approvals.close()
                                    continue
                                approval_payload = {
                                    **payload,
                                    "requires_owner_approval": True,
                                    "approval_session": approval_session,
                                }
                                notice = session_state.add_notification(
                                    level="approval",
                                    title="Tool action requires approval",
                                    message=format_interrupt_notification("tool", approval_payload),
                                    source="system",
                                    action_id=data["id"],
                                    action_type="approve",
                                )
                                session_state.register_pending_approval(data["id"], future)
                                try:
                                    yield ev.InterruptRequest(
                                        kind="tool", payload=approval_payload, future=future
                                    )
                                    await future
                                    if session_state.thread_id != thread_id:
                                        code_approvals.close()
                                finally:
                                    session_state.dismiss_notification(notice)
                        continue
                    if (
                        prime_run is not None
                        and prime_run.is_current()
                        and isinstance(data, dict)
                        and data.get("type") == "nova_prime_checkpoint"
                        and data.get("run_id") == prime_run.report["id"]
                    ):
                        yield ev.ContextMessage(
                            message=f"Prime · {prime_run.report['phase'].title()} · "
                            f"{len(prime_run.report['checkpoints'])}/6 checkpoints",
                            event_type="nova_prime_progress",
                            icon="◆",
                            color="cyan",
                            record_id=prime_run.report["id"],
                            data=prime_run.progress(),
                        )
                        continue
                    if isinstance(data, dict) and data.get("type") == "nova_route":
                        yield ev.ContextMessage(
                            message=(
                                f"Router used the default route: {data['reason']}"
                                if data.get("reason")
                                else ""
                            ),
                            event_type="nova_route",
                            data=data,
                        )
                        continue
                    if isinstance(data, dict) and data.get("type") == "nova_model_retry":
                        phase = data.get("phase")
                        if phase == "retry":
                            yield ev.StatusUpdate(
                                f"Retrying model request · {data.get('attempt')}/{data.get('maximum')}…"
                            )
                        elif phase == "recovered":
                            yield ev.StatusUpdate("thinking…")
                        continue
                    # Sent by ContextCompactionMiddleware before it asks for a
                    # summary: that call does not stream, so without this the UI
                    # would sit silent for as long as the summary takes.
                    if isinstance(data, dict) and data.get("type") == "nova_compaction_start":
                        subagent_task_id = data.get("subagent_task_id")
                        if subagent_task_id:
                            yield ev.SubagentCompaction(str(subagent_task_id), True)
                            continue
                        compaction_finished = False
                        usage_after_compaction = False
                        if not compaction_status_started:
                            compaction_status_started = True
                            yield ev.ContextMessage(
                                message="Context is compacting",
                                event_type="nova_compaction_start",
                                icon="⟳",
                                color="dim",
                            )
                        continue
                    # ...and after it, whether it worked or not, so the status
                    # ends with the summary rather than with the turn.
                    if isinstance(data, dict) and data.get("type") in (
                        "nova_compaction_end",
                        "nova_compaction_failed",
                    ):
                        subagent_task_id = data.get("subagent_task_id")
                        if subagent_task_id:
                            yield ev.SubagentCompaction(str(subagent_task_id), False)
                            continue
                        compaction_finished = True
                        usage_after_compaction = False
                        if compaction_status_started:
                            compaction_status_started = False
                            ok = data["type"] == "nova_compaction_end"
                            yield ev.ContextMessage(
                                message="Context compacted"
                                if ok
                                else "Context summary failed; continuing with the full history",
                                event_type=data["type"],
                                icon="⟳",
                                color="dim" if ok else "yellow",
                            )
                        continue
                    # A fan-out's tasks, one event each as they start and finish.
                    # The mapper rejects every other custom payload, so middleware
                    # writing to this stream costs nothing here.
                    _task = task_from_custom_event(data, now=time.time())
                    if _task is not None:
                        yield _task
                    continue

                if current_stream_mode == "updates":
                    if not isinstance(data, dict):
                        continue

                    chunk_data = None
                    for _node_state in data.values():
                        if isinstance(_node_state, dict):
                            if chunk_data is None:
                                chunk_data = _node_state
                            if "todos" in _node_state:
                                _new_todos = _node_state["todos"]
                                yield ev.TodoUpdate(
                                    todos=_new_todos,
                                    agent_name=_node_state.get("agent_name"),
                                )
                                break

                    # Async (remote) subagents, at dispatch rather than at turn end.
                    # `start_async_task` returns a Command whose state update carries
                    # the new task, so the row is available here the moment the
                    # launch tool returns. The Done-time watcher is the only other
                    # source, which is why these rows used to appear a whole turn
                    # late. It still owns completion notifications (6s polling).
                    for _node_state in data.values():
                        if not isinstance(_node_state, dict):
                            continue
                        _async_tasks = _node_state.get("async_tasks")
                        if not isinstance(_async_tasks, dict):
                            continue
                        for _entry in _async_tasks.values():
                            _row = task_from_async_entry(_entry, now=time.time())
                            if _row is None:
                                continue
                            if emitted_async.get(_row.task_id) == _row.status:
                                continue
                            emitted_async[_row.task_id] = _row.status
                            yield _row

                    if "__interrupt__" in data:
                        interrupts: list[Interrupt] = data["__interrupt__"]
                        for interrupt_obj in interrupts:
                            interrupt_value = interrupt_obj.value
                            # ask_question interrupt
                            if isinstance(interrupt_value, dict) and (
                                interrupt_value.get("type") == "question"
                                or (
                                    interrupt_value.get("type") == "tool"
                                    and interrupt_value.get("name")
                                    in ("ask_question", "ask_user_question")
                                )
                            ):
                                pending_interrupts.append(
                                    (
                                        interrupt_obj.id,
                                        "question",
                                        interrupt_value.get("request", {}),
                                    )
                                )
                                interrupt_occurred = True
                                continue
                            # plan approval interrupt
                            if (
                                isinstance(interrupt_value, dict)
                                and interrupt_value.get("type") == "plan_approval"
                            ):
                                pending_interrupts.append(
                                    (interrupt_obj.id, "plan", interrupt_value)
                                )
                                interrupt_occurred = True
                                continue
                            # generic tool HITL interrupt
                            try:
                                validated = _HITL_REQUEST_ADAPTER.validate_python(interrupt_value)
                                pending_interrupts.append(
                                    (
                                        interrupt_obj.id,
                                        "tool",
                                        {**validated, "approval_session": approval_session},
                                    )
                                )
                                interrupt_occurred = True
                            except ValidationError as e:
                                yield ev.Error(f"Invalid HITL request data: {e}")
                                raise

                    # summarization detection
                    if chunk_data and isinstance(chunk_data, dict):
                        _msgs = chunk_data.get("messages")
                        if _msgs is not None:
                            if hasattr(_msgs, "value"):
                                _msgs = _msgs.value
                            if not isinstance(_msgs, list):
                                try:
                                    _msgs = list(_msgs)
                                except TypeError:
                                    _msgs = []
                            for _msg in _msgs:
                                # A summary already in the thread (a /resume seed)
                                # comes back whenever a node rewrites the history.
                                if (
                                    getattr(_msg, "additional_kwargs", {}).get("lc_source")
                                    == "summarization"
                                    and getattr(_msg, "id", None) not in seen_message_ids
                                ):
                                    _post_summarization = True
                                    if not compaction_status_started:
                                        compaction_status_started = True
                                        yield ev.ContextMessage(
                                            message="Context is compacting",
                                            event_type="nova_compaction_start",
                                            icon="⟳",
                                            color="dim",
                                        )
                                    break

                elif current_stream_mode == "messages":
                    is_main_agent = _namespace == ()
                    is_subagent = _namespace != ()
                    subagent_type_for_ns = _namespace[0] if is_subagent and _namespace else None

                    if not isinstance(data, tuple) or len(data) != 2:
                        continue
                    message, _metadata = data
                    # Which panel row this subagent message belongs to (stamped by
                    # the task tool, see core_agent._build_task_tool_with_task_id).
                    preview_id = (
                        _metadata.get(TASK_ID_METADATA_KEY)
                        if is_subagent and isinstance(_metadata, dict)
                        else None
                    )

                    # Hermes runs its review/skill-refine model calls out-of-band
                    # as fire-and-forget asyncio tasks spawned from inside the
                    # agent's model call. Those tasks inherit LangGraph's message
                    # streaming callback via contextvars, so their full output
                    # (e.g. a regenerated SKILL.md) would otherwise surface here as
                    # a "Nova" assistant message. They're tagged nova_oob — drop
                    # them; their user-facing notices come via nova_event_log.
                    # Summary requests must not replace main-model context usage.
                    if isinstance(_metadata, dict) and (
                        _metadata.get("nova_oob")
                        or _metadata.get("lc_source") == "summarization"
                        or "hermes" in (_metadata.get("tags") or [])
                    ):
                        continue

                    _ckpt_ns = (
                        _metadata.get("langgraph_checkpoint_ns", "")
                        if isinstance(_metadata, dict)
                        else ""
                    )
                    if _ckpt_ns and "before_model" in _ckpt_ns:
                        continue

                    if getattr(message, "id", None) in seen_before_turn:
                        continue
                    message_already_seen = getattr(message, "id", None) in seen_message_ids
                    if isinstance(message, HumanMessage):
                        continue

                    if isinstance(message, ToolMessage):
                        async for _e in _handle_tool_message(
                            message,
                            namespace=_namespace,
                            is_main_agent=is_main_agent,
                            is_subagent=is_subagent,
                            tool_call_to_name=tool_call_to_name,
                            displayed_tool_ids=displayed_tool_ids,
                            seen_message_ids=seen_message_ids,
                            file_op_tracker=file_op_tracker,
                            subagent_tracker=subagent_tracker,
                            agent_display_name=agent_display_name,
                            flush_text=_flush_events_checked,
                            preview_task_id=preview_id,
                            pii_redactor=tool_pii,
                        ):
                            yield _e
                        continue

                    # Build content blocks
                    if hasattr(message, "content_blocks"):
                        blocks: list[dict] = message.content_blocks
                    else:
                        blocks = []
                        raw = getattr(message, "content", "")
                        if isinstance(raw, str) and raw:
                            blocks.append({"type": "text", "text": raw})
                        elif isinstance(raw, list):
                            for item in raw:
                                if isinstance(item, dict):
                                    blocks.append(item)
                                elif isinstance(item, str) and item:
                                    blocks.append({"type": "text", "text": item})
                        for tc in getattr(message, "tool_call_chunks", []) or []:
                            if isinstance(tc, dict):
                                blocks.append({"type": "tool_call_chunk", **tc})

                    # Usage capture (main agent). MUST run before the empty-blocks
                    # early-continue below: providers (Ollama, OpenAI, Anthropic)
                    # attach usage_metadata to a *final chunk with empty content*,
                    # which has no blocks — skipping it here lost all token counts.
                    if is_main_agent:
                        from types import SimpleNamespace

                        from novacode_cli.tracking.usage_tree import _extract_usage

                        usage = _extract_usage(
                            SimpleNamespace(generations=[[SimpleNamespace(message=message)]])
                        )
                        if usage:
                            cache_read = usage.get("cache_read_tokens", 0)
                            cache_create = usage.get("cache_creation_tokens", 0)
                            actual = usage.get("input_tokens", 0)
                            out = usage.get("output_tokens", 0)
                            if actual or out:
                                metadata = _metadata if isinstance(_metadata, dict) else {}
                                call_id = getattr(message, "id", None) or (
                                    metadata.get("langgraph_step"),
                                    metadata.get("langgraph_node"),
                                    metadata.get("langgraph_checkpoint_ns"),
                                )
                                old_input, old_output, old_cache_read, old_cache_create = (
                                    usage_calls.get(call_id, (0, 0, 0, 0))
                                )
                                usage_calls[call_id] = (
                                    max(old_input, actual),
                                    max(old_output, out),
                                    max(old_cache_read, int(cache_read or 0)),
                                    max(old_cache_create, int(cache_create or 0)),
                                )
                                call_usage = usage_calls[call_id]
                                captured.input_tokens, captured.output_tokens = call_usage[:2]
                                if compaction_finished and captured.input_tokens > 0:
                                    usage_after_compaction = True
                                captured.cache_read_tokens = sum(u[2] for u in usage_calls.values())
                                captured.cache_creation_tokens = sum(
                                    u[3] for u in usage_calls.values()
                                )
                                captured.session_tokens = sum(
                                    i + o for i, o, _, _ in usage_calls.values()
                                )
                                captured.session_input_tokens = sum(
                                    i for i, _, _, _ in usage_calls.values()
                                )
                                context = (call_id, captured.input_tokens)
                                if captured.input_tokens > 0 and context != context_shown:
                                    context_shown = context
                                    yield ev.ContextUsage(captured.input_tokens)

                    _is_completed_msg = type(message).__name__ == "AIMessage"
                    reasoning_key = (str(_namespace), getattr(message, "id", None))
                    # PII is opt-in and its live surface is buffered: exposing
                    # partial reasoning could leak a value split across chunks.
                    thought = (
                        reasoning_text(message, blocks)
                        if is_main_agent and display_pii is None
                        else ""
                    )
                    if thought and (
                        not _is_completed_msg
                        or reasoning_key[1] is None
                        or reasoning_key not in streamed_reasoning_ids
                    ):
                        yield ev.ReasoningDelta(thought)
                        if reasoning_key[1] is not None:
                            streamed_reasoning_ids.add(reasoning_key)
                        if text_guard.feed(thought):
                            raise _RepetitionLoop

                    if message_already_seen or not blocks:
                        continue

                    _completed_accumulated = False
                    if (
                        is_main_agent
                        and _is_completed_msg
                        and pending_text
                        and current_ai_message_id != getattr(message, "id", None)
                    ):
                        # Pending deltas belong to an EARLIER streamed id, while
                        # the completed message carries a different id: flush
                        # the pending prose first so the completed text does
                        # not merge it under the new id.
                        for _e in await _flush_events_checked():
                            yield _e
                    for block in blocks:
                        btype = block.get("type")
                        if btype == "text" and block.get("thought") is not True:
                            text = block.get("text", "")
                            if text and is_main_agent and _is_completed_msg:
                                # A completed message (non-streaming provider)
                                # has no deltas behind it: accumulate all its
                                # text blocks and flush ONCE after the loop —
                                # the first flush marks the id seen, so flushing
                                # per block dropped blocks 2+ of the message.
                                if not _completed_accumulated:
                                    _completed_accumulated = True
                                    if pending_text and current_ai_message_id == getattr(
                                        message, "id", None
                                    ):
                                        # Streamed deltas for this id are stale
                                        # duplicates of the full text.
                                        pending_text = ""
                                current_ai_message_id = getattr(message, "id", None)
                                pending_text += text
                                if text_guard.feed(text):
                                    raise _RepetitionLoop
                            elif text and is_main_agent and not _is_completed_msg:
                                current_ai_message_id = getattr(message, "id", None)
                                pending_text += text
                                if looks_like_summarization_output(pending_text):
                                    summary_preview_suppressed = True
                                    if not compaction_status_started:
                                        compaction_status_started = True
                                        yield ev.ContextMessage(
                                            message="Context is compacting",
                                            event_type="nova_compaction_start",
                                            icon="⟳",
                                            color="dim",
                                        )
                                if (
                                    not buffer_output
                                    and not summary_preview_suppressed
                                    and (
                                        preview_started
                                        or not _could_be_session_intent_heading(pending_text)
                                    )
                                ):
                                    preview_text = text if preview_started else pending_text
                                    preview_started = True
                                    _streamed_pending = True
                                    yield ev.TextDelta(preview_text)
                                if text_guard.feed(text):
                                    raise _RepetitionLoop
                            elif text and preview_id and display_pii is None:
                                # Chunks as they stream; a model that does not
                                # stream delivers one whole message instead.
                                _mid = getattr(message, "id", None)
                                if not _is_completed_msg:
                                    preview_streamed.add(_mid)
                                    yield ev.SubagentPreview(preview_id, "text", text)
                                elif _mid not in preview_streamed:
                                    yield ev.SubagentPreview(preview_id, "text", text)
                        elif btype in ("tool_call_chunk", "tool_call"):
                            async for _e in _handle_tool_call_chunk(
                                block,
                                is_main_agent=is_main_agent,
                                namespace=_namespace,
                                subagent_type_for_ns=subagent_type_for_ns,
                                tool_call_buffers=tool_call_buffers,
                                displayed_tool_ids=displayed_tool_ids,
                                tool_call_to_name=tool_call_to_name,
                                file_op_tracker=file_op_tracker,
                                subagent_tracker=subagent_tracker,
                                flush_text=_flush_events_checked,
                                preview_task_id=preview_id,
                            ):
                                # The agent can self-engage plan mode: when it calls
                                # enter_plan_mode, flip the session flag so the
                                # pre-HITL gate (check_plan_mode_blocked) starts
                                # blocking writes/shell for the rest of the turn —
                                # making the agent read-only until exit_plan_mode is
                                # approved. exit_plan_mode's approval clears it.
                                if (
                                    isinstance(_e, ev.ToolCall)
                                    and _e.name == "enter_plan_mode"
                                    and is_main_agent
                                ):
                                    try:
                                        session_state.plan_mode_enabled = True
                                    except Exception:  # noqa: BLE001
                                        pass
                                # A tool call is proof the turn is advancing, so
                                # prose repeats from before it must not count
                                # toward the "going nowhere" verdict. The guard
                                # exists for prose with NO tool calls at all;
                                # without this reset it killed long productive
                                # turns whose narration repeats around each step.
                                if isinstance(_e, ev.ToolCall):
                                    text_guard.note_progress()
                                yield _e

                    if getattr(message, "chunk_position", None) == "last":
                        # Flush the same chunk's own pending prose BEFORE marking
                        # its id seen; _flush_events discards prose whose id is
                        # already in seen_message_ids, so marking first silently
                        # dropped the whole streamed answer when the final chunk
                        # shares its id with the delta chunks.
                        for _e in await _flush_events_checked():
                            yield _e
                        if hasattr(message, "id"):
                            seen_message_ids.add(message.id)
                    if is_main_agent and _is_completed_msg and pending_text:
                        # One flush for the whole completed message so all its
                        # text blocks commit together under a single id.
                        for _e in await _flush_events_checked():
                            yield _e

            _current_stream_gen = None

            # Flush any trailing prose.
            for _e in await _flush_events_checked():
                yield _e

            # Resolve interrupts (graph is paused).
            if interrupt_occurred:
                any_rejected = False
                plan_approved = False
                plan_handoff_required = False
                # (plan text, approved by Nova itself?) for the approved plan.
                approved_plan: tuple[str, bool] | None = None
                # Plans always require the owner; auto-approve applies to tool actions.
                from novacode_cli.ui.hitl_approval import evaluate_tool_actions

                for interrupt_id, kind, payload in pending_interrupts:
                    # Pre-HITL policy gate: auto-resolve the actions that don't need
                    # a prompt (policy-allow → approve, policy-deny → reject, plus
                    # plan-mode/auto_approve) so the safe majority never interrupts
                    # and hard-denies block without asking. Only a genuine "ask"
                    # falls through to surface an InterruptRequest + notification.
                    _policy_resolutions: list[dict | None] | None = None
                    if kind == "tool":
                        try:
                            _policy_resolutions = await asyncio.to_thread(
                                evaluate_tool_actions,
                                payload,
                                session_state,
                                plan_mode_enabled=getattr(
                                    session_state, "plan_mode_enabled", False
                                ),
                                user_request=owner_request
                                if parent_workers is not None
                                else message_content,
                            )
                        except Exception:  # noqa: BLE001 — never break the turn
                            _policy_resolutions = None
                        if _policy_resolutions is not None and all(
                            r is not None for r in _policy_resolutions
                        ):
                            _decided = [r for r in _policy_resolutions if r is not None]
                            hitl_response[interrupt_id] = {"decisions": _decided}
                            if any(d.get("type") == "reject" for d in _decided):
                                any_rejected = True
                            action_requests = (
                                payload.get("action_requests", [])
                                if isinstance(payload, dict)
                                else []
                            )
                            for index, decision in enumerate(_decided):
                                source = decision.get("approval_source")
                                if source not in {"decision_model", "safety_filter", "unavailable"}:
                                    continue
                                action = (
                                    action_requests[index]
                                    if index < len(action_requests)
                                    and isinstance(action_requests[index], dict)
                                    else {}
                                )
                                approved = decision.get("type") == "approve"
                                action_name = action.get("name", "tool action")
                                if approved:
                                    model_name = decision.get("decision_model", "Decision model")
                                    message = f"Decision model {model_name} approved {action_name}"
                                    icon, color = "✓", "green"
                                else:
                                    if source == "safety_filter":
                                        message = f"Safety filter rejected {action_name}"
                                    elif source == "unavailable":
                                        message = (
                                            f"Decision model unavailable; rejected {action_name}"
                                        )
                                    else:
                                        model_name = decision.get(
                                            "decision_model", "Decision model"
                                        )
                                        message = (
                                            f"Decision model {model_name} rejected {action_name}"
                                        )
                                    icon, color = "✗", "red"
                                    if decision.get("reason"):
                                        message += f" · {decision['reason']}"
                                yield ev.ContextMessage(message, icon=icon, color=color)
                            continue

                    # A genuine ask remains interactive even in auto mode.
                    # Resolvers must not run the reviewer a second time.
                    approval_payload = (
                        {**payload, "requires_owner_approval": True} if kind == "tool" else payload
                    )
                    fut: asyncio.Future = loop.create_future()

                    # Raise the notification BEFORE surfacing the interrupt, so the
                    # badge/notification hook fire the moment approval is needed —
                    # not after the modal is answered. Automatically resolved
                    # tool actions already continued above; every remaining ask
                    # needs an owner response, including plans in auto mode.
                    _notif_id: str | None = None
                    if kind in ("tool", "plan", "question"):
                        _notif_msg = (
                            "Plan requires approval"
                            if kind == "plan"
                            else (
                                "Tool action requires approval"
                                if kind == "tool"
                                else "Question requires response"
                            )
                        )
                        try:
                            _notif_id = session_state.add_notification(
                                level="approval",
                                title=_notif_msg,
                                message=format_interrupt_notification(kind, approval_payload),
                                source="system",
                                action_id=interrupt_id,
                                action_type=("approve" if kind in ("tool", "plan") else "select"),
                            )
                            session_state.register_pending_approval(interrupt_id, fut)
                        except Exception:  # noqa: BLE001 — never break the turn on a notification
                            pass

                    user_prompted = True
                    yield ev.InterruptRequest(kind=kind, payload=approval_payload, future=fut)
                    response = await fut

                    # Resolved (via the modal or /notifications) — clear the badge
                    # so a settled approval doesn't linger as "pending".
                    if _notif_id is not None:
                        try:
                            session_state.dismiss_notification(_notif_id)
                        except Exception:  # noqa: BLE001
                            pass
                    if kind == "tool":
                        _user_decisions = list(response.get("decisions", []))
                        # Overlay policy verdicts onto the user's batch decision:
                        # policy-decided slots (allow/deny) win, only the "ask"
                        # slots take the user's choice — so a hard deny in a mixed
                        # batch is honored even if the user approved the prompt.
                        if _policy_resolutions is not None:
                            _final: list[dict] = []
                            for _i, _r in enumerate(_policy_resolutions):
                                if _r is not None:
                                    _final.append(_r)
                                elif _i < len(_user_decisions):
                                    _final.append(_user_decisions[_i])
                                else:
                                    _asked = (
                                        payload.get("action_requests", [])
                                        if isinstance(payload, dict)
                                        else []
                                    )
                                    _what = (
                                        _asked[_i].get("name", "this action")
                                        if _i < len(_asked) and isinstance(_asked[_i], dict)
                                        else "this action"
                                    )
                                    _final.append(
                                        {
                                            "type": "reject",
                                            "message": (
                                                f"Not approved: nobody answered the request to "
                                                f"run {_what}, so it did not run. Do not retry "
                                                "it unchanged; take another approach, or say "
                                                "what you could not do and why."
                                            ),
                                        }
                                    )
                            _user_decisions = _final
                        hitl_response[interrupt_id] = {"decisions": _user_decisions}
                        if response.get("any_rejected") or any(
                            d.get("type") == "reject" for d in _user_decisions
                        ):
                            any_rejected = True
                    elif kind == "question":
                        hitl_response[interrupt_id] = response
                    elif kind == "plan":
                        resp_data = response.get("response", {})
                        hitl_response[interrupt_id] = resp_data
                        su = response.get("state_update")
                        if su:
                            command_state_update.update(su)
                            # Mirror the approval onto THIS loop's session_state,
                            # not just the graph update. The pre-HITL gate reads
                            # session_state.plan_mode_enabled, so a resolver that
                            # can only reach a copy of the state — the parent TUI
                            # answering a spawned session's approval, where the
                            # flag it clears is a proxy in another process — left
                            # the real flag set and every write stayed auto-
                            # rejected after the plan was approved (plan mode
                            # appeared to hang forever).
                            if "plan_mode_enabled" in su:
                                try:
                                    session_state.plan_mode_enabled = su["plan_mode_enabled"]
                                except Exception:  # noqa: BLE001
                                    pass
                        # When the plan is approved, don't resume the plan agent —
                        # the caller (TUI or CLI) handles the hand-off to the main
                        # execution agent. Resuming would let the model continue its
                        # turn and potentially re-enter plan mode.
                        if resp_data.get("approved"):
                            plan_approved = True
                            _inline = payload.get("plan") if isinstance(payload, dict) else ""
                            approved_plan = (_inline or "", False)
                            plan_handoff_required = getattr(
                                session_state, "plan_agent", None
                            ) is not None or bool(
                                getattr(session_state, "plan_execution_handoff", False)
                            )

                if any_rejected:
                    yield ev.ErrorOutput("Command rejected. Tell the agent what to do differently.")

                # Only a rejection nobody was asked about can loop unattended.
                if any_rejected and not user_prompted:
                    auto_reject_streak += 1
                    if auto_reject_streak >= MAX_AUTO_REJECT_RESUMES:
                        yield ev.Error(
                            f"Stopped: the agent retried a blocked action "
                            f"{auto_reject_streak} times in a row and it was rejected "
                            "automatically each time (plan mode or an approval-policy "
                            "deny rule). Tell it to take a different approach, or "
                            "approve the action."
                        )
                        break
                else:
                    auto_reject_streak = 0

                # The TUI and separate plan agent always hand off through a clean
                # execution thread. Other non-interactive self-planning callers keep
                # their legacy in-context behavior.
                if plan_approved and plan_handoff_required:
                    approved_text, auto_approved = approved_plan or ("", False)
                    try:
                        from novacode_cli.ui.interrupt_handlers import resolve_plan_content

                        resolved, plan_file = resolve_plan_content(
                            getattr(session_state, "todos", None),
                            session_state,
                            backend=getattr(session_state, "plan_backend", None) or backend,
                            inline_plan=(
                                approved_text
                                or getattr(session_state, "approved_plan_content", None)
                            ),
                        )
                    except Exception:  # noqa: BLE001 — approval must not crash on plan lookup
                        resolved, plan_file = approved_text or None, None
                    if not resolved or not resolved.strip():
                        yield ev.Error(
                            "The plan was approved, but Nova could not load its full text; "
                            "execution was not started."
                        )
                        break

                    if approved_text or auto_approved or plan_file is None:
                        saved = await asyncio.to_thread(
                            _save_unresumed_plan, (resolved, auto_approved), session_state
                        )
                        if saved:
                            yield ev.ContextMessage(
                                f"Plan saved to {saved}", icon="✓", color="green"
                            )
                    try:
                        session_state.set_approved_plan(resolved)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        session_state.clear_plan_agent()
                    except Exception:  # noqa: BLE001
                        pass
                    if plan_file is not None and not approved_text and not auto_approved:
                        yield ev.ContextMessage(
                            f"Using the approved plan from {plan_file}", icon="✓", color="green"
                        )
                    break

                stream_input = Command(
                    resume=hitl_response,
                    update=command_state_update or None,
                )
                continue

            break

        # Compaction detection.
        #
        # Two shapes, and only one shrinks the message list:
        #   - Nova's own /compact REPLACES history with a summary (count drops).
        #   - ContextCompactionMiddleware does NOT delete messages; it
        #     records a `_summarization_event` carrying a cutoff_index and
        #     rebuilds the effective list from it. The count is unchanged.
        # Detecting only the count drop meant a library compaction never emitted
        # CompactionNotice, so the tracker kept the turn's PRE-compaction
        # API total (its peak) and reported e.g. 85% when the real context was
        # ~10% — and Nova then auto-compacted an already-compacted conversation.
        try:
            if pre_stream_msg_count is not None:
                _post_state = await agent.aget_state(config)
                if _post_state is not None:
                    _vals = _post_state.values
                    post_count = len(_vals.get("messages", []))
                    _summarized = _vals.get("_summarization_event")
                    if (
                        _summarized and _summarized != _pre_summarization_event
                    ) or post_count < pre_stream_msg_count - 2:
                        compacted = True
        except Exception:
            pass

        prime_outcome = "complete"
    except asyncio.CancelledError:
        prime_outcome = "cancelled"
        _gen = _current_stream_gen
        _current_stream_gen = None
        if _gen is not None:
            try:
                await asyncio.wait_for(asyncio.shield(_gen.aclose()), timeout=2.0)
            except Exception:
                pass
        receipts = dict(code_approvals.interrupted)
        try:
            await asyncio.wait_for(
                asyncio.shield(_record_cancellation(agent, config, receipts)),
                timeout=3.0,
            )
        except Exception:
            pass
        for _, receipt in receipts.values():
            content = str(receipt.content)
            if tool_pii is not None:
                content = tool_pii.redact(content)
            yield ev.ToolResult(
                preview="Code Mode interrupted",
                is_error=True,
                full_output=content,
                call_id=receipt.tool_call_id,
            )
        yield ev.Cancelled()
        return

    except Exception as e:  # noqa: BLE001
        prime_outcome = "error"
        # Promptly release the underlying LangGraph stream rather than leaving it
        # for GC-time finalization.
        _gen = _current_stream_gen
        _current_stream_gen = None
        if _gen is not None:
            try:
                await asyncio.wait_for(asyncio.shield(_gen.aclose()), timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        # A GraphInterrupt that reaches here came from a NESTED graph (a `task`
        # subagent hitting a HITL-gated tool like shell/execute/write_file).
        # The parent stream only auto-resolves interrupts surfaced as the
        # top-level `__interrupt__` event, not exceptions bubbling out of a
        # subagent — so render a concise, actionable note instead of dumping the
        # raw interrupt value as a scary error.
        if isinstance(e, _RepetitionLoop):
            # Drop the runaway preview rather than committing the repeated blob
            # as a message — the user watched it stream, and rendering it as
            # markdown is exactly the work that was killing the UI.
            yield ev.TextDiscard()
            yield ev.Error(
                "Stopped: the model started repeating itself verbatim and the "
                "response was going nowhere. Nothing was committed for this "
                "turn — rephrase the request or narrow it down."
            )
            return
        try:
            from langgraph.errors import GraphInterrupt
        except Exception:  # noqa: BLE001
            GraphInterrupt = ()  # type: ignore[assignment]
        if GraphInterrupt and isinstance(e, GraphInterrupt):
            yield ev.Error(
                "A subagent requested approval for a guarded tool "
                "(shell/execute/write) and the run could not auto-approve it. "
                "Re-run with auto-approve enabled, or avoid shell commands in "
                "automated flows.",
                exception=e,
            )
            return
        # Recognised provider failures (usage/rate limit, auth, connectivity)
        # get a clean, actionable notice instead of a raw SDK string/traceback —
        # surfaced identically in both front-ends.
        from novacode_cli.errors import friendly_model_error, is_context_overflow

        # Context-window overflow is recoverable: emit a dedicated event so the
        # TUI can compact and retry once instead of just showing the error.
        if is_context_overflow(e):
            friendly = friendly_model_error(e) or str(e)
            yield ev.ContextOverflow(friendly, exception=e)
            return
        friendly = friendly_model_error(e)
        if friendly is not None:
            yield ev.Error(friendly, exception=e, is_provider_notice=True)
            return
        yield ev.Error(str(e), exception=e)
        return
    finally:
        code_approvals.close()
        if _current_stream_gen is not None:
            await _current_stream_gen.aclose()
        await workers.close()
        if getattr(session_state, "_team_workers", None) is workers:
            session_state._team_workers = None
        current_workers.reset(workers_token)
        current_profile.reset(profile_token)
        current_code_approvals.reset(code_approvals_token)
        _auto_approve_var.reset(token)
        active_plan_session.reset(plan_session_token)
        current_user_request.reset(approval_request_token)
        if prime_run is not None:
            prime_run.finish(prime_outcome)
        current_run.reset(prime_token)
        try:
            if handoff_run is not None:
                await asyncio.to_thread(handoff_run.finish, prime_outcome)
        finally:
            current_handoff.reset(handoff_token)

    if captured.input_tokens or captured.output_tokens:
        captured.context_reported = context_shown is not None
        yield captured
    if compacted:
        yield ev.CompactionNotice(preserve_api_context=usage_after_compaction)
    for _ctx in _drain_nova_events():
        yield _ctx
    if prime_run is not None and prime_run.is_current():
        yield ev.ContextMessage(
            await asyncio.to_thread(receipt, prime_run.report),
            event_type="nova_prime_receipt",
            icon="◆",
            color="cyan",
            record_id=prime_run.report["id"],
            data=prime_run.progress(),
        )
    if handoff_run is not None:
        yield ev.ContextMessage(
            handoff_run.notice(),
            event_type="nova_handoff_status",
            record_id=handoff_run.record["id"],
            data={"summary_status": handoff_run.record["summary_status"]},
        )
    yield ev.Done(had_response=has_responded)


async def _handle_tool_message(
    message,
    *,
    namespace,
    is_main_agent: bool,
    is_subagent: bool,
    tool_call_to_name: dict,
    displayed_tool_ids: set,
    seen_message_ids: set,
    file_op_tracker,
    subagent_tracker: SubagentTracker,
    agent_display_name: str,
    flush_text,
    preview_task_id: str | None = None,
    pii_redactor: Any = None,
) -> AsyncIterator[Any]:
    """Translate a ToolMessage into events (results, file ops, subagent status)."""
    tool_id = getattr(message, "id", None) or getattr(message, "tool_call_id", None)
    if tool_id and tool_id in seen_message_ids:
        return
    if tool_id:
        seen_message_ids.add(tool_id)

    tool_call_id = getattr(message, "tool_call_id", None)
    tool_name = tool_call_to_name.get(tool_call_id, "") or getattr(message, "name", "")
    tool_status = getattr(message, "status", "success")
    tool_content = format_tool_message_content(message.content)
    if pii_redactor is not None and isinstance(tool_content, str) and tool_content:
        tool_content = pii_redactor.redact(tool_content)
    record = file_op_tracker.complete_with_message(message)

    if is_subagent and namespace:
        if tool_status != "success" or (
            tool_content and str(tool_content).lower().startswith("error")
        ):
            subagent_tracker.record_error(namespace, tool_name)
        # No live SubagentActivity("tool_result") event is emitted here — per-tool
        # cards clutter the UI. Errors are still recorded above for the completion
        # summary, and the dispatched/completed events carry the overall status.
        # The panel's preview does want each result, but only shows it on demand.
        if preview_task_id:
            # Sent even with no summary (file tools have none): it is what marks
            # the call as finished in the preview.
            _line = format_tool_result_preview(tool_name, tool_content, tool_status) or ""
            _failed = tool_status != "success" or _line.startswith("✗")
            yield ev.SubagentPreview(
                preview_task_id,
                "error" if _failed else "result",
                _line,
                tool_call_id or "",
                output=bounded_output(tool_content),
            )

    # Completed subagent (task tool)
    if tool_name == "task" and tool_call_id and tool_call_id in subagent_tracker.active_subagents:
        info = subagent_tracker.complete_subagent(tool_call_id)
        if info:
            subagent_type, description, start_time = info
        else:
            subagent_type, description, start_time = "unknown", "", time.time()
        activity = subagent_tracker.claim_namespace_for_tool_call(namespace, tool_call_id)
        yield ev.SubagentActivity(
            kind="completed",
            subagent_type=subagent_type,
            message=f"{get_status_icon(tool_status == 'success')} {subagent_type}",
            detail=(format_condensed_activity(activity) if activity else None),
            color=get_agent_color(subagent_type),
            call_id=tool_call_id,
        )
        # The panel's row for the same dispatch, now with its duration (the
        # tracker recorded the start and it was previously thrown away) and the
        # failure text, which the card only ever showed as a status icon.
        yield task_from_sync_completion(
            tool_call_id,
            now=time.time(),
            ok=tool_status == "success",
            error="" if tool_status == "success" else str(tool_content or "")[:400],
            started_at=start_time,
            subagent_type=subagent_type,
            description=description,
        )
        yield ev.StatusUpdate(status_phrases.status_line("synthesizing", agent_display_name))
        return

    if is_main_agent:
        # Surface shell / generic errors
        if tool_name == "shell" and tool_status != "success" and tool_content:
            async for _e in _drain_flush(flush_text):
                yield _e
            yield ev.ErrorOutput(tool_content)
        elif tool_content and isinstance(tool_content, str):
            if tool_content.lstrip().lower().startswith("error"):
                async for _e in _drain_flush(flush_text):
                    yield _e
                yield ev.ErrorOutput(tool_content)

        if record:
            async for _e in _drain_flush(flush_text):
                yield _e
            yield ev.FileOp(
                record=record,
                full_output=(tool_content if isinstance(tool_content, str) else ""),
                call_id=tool_call_id,
            )
        else:
            # Writes performed inside a Code Mode snippet have no message of
            # their own — the eval call is the only card — so the tracker holds
            # them under that call's id. Emit them before the eval's own result
            # so the diff is in the panel when it finalizes.
            for nested in file_op_tracker.take_nested(tool_call_id):
                async for _e in _drain_flush(flush_text):
                    yield _e
                yield ev.FileOp(record=nested, parent_call_id=tool_call_id)
        if not record and tool_call_id and tool_call_id in displayed_tool_ids:
            already_error = (tool_name == "shell" and tool_status != "success") or (
                tool_content
                and isinstance(tool_content, str)
                and tool_content.lstrip().lower().startswith("error")
            )
            if not already_error:
                elapsed = None
                start = subagent_tracker.tool_call_start_times.pop(tool_call_id, None)
                if start is not None:
                    elapsed = time.time() - start
                preview = format_tool_result_preview(tool_name, tool_content, tool_status, elapsed)
                if preview:
                    yield ev.ToolResult(
                        preview=preview,
                        is_error=preview.startswith("✗"),
                        full_output=(tool_content if isinstance(tool_content, str) else ""),
                        call_id=tool_call_id,
                        parent_tool_use_id=preview_task_id,
                    )


async def _handle_tool_call_chunk(
    block: dict,
    *,
    is_main_agent: bool,
    namespace,
    subagent_type_for_ns,
    tool_call_buffers: dict,
    displayed_tool_ids: set,
    tool_call_to_name: dict,
    file_op_tracker,
    subagent_tracker: SubagentTracker,
    flush_text,
    preview_task_id: str | None = None,
) -> AsyncIterator[Any]:
    """Accumulate streamed tool-call args and emit a ToolCall when complete."""
    chunk_name = block.get("name")
    chunk_args = block.get("args")
    chunk_id = block.get("id")
    chunk_index = block.get("index")

    if chunk_index is not None:
        # Scoped to the agent the chunk came from: parallel subagents each count
        # their tool calls from index 0, and sharing a buffer interleaved their args.
        buffer_key: Any = (preview_task_id or namespace, chunk_index)
    elif chunk_id is not None:
        buffer_key = chunk_id
    else:
        buffer_key = f"unknown-{len(tool_call_buffers)}"

    buffer = tool_call_buffers.setdefault(
        buffer_key, {"name": None, "id": None, "args": None, "args_parts": []}
    )
    if chunk_name:
        buffer["name"] = chunk_name
    if chunk_id:
        buffer["id"] = chunk_id

    if isinstance(chunk_args, dict):
        buffer["args"] = chunk_args
        buffer["args_parts"] = []
    elif isinstance(chunk_args, str):
        if chunk_args:
            parts: list[str] = buffer.setdefault("args_parts", [])
            if not parts or chunk_args != parts[-1]:
                parts.append(chunk_args)
            buffer["args"] = "".join(parts)
    elif chunk_args is not None:
        buffer["args"] = chunk_args

    buffer_name = buffer.get("name")
    buffer_id = buffer.get("id")
    if buffer_name is None:
        return

    parsed_args = buffer.get("args")
    if isinstance(parsed_args, str):
        if not parsed_args:
            return
        try:
            parsed_args = json.loads(parsed_args)
        except json.JSONDecodeError:
            return
    elif parsed_args is None:
        return
    if not isinstance(parsed_args, dict):
        parsed_args = {"value": parsed_args}
    # The stream shows the model's own call; everything downstream knows the real tool.
    from novacode_cli.agents.tool_dispatch import unwrap_call

    buffer_name, parsed_args = unwrap_call(buffer_name, parsed_args)

    async for _e in _drain_flush(flush_text):
        yield _e

    display_needed = False
    if buffer_id is not None:
        if buffer_id not in displayed_tool_ids:
            displayed_tool_ids.add(buffer_id)
            tool_call_to_name[buffer_id] = buffer_name
            subagent_tracker.tool_call_start_times[buffer_id] = time.time()
            file_op_tracker.start_operation(buffer_name, parsed_args, buffer_id)
            display_needed = True
        else:
            file_op_tracker.update_args(buffer_id, parsed_args)
    else:
        display_needed = True
    tool_call_buffers.pop(buffer_key, None)

    # A `task` call spawns a subagent — it's rendered via the SubagentActivity
    # ("dispatched"/"completed") events below, so suppress the duplicate generic
    # ToolCall card that would otherwise show the raw subagent prompt.
    _is_subagent_dispatch = buffer_name == "task" and "subagent_type" in parsed_args

    # ask_question / ask_user_question are surfaced as a QuestionModal via their
    # "question" interrupt, so don't also render a generic tool card for them.
    _is_question = buffer_name in ("ask_question", "ask_user_question")

    if display_needed and not _is_question and not _is_subagent_dispatch:
        icon = TOOL_ICONS.get(buffer_name, "🔧")
        display_str = format_tool_display(buffer_name, parsed_args)
        if is_main_agent:
            yield ev.ToolCall(
                name=buffer_name,
                display_str=display_str,
                icon=icon,
                is_main_agent=True,
                args=parsed_args,
                call_id=buffer_id,
            )
        elif namespace:
            # Track the subagent's tool call for the completion summary, but do
            # NOT emit a live SubagentActivity("tool_start") event — per-tool
            # cards clutter the UI. The dispatched/completed events are enough.
            subagent_tracker.record_tool_call(
                namespace,
                subagent_type_for_ns,
                buffer_name,
                parsed_args,
                TOOL_CATEGORIES,
            )
            if preview_task_id:
                yield ev.SubagentPreview(
                    preview_task_id,
                    "tool",
                    f"{icon} {display_str}",
                    buffer_id or "",
                    name=buffer_name,
                    args=parsed_args,
                )

    if buffer_name == "task" and "subagent_type" in parsed_args:
        subagent_type = parsed_args["subagent_type"]
        description = parsed_args.get("description", "")
        if subagent_tracker.dispatch_subagent(buffer_id, subagent_type, description):
            yield ev.SubagentActivity(
                kind="dispatched",
                subagent_type=subagent_type,
                message=status_phrases.status_line("subagent", subagent_type),
                detail=description or None,
                color=get_agent_color(subagent_type),
                call_id=buffer_id,
            )
            # The panel's row for the same dispatch. A blocking task call is its
            # own one-row phase: it has no fan-out to belong to.
            yield task_from_sync_dispatch(buffer_id, subagent_type, description, time.time())
