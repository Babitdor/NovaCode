"""/claude-plan, /codex-plan and /codex-review in a session worker.

A session tab and ``nova rc`` run each session in a process with no screen, so the
planner's questions and the plan's approval go to the parent as the same
interrupts the agent's own do; the parent shows them in the terminal or on the
phone. The terminal's main session drives the same planners in ``tui/app.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from novacode_cli import ui_events as ev
from novacode_cli.commands import claude_plan, codex_plan, planner_usage
from novacode_cli.sessions import protocol

if TYPE_CHECKING:
    from novacode_cli.sessions.worker import SessionWorker

#: command -> (planner, whether it reviews instead of planning)
PLANNERS = {
    "claude-plan": (claude_plan, False),
    "codex-plan": (codex_plan, False),
    "codex-review": (codex_plan, True),
}


def parse(text: str) -> tuple[str, str] | None:
    """``(command, argument)`` when ``text`` is one of the planners' commands."""
    parts = text.strip().split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return None
    # Chat menus allow underscores only (/claude_plan).
    command = parts[0][1:].lower().split("@", 1)[0].replace("_", "-")
    if command not in PLANNERS:
        return None
    return command, parts[1].strip() if len(parts) > 1 else ""


async def _interrupt(worker: SessionWorker, kind: str, payload: dict) -> Any:
    """Ask the parent, as the agent's own interrupts do; a safe default if nobody answers."""
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    await worker._forward_interrupt(  # noqa: SLF001 - the worker's one way to ask
        ev.InterruptRequest(kind=kind, payload=payload, future=future)
    )
    return future.result() if future.done() else None


async def run(
    worker: SessionWorker,
    prompt_id: str,
    command: str,
    arg: str,
    scopes: contextlib.ExitStack,
) -> str | None:
    """Run one planner command; the prompt Nova should act on next, or None when done.

    What an approved plan needs held while it runs is entered into ``scopes``.
    """
    from novacode_cli.config.config import settings

    planner, review = PLANNERS[command]
    name, slash = planner.NAME, f"/{command}"
    cwd = settings.get_workspace_root()
    root = str(cwd)

    def say(text: str) -> None:
        event = ev.AssistantMessage(text=text, agent_name=name, agent_color=planner.COLOR)
        worker._emit(  # noqa: SLF001
            {"t": "ev", "prompt_id": prompt_id, **protocol.encode_event(event)}
        )

    async def ask(request: dict) -> str | None:
        result = await _interrupt(worker, "question", request)
        return str(((result or {}).get("response") or {}).get("answer") or "").strip() or None

    if not arg and not review:
        say(f"Usage: {slash} <what to build or change>, or {slash} resume")
        return None
    session: str | None = None
    task = arg or "The current changes (uncommitted, else the last commit)."
    prompt = task if review else claude_plan.plan_prompt(task)
    if arg.lower() == "resume":
        saved = planner_usage.interrupted(slash, root)
        if not saved:
            say(f"No interrupted {name} run to resume here.")
            return None
        session, task = saved["session"], saved["task"]
        resumed = claude_plan.resume_review_prompt if review else claude_plan.resume_plan_prompt
        prompt = resumed(task)
    if planner.executable() is None:
        say(
            f"{name} is not installed. Run {planner.COMMAND} once in NovaCode's main session "
            f"to install it, or see {planner.DOCS_URL}."
        )
        return None

    def on_session(session_id: str) -> None:
        planner_usage.remember_session(slash, root, session_id, task)

    options = planner.REVIEW_ARGS if review else {}
    while True:
        say(f"◆ {name} is {'reviewing' if review else 'planning'}. This can take a few minutes.")
        turn = await planner.run_turn(
            prompt, cwd, session_id=session, on_session=on_session, **options
        )
        if turn.error:
            resumable = planner_usage.interrupted(slash, root)
            hint = f"\n{slash} resume continues it." if resumable else ""
            say(f"{slash} stopped: {turn.error}{hint}")
            return None
        if review:
            planner_usage.forget_session(slash, root)
            report = turn.text.strip() or "(the reviewer returned an empty report)"
            say(f"**{name}'s review report**\n\n{report}")
            return claude_plan.review_handoff(name, task, report)
        session = turn.session_id
        if turn.text:
            say(turn.text)
        if turn.plan is None:  # the planner asked something
            reply = await claude_plan.answer_questions(name, turn, ask)
        else:
            result = await _interrupt(worker, "plan", {"plan": turn.plan})
            response = (result or {}).get("response") or {}
            if response.get("approved"):
                planner_usage.forget_session(slash, root)
                return await _implement(
                    worker, turn.plan, scopes, say, auto=response.get("mode") == "auto"
                )
            feedback = await ask(
                {
                    "question": f"What should {name} change in the plan?",
                    "options": [],
                    "context": f"{name} · planning",
                }
            )
            reply = None if feedback is None else claude_plan.revise_plan_prompt(feedback)
        if reply is None:
            planner_usage.forget_session(slash, root)
            say("Planning ended; nothing was changed.")
            return None
        prompt = reply


async def _implement(
    worker: SessionWorker,
    plan: str,
    scopes: contextlib.ExitStack,
    say: Any,
    *,
    auto: bool,
) -> str | None:
    """Set an approved plan up to run as the main session runs one: fresh context, checklist."""
    from novacode_cli.agents.plan_execution import (
        activate_plan_todo_guard,
        build_plan_todos,
        execution_prompt,
    )
    from novacode_cli.tools.plan_mode_tools import persist_approved_plan

    with contextlib.suppress(OSError):
        if saved := await asyncio.to_thread(persist_approved_plan, plan, auto_approved=False):
            say(f"Plan saved to {saved}")
    state = worker.session_state
    session_id = state.session_id
    state.reset_conversation()  # just the plan, none of what came before
    state.session_id = session_id
    state.todos = todos = build_plan_todos(plan)
    try:
        await worker.agent.aupdate_state(
            config={"configurable": {"thread_id": state.thread_id}},
            values={"todos": todos},
            as_node="model",
        )
    except Exception as exc:  # noqa: BLE001 - never execute without the checklist
        say(f"Could not initialize the approved plan checklist: {type(exc).__name__}")
        return None
    if auto and not state.auto_approve:  # "auto-approve edits" covers this run only
        state.auto_approve = True
        scopes.callback(setattr, state, "auto_approve", False)
    scopes.enter_context(
        activate_plan_todo_guard(
            [todo["content"] for todo in todos],
            is_planning=lambda: bool(getattr(state, "plan_mode_enabled", False)),
        )
    )
    say("● Plan approved — starting fresh execution…")
    return execution_prompt(plan)
