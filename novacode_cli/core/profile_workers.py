"""Background agent threads: scoped to their turn, or to the session in background Team mode.

In the TUI, Team mode runs in the background (``session.team_async``): the
lead's turn ends once the work is handed out, teammates keep running, the TUI
renders their events between turns, and Nova is woken to read their mail
(``NovaApp._team_watch``). Elsewhere (headless, the server) the lead keeps the
floor until every teammate has reported, so a one-shot process never leaves
teammates behind.
"""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from langchain.agents.middleware.types import AgentMiddleware, hook_config
from langchain.tools import tool
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import Field
from typing_extensions import Annotated

from novacode_cli import ui_events as ev
from novacode_cli.agents.profiles import TEAMMATES, WorkerProfile, active_profile
from novacode_cli.config.plan_mode import active_plan_session
from novacode_cli.core.subagent_tasks import PROFILE_PHASE

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator
    from typing import Any

    from langchain.agents.middleware.types import AgentState
    from langgraph.runtime import Runtime

current_workers: ContextVar[ProfileWorkers | None] = ContextVar(
    "nova_profile_workers", default=None
)
_RESULT_PAGE_CHARS = 16000
_MAX_RESULT_CHARS = 8 * _RESULT_PAGE_CHARS
_MAX_NOTE_CHARS = 8000  # The transcript row; the lead still collects the whole result.
#: How long a teammate may show no activity before the lead stops waiting for it.
TEAM_IDLE_SECONDS = 600.0
_TEAMMATES = TEAMMATES


@tool
async def summon_agent(
    agent: WorkerProfile | None = None,
    task: Annotated[str, Field(max_length=16000)] = "",
    worker_id: str = "",
    result_offset: Annotated[int, Field(ge=0)] = 0,
) -> dict:
    """Start an agent in a separate background conversation, or collect its result.

    Set agent (nova, serena, nora, ralph, or bambi) and task to start. Choose a different
    agent from your current profile. Give a self-contained
    brief with the objective, relevant files or sources, constraints, and the
    deliverable or acceptance check. Specify whether edits are allowed. For Ralph,
    include the success measure and when to stop. For Nora, request sources and
    evidence. For Serena, give the relevant paths or symbols and the verification
    needed. For Bambi, give the symptom, every log, trace or error you have, how
    often it happens and what has already been ruled out. Each agent runs at most
    one worker at a time; to start it again, collect or wait for its running
    worker first. Continue independent work while
    the agent runs. Call again with worker_id to await the result before ending
    the turn. If it includes
    next_offset, call with the same worker_id and result_offset=next_offset to
    read the next page.
    """
    workers = current_workers.get()
    session = active_plan_session.get()
    if workers is None or getattr(session, "plan_mode_enabled", False):
        return {"error": "Agent workers are unavailable in this mode."}
    if worker_id:
        if agent or task:
            return {"error": "Use worker_id and optionally result_offset when collecting a result."}
        worker = workers.tasks.get(worker_id)
        if worker is None:
            return {"error": "Unknown worker for this turn."}
        result = await asyncio.shield(worker)
        workers.reports.pop(worker_id, None)  # Collected here, so the inbox need not deliver it.
        text = result["result"]
        end = result_offset + _RESULT_PAGE_CHARS
        page = {**result, "result": text[result_offset:end]}
        if end < len(text):
            page["next_offset"] = end
        return page
    if result_offset:
        return {"error": "Provide worker_id to read a result page."}
    if agent is None or not task.strip():
        return {"error": "Choose an agent and provide a task."}
    if workers.team and workers.depth > 0:
        return {"error": "In Team mode only Nova starts teammates. Message Nova with team_message."}
    if agent == _team_name(active_profile()):
        return {"error": f"{agent.title()} cannot summon itself. Choose another agent."}
    running = workers.running.get(agent)
    if running is not None and not running.done():
        mine = next((wid for wid, task in workers.tasks.items() if task is running), None)
        hint = (
            f"Collect it with worker_id {mine}, then summon again."
            if mine
            else "Another agent started it; continue without it or wait for it to finish."
        )
        return {"error": f"{agent.title()} already has a worker running; only one at a time. {hint}"}
    if workers.budget[0] <= 0 or workers.depth >= 2:
        return {"error": "The delegation limit for this turn has been reached."}
    workers.budget[0] -= 1
    worker_id = uuid4().hex
    row = ev.SubagentTask(
        task_id=worker_id,
        phase_kind="code",
        phase_id=PROFILE_PHASE,
        subagent_type=agent.title(),
        description=task,
        started_at=time.time(),
    )
    workers.events.put_nowait(row)
    if workers.team:
        # The brief is the first thing the team says to each other: show it in the chat.
        workers.events.put_nowait(ev.TeamNote(_team_name(active_profile()), agent, task.strip()))
    workers.tasks[worker_id] = workers.running[agent] = asyncio.create_task(
        workers.run(agent, task, row), name=f"nova-{agent}-{worker_id}"
    )
    return {"worker_id": worker_id, "agent": agent.title(), "status": "running"}


def _asking(event: ev.InterruptRequest) -> str:
    """One line saying what a teammate needs from the user before its prompt appears."""
    if event.kind == "tool" and isinstance(event.payload, dict):
        names = [
            str(action.get("name"))
            for action in event.payload.get("action_requests") or []
            if isinstance(action, dict) and action.get("name")
        ]
        return f"Needs your approval: {', '.join(names)}" if names else "Needs your approval."
    return "Has a question for you." if event.kind == "question" else "Needs your input."


def deliver_from_user(session: object, agent: str, text: str) -> bool:
    """Hand the user's mid-turn @teammate message to that teammate, if it is working.

    Returns False when there is no Team-mode turn or the teammate is not running,
    so the caller can send the text to the lead instead.
    """
    workers = getattr(session, "_team_workers", None)
    task = workers.running.get(agent) if workers is not None and workers.team else None
    if task is None or task.done() or agent not in _TEAMMATES or not text.strip():
        return False
    workers.mailbox.setdefault(agent, []).append(("you", text.strip()))
    workers.activity[agent] = time.monotonic()
    workers.events.put_nowait(ev.TeamNote("you", agent, text.strip()))
    return True


def _team_name(profile: str | None) -> str:
    """The agent a profile acts as: the Team entry is led by Nova."""
    return "nova" if profile in (None, "team") else profile


@tool
async def team_message(
    to: WorkerProfile,
    message: Annotated[str, Field(min_length=1, max_length=4000)],
) -> dict:
    """Message a teammate in Team mode: a finding, a hand-off, an answer or a question.

    Use to="nova" to reach the lead. The message reaches the teammate at its next
    step. Keep it short and specific, and send only what changes their work.
    """
    workers = current_workers.get()
    if workers is None or not workers.team:
        return {"error": "Team messaging is only available in Team mode."}
    sender = _team_name(active_profile())
    if to == sender:
        return {"error": "You cannot message yourself."}
    running = workers.running.get(to)
    if to != "nova" and (running is None or running.done()):
        return {"error": f"{to.title()} is not running. Message Nova, who can start them."}
    workers.mailbox.setdefault(to, []).append((sender, message))
    workers.events.put_nowait(ev.TeamNote(sender, to, message))
    return {"delivered": True, "to": to.title()}


def _team_inbox(workers: ProfileWorkers, me: str) -> HumanMessage | None:
    """Everything waiting for ``me``: teammates' messages and, for the lead, their reports."""
    lines = [f"From {sender.title()}: {text}" for sender, text in workers.mailbox.pop(me, [])]
    if me == "nova" and workers.depth == 0:
        reports = list(workers.reports.values())
        workers.reports.clear()  # Shared with nested workers: clear in place.
        lines += [f"Report from {agent.title()} (finished):\n{text}" for agent, text in reports]
    if not lines:
        return None
    return HumanMessage(
        content="[Team messages]\n" + "\n\n".join(lines),
        additional_kwargs={"lc_source": "team_message"},
    )


class TeamInboxMiddleware(AgentMiddleware):
    """Deliver team mail before each model step, and keep the lead on the floor.

    The lead does not end its turn while teammates are working: when it stops, it
    waits for the next message or report and answers it. Teammates' work therefore
    always reaches the lead and the chat instead of being cancelled at turn end.
    """

    async def abefore_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        workers = current_workers.get()
        if workers is None or not workers.team:
            return None
        note = _team_inbox(workers, _team_name(active_profile()))
        return {"messages": [note]} if note is not None else None

    def before_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return None  # Team mode runs on the asynchronous agent loop only.

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        workers = current_workers.get()
        if workers is None or not workers.team or active_profile() != "team":
            return None  # Only the lead of a Team-mode turn holds the floor.
        if workers.background:
            return None  # The team works on after this turn; Nova is woken with its mail.
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or last.tool_calls:
            return None  # Still acting.
        announced = False
        while True:
            note = _team_inbox(workers, "nova")
            if note is not None:
                return {"messages": [note], "jump_to": "model"}
            busy = sorted(
                agent
                for agent, task in workers.running.items()
                if not task.done() and agent not in workers.stalled
            )
            if not busy:
                return None  # Everyone reported, or the rest stalled: the turn may end.
            now = time.monotonic()
            idle = [
                agent
                for agent in busy
                if now - workers.activity.get(agent, now) > TEAM_IDLE_SECONDS
                and (workers.asking.get(agent) is None or workers.asking[agent].done())
            ]  # Waiting on the user's approval is not idle.
            if idle:
                # Never hang the turn on a teammate that went silent: stop waiting for
                # it, say so, and let the lead decide with what it has.
                workers.stalled.update(idle)
                names = ", ".join(agent.title() for agent in idle)
                minutes = round(TEAM_IDLE_SECONDS / 60)
                text = f"No activity from {names} for {minutes} min; no longer waiting."
                workers.events.put_nowait(ev.TeamNote("nova", "team", text, "status"))
                return {
                    "messages": [
                        HumanMessage(
                            content=f"[Team messages]\n{text} Finish with what the team has, "
                            "and tell the user what is missing.",
                            additional_kwargs={"lc_source": "team_message"},
                        )
                    ],
                    "jump_to": "model",
                }
            if not announced:
                names = ", ".join(agent.title() for agent in busy)
                workers.events.put_nowait(ev.TeamNote("nova", "team", f"Waiting for {names}.", "status"))
                announced = True
            pending = [workers.running[agent] for agent in busy]
            await asyncio.wait(pending, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return None  # Team mode runs on the asynchronous agent loop only.


class ProfileWorkers:
    def __init__(self, agent, backend, assistant_id, session, parent: ProfileWorkers | None):
        self.agent = agent
        self.backend = backend
        self.assistant_id = assistant_id
        self.session = session
        self.tasks: dict[str, asyncio.Task[dict]] = {}
        self.events: asyncio.Queue[Any] = asyncio.Queue()
        self.depth = parent.depth + 1 if parent is not None else 0
        self.budget = parent.budget if parent is not None else [4]
        # The one running worker per agent, shared with nested workers like the budget.
        self.running: dict[str, asyncio.Task[dict]] = parent.running if parent is not None else {}
        # Team mode (the composer's Team entry): the lead and its workers share one
        # mailbox, so teammates can message each other while they run.
        self.team: bool = (
            parent.team
            if parent is not None
            else getattr(session, "agent_profile", None) == "team"
        )
        self.mailbox: dict[str, list[tuple[str, str]]] = (
            parent.mailbox if parent is not None else {}
        )
        # Finished teammates' reports the lead has not collected yet, by worker ID.
        # The lead's inbox delivers them, so nothing depends on it calling back.
        self.reports: dict[str, tuple[str, str]] = parent.reports if parent is not None else {}
        # Last time each teammate did anything, and teammates the lead stopped waiting for.
        self.activity: dict[str, float] = parent.activity if parent is not None else {}
        self.stalled: set[str] = parent.stalled if parent is not None else set()
        self.asking: dict[str, asyncio.Future] = parent.asking if parent is not None else {}
        # Turns currently streaming this team's events; between turns (0) the UI drains them.
        self.attached = 0

    @property
    def background(self) -> bool:
        """Team mode that outlives the lead's turn (the TUI sets ``team_async``)."""
        return self.team and bool(getattr(self.session, "team_async", False))

    def working(self) -> list[str]:
        """Teammates still running and not given up on."""
        return sorted(
            agent
            for agent, task in self.running.items()
            if not task.done() and agent not in self.stalled
        )

    def lead_mail(self) -> bool:
        """Messages or reports waiting for Nova."""
        return bool(self.mailbox.get("nova")) or bool(self.reports)

    def keep_alive(self) -> bool:
        """Whether a background team must outlive the turn that is ending."""
        return self.background and self.depth == 0 and bool(self.working() or self.lead_mail())

    def sweep_stalled(self, now: float | None = None) -> list[str]:
        """Give up on teammates silent for ``TEAM_IDLE_SECONDS`` (not counting approvals).

        They are not cancelled here (the team's close does that); Nova is told,
        so she can finish with what the team has.
        """
        now = time.monotonic() if now is None else now
        idle = [
            agent
            for agent in self.working()
            if now - self.activity.get(agent, now) > TEAM_IDLE_SECONDS
            and (self.asking.get(agent) is None or self.asking[agent].done())
        ]
        if idle:
            self.stalled.update(idle)
            names = ", ".join(agent.title() for agent in idle)
            text = f"No activity from {names} for {round(TEAM_IDLE_SECONDS / 60)} min; no longer waiting."
            self.events.put_nowait(ev.TeamNote("nova", "team", text, "status"))
            self.mailbox.setdefault("nova", []).append(
                ("team", f"{text} Finish with what the team has, and tell the user what is missing.")
            )
        return idle

    async def close(self) -> None:
        for task in self.tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    async def merge_stream(self, stream: AsyncGenerator[Any, None]) -> AsyncIterator[Any]:
        """Deliver worker events across graph streams restarted by parent approvals.

        Graph chunks travel on a private queue, so a consumer draining ``events``
        between turns (the TUI, for a background team) can never take one.
        """
        end = object()
        out: asyncio.Queue[Any] = asyncio.Queue()
        consumed = asyncio.Event()

        async def pump() -> None:
            try:
                async with aclosing(stream):
                    async for chunk in stream:
                        out.put_nowait((end, chunk))
                        await consumed.wait()
                        consumed.clear()
            finally:
                out.put_nowait(end)

        async def forward() -> None:
            while True:
                out.put_nowait(await self.events.get())

        self.attached += 1
        graph = asyncio.create_task(pump())
        relay = asyncio.create_task(forward())
        try:
            while True:
                event = await out.get()
                if event is end:
                    await graph
                    relay.cancel()
                    await asyncio.gather(relay, return_exceptions=True)
                    while not out.empty():  # forwarded just before the graph ended
                        yield out.get_nowait()
                    return
                if isinstance(event, tuple) and event[0] is end:
                    yield event[1]
                    consumed.set()
                else:
                    yield event
        finally:
            self.attached -= 1
            for task in (graph, relay):
                if not task.done():
                    task.cancel()
            await asyncio.gather(graph, relay, return_exceptions=True)

    async def run(
        self,
        profile: WorkerProfile,
        prompt: str,
        row: ev.SubagentTask,
    ) -> dict:
        from langchain_core.runnables.config import var_child_runnable_config

        from novacode_cli.core.agent_loop import iterate_agent_events

        # This task was started inside the owner's tool call and inherited its run
        # context, so the worker's model output streamed into the owner's messages:
        # teammates' words showed up as the lead's. A worker is its own run.
        var_child_runnable_config.set(None)
        from novacode_cli.states.Session import SessionState

        emit = self.events.put_nowait

        status, error = "failed", ""
        replies: list[str] = []
        reply_chars = 0
        result_truncated = False
        child = SessionState(auto_approve=self.session.auto_approve, no_splash=True)
        child.agent_profile = profile
        child.team_member = self.team
        # A headless operator's --allowed-tools grant covers the run, workers included.
        child.headless_allowed_tools = getattr(self.session, "headless_allowed_tools", None)
        child._approval_session = getattr(self.session, "_approval_session_effective", None)
        child.workspace_root = getattr(self.session, "workspace_root", None)
        child.handoff_enabled = getattr(self.session, "handoff_enabled", False)
        child.prime_enabled = getattr(self.session, "prime_enabled", False)
        child._sandbox_type = getattr(self.session, "_sandbox_type", None)
        tracker = getattr(self.session, "token_tracker", None)
        window = getattr(tracker, "context_window_size", 0)
        usage = 0

        async def execute(text, *_args, **_kwargs) -> bool:
            nonlocal usage, error, reply_chars, result_truncated
            # Each call inherits the owner's current approval mode.
            child.auto_approve = self.session.auto_approve
            stream = iterate_agent_events(
                text,
                self.agent,
                self.assistant_id,
                child,
                backend=self.backend,
                skip_file_mentions=True,
            )
            async with aclosing(stream):
                async for event in stream:
                    self.activity[profile] = time.monotonic()
                    if isinstance(event, ev.InterruptRequest):
                        emit(ev.SubagentPreview(row.task_id, "status", "Waiting for your input."))
                        if self.team:
                            # Say who is asking before the approval prompt appears.
                            emit(ev.TeamNote(profile, "team", _asking(event), "status"))
                        self.asking[profile] = event.future
                        emit(event)
                    elif isinstance(event, (ev.SubagentTask, ev.SubagentPreview, ev.TeamNote)):
                        emit(event)
                    elif isinstance(event, ev.ToolCall) and event.is_main_agent:
                        emit(
                            ev.SubagentPreview(
                                row.task_id,
                                "tool",
                                event.display_str or event.name,
                                event.call_id or "",
                            )
                        )
                    elif isinstance(event, ev.ToolResult):
                        emit(
                            ev.SubagentPreview(
                                row.task_id,
                                "error" if event.is_error else "result",
                                event.preview[:500],
                                event.call_id or "",
                            )
                        )
                    elif isinstance(event, ev.ErrorOutput):
                        emit(ev.SubagentPreview(row.task_id, "error", event.text[:500]))
                    elif isinstance(event, ev.ContextUsage):
                        usage = event.input_tokens
                        emit(replace(row, context_used=usage, context_window=window))
                    elif isinstance(event, ev.AssistantMessage) and not event.is_subagent:
                        part = ("\n\n" if replies else "") + event.text
                        remaining = _MAX_RESULT_CHARS - reply_chars
                        if remaining:
                            replies.append(part[:remaining])
                            reply_chars += min(len(part), remaining)
                        result_truncated = result_truncated or len(part) > remaining
                        emit(ev.SubagentPreview(row.task_id, "text", event.text[-2000:]))
                        # Skip replies that are only stray tool markup ("</parameter>").
                        if self.team and re.sub(r"</?[\w:-]+>", "", event.text).strip():
                            # In Team mode a teammate speaks in the chat, live, as itself.
                            emit(ev.TeamNote(profile, "team", event.text[:_MAX_NOTE_CHARS], "speech"))
                    elif isinstance(event, (ev.Error, ev.ContextOverflow, ev.Cancelled)):
                        error = getattr(event, "message", "Cancelled")
                        return False
                    elif isinstance(event, ev.Done):
                        return True
            return False

        self.activity[profile] = time.monotonic()
        try:
            emit(ev.SubagentPreview(row.task_id, "status", f"{profile.title()} is starting."))
            if profile == "ralph":
                from novacode_cli.commands import ralph_events as rev
                from novacode_cli.commands.ralph_handler import handle_ralph_command

                finish = None

                def progress(event) -> None:
                    nonlocal finish
                    if isinstance(event, rev.RalphFinished):
                        finish = event

                await handle_ralph_command(
                    self.agent,
                    child,
                    self.assistant_id,
                    tracker,
                    [prompt],
                    execute_fn=execute,
                    emit=lambda message: emit(ev.SubagentPreview(row.task_id, "text", message)),
                    on_event=progress,
                )
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError
                if finish is not None:
                    status = "done" if finish.reason == "complete" else "failed"
                    error = finish.detail if status == "failed" else ""
                else:
                    error = "Ralph could not start. See the worker preview."
            elif await execute(prompt):
                status = "done"
        except asyncio.CancelledError:
            status = "stopped"
            raise
        except Exception as exc:  # noqa: BLE001 - report worker failures to the owning turn.
            error = str(exc)[:300]
        finally:
            if error:
                emit(ev.SubagentPreview(row.task_id, "error", error[:300]))
            emit(
                replace(
                    row,
                    status=status,
                    error=error[:300],
                    context_used=usage,
                    context_window=window,
                    duration_ms=int((time.time() - row.started_at) * 1000),
                )
            )
        result = {
            "agent": profile.title(),
            "status": status,
            "result": "".join(replies),
        }
        if self.team:
            # Its words are already in the chat; the lead gets the report through its
            # inbox. A teammate that failed or said nothing must not just vanish.
            report = result["result"] or f"(no reply; {status}{': ' + error if error else ''})"
            self.reports[row.task_id] = (profile, report[:_RESULT_PAGE_CHARS])
            if status != "done" or not result["result"]:
                detail = f": {error[:300]}" if error else ""
                emit(ev.TeamNote(profile, "team", f"Stopped ({status}){detail}", "status"))
        if result_truncated:
            result["truncated"] = True
        if error:
            result["error"] = error[:300]
        return result
