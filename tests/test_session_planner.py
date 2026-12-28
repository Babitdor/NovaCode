"""The planners in session tabs and ``nova rc``, and what the phone needs around them."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from novacode_cli.commands import claude_plan, codex_plan
from novacode_cli.commands.claude_plan import PlanTurn
from novacode_cli.remote.bridge import RemoteMessage, RemotePlatform
from novacode_cli.remote.command_ui import RemoteCommandPanel
from novacode_cli.sessions import planner

pytestmark = pytest.mark.usefixtures("isolated_plan_storage")

PLAN = "# Plan\n\n## Steps\n### 1. Add the store"
QUESTION = PlanTurn(
    session_id="s",
    text="One question.",
    questions=[{"question": "Which database?", "options": ["Postgres", "SQLite"], "context": None}],
)


class Worker:
    """What the planner uses of a SessionWorker; ``replies`` answers each interrupt."""

    def __init__(self, *replies: dict) -> None:
        self.asked: list[tuple[str, dict]] = []
        self.said: list[dict] = []
        self.seeded: list[dict] = []
        self._replies = iter(replies)
        self.session_state = SimpleNamespace(
            session_id="tab", thread_id="old", todos=[], auto_approve=False
        )
        self.session_state.reset_conversation = lambda: setattr(self.session_state, "thread_id", "new")
        self.agent = SimpleNamespace(aupdate_state=self._update)
        self._emit = self.said.append

    async def _update(self, **kwargs: object) -> None:
        self.seeded.append(kwargs)

    async def _forward_interrupt(self, event) -> None:  # noqa: ANN001
        self.asked.append((event.kind, event.payload))
        event.future.set_result(next(self._replies))


def _answer(text: str) -> dict:
    return {"response": {"answer": text}}


def _planner(monkeypatch, module, *turns: PlanTurn) -> list[str]:
    prompts: list[str] = []
    script = iter(turns)

    async def run_turn(prompt, cwd, **_):
        prompts.append(prompt)
        return next(script)

    monkeypatch.setattr(module, "run_turn", run_turn)
    monkeypatch.setattr(module, "executable", lambda: "fake")
    monkeypatch.setattr(
        "novacode_cli.tools.plan_mode_tools.persist_approved_plan", lambda *_, **__: None
    )
    return prompts


def test_only_the_planner_commands_are_taken() -> None:
    assert planner.parse("/claude_plan add auth") == ("claude-plan", "add auth")
    assert planner.parse("/codex-review") == ("codex-review", "")
    assert planner.parse("/goal ship it") is None
    assert planner.parse("plan it") is None


async def test_a_question_a_rejected_plan_then_an_approved_one(monkeypatch) -> None:
    final = PlanTurn(session_id="s", text="", plan=PLAN)
    prompts = _planner(monkeypatch, claude_plan, QUESTION, final, final)
    worker = Worker(
        _answer("Postgres"),
        {"response": {"approved": False}},
        _answer("add a rollback step"),
        {"response": {"approved": True}},
    )
    with contextlib.ExitStack() as scopes:
        prompt = await planner.run(worker, "p1", "claude-plan", "add auth", scopes)

    assert [kind for kind, _ in worker.asked] == ["question", "plan", "question", "plan"]
    assert "Postgres" in prompts[1]
    assert "add a rollback step" in prompts[2]
    assert PLAN in prompt
    assert worker.session_state.thread_id == "new", "a fresh context for the implementation"
    assert worker.session_state.session_id == "tab"
    assert worker.seeded[0]["values"]["todos"][0]["content"] == "Add the store"


async def test_a_dismissed_question_changes_nothing(monkeypatch) -> None:
    _planner(monkeypatch, codex_plan, QUESTION)
    worker = Worker({})
    with contextlib.ExitStack() as scopes:
        assert await planner.run(worker, "p1", "codex-plan", "add auth", scopes) is None
    assert worker.session_state.thread_id == "old"


async def test_a_review_hands_nova_the_report(monkeypatch) -> None:
    _planner(monkeypatch, codex_plan, PlanTurn(session_id="s", text="app.py:3 bug"))
    with contextlib.ExitStack() as scopes:
        prompt = await planner.run(Worker(), "p1", "codex-review", "", scopes)
    assert "app.py:3 bug" in prompt


def test_nova_rc_lists_the_planners() -> None:
    from novacode_cli.remote.rc import _menu

    names = {command["command"] for command in _menu()}
    assert {"claude_plan", "codex_plan", "codex_review"} <= names


async def test_a_tabs_question_is_answered_and_stopped_from_the_chat() -> None:
    from novacode_cli.remote.routing import RemoteRouter
    from tests.test_tui_sessions import _add_pane, _app

    def message(text: str) -> RemoteMessage:
        return RemoteMessage(RemotePlatform.TELEGRAM, 7, "user", text, AsyncMock(), thread_id=88)

    app = _app()
    async with app.run_test():
        pane = await _add_pane(app)
        pane.status = "running"
        app._remote_router = RemoteRouter(topics={(7, pane.sid): 88})
        cancel = AsyncMock()
        app._session_supervisor = SimpleNamespace(cancel=cancel)
        asking = asyncio.create_task(
            app._ask_remote_question(
                {"question": "Which?", "options": ["a", "b"]}, msg=message(""), pane=pane
            )
        )
        await asyncio.sleep(0.05)
        assert await app._remote_route(message("2"))
        assert (await asking)["response"]["answer"] == "b"

        stop = message("/stop")
        assert await app._remote_route(stop)
        cancel.assert_awaited_once_with(pane.sid)


def test_a_phone_alone_still_gets_the_command_list() -> None:
    from novacode_cli.tui.app import NovaApp

    started: list = []

    def run_worker(work, **_: object) -> None:
        started.append(work)
        work.close()

    app = SimpleNamespace(
        is_running=True,
        _remote_telegram_bridges=list,
        _remote_owner_state=lambda: SimpleNamespace(
            _remote_bridge_manager=SimpleNamespace(bridges=lambda _platform: ["phone"])
        ),
        _remote_menu_worker=None,
        _sync_remote_command_menu=None,
        run_worker=run_worker,
    )
    NovaApp._schedule_remote_command_menu(app)
    assert started


async def test_an_approval_is_not_repeated_as_a_command_panel() -> None:
    from novacode_cli.tui.screens import PlanApprovalModal

    reply = AsyncMock()
    app = SimpleNamespace(screen="chat")
    panel = RemoteCommandPanel(app, RemoteMessage(RemotePlatform.MOBILE, 1, "u", "", reply))
    app.screen = PlanApprovalModal("Plan", "text")
    await panel.refresh()
    reply.assert_not_awaited()
