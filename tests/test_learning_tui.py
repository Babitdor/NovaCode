"""Learning review screen decisions are revision specific and stay staged."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from textual.app import App
from textual.widgets import Button, OptionList

from novacode_cli.hermes.ledger import LearningLedger
from novacode_cli.tui.screens import LearningScreen

if TYPE_CHECKING:
    from pathlib import Path


class LearningApp(App[None]):
    def __init__(self, agent_dir: Path, project: str) -> None:
        super().__init__()
        self.agent_dir = agent_dir
        self.project = project


@pytest.mark.asyncio
async def test_learning_screen_approves_and_rejects_without_activating(tmp_path: Path) -> None:
    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    first = ledger.propose(content="First checked lesson", project="project")
    second = ledger.propose(content="Second checked lesson", project="project")
    app = LearningApp(tmp_path, "project")
    async with app.run_test() as pilot:
        await app.push_screen(LearningScreen(tmp_path, "project"))
        await pilot.pause()
        assert app._exception is None, repr(app._exception)
        assert isinstance(app.screen, LearningScreen), repr(app.screen)
        screen = app.screen
        options = screen.query_one("#learning-list", OptionList)
        assert options.option_count == 2
        assert not screen.query_one("#learning-approve", Button).disabled
        await pilot.click("#learning-approve")
        await pilot.pause()
        assert ledger.history(first.id)[-1].status == "approved"
        assert ledger.list(project="project", active=True) == []
        options.highlighted = next(
            index for index, record in enumerate(screen._records) if record.id == second.id
        )
        await pilot.pause()
        assert screen._selected().id == second.id
        assert not screen.query_one("#learning-reject", Button).disabled
        await pilot.click("#learning-reject")
        await pilot.pause()
        assert ledger.history(second.id)[-1].status == "rejected"
        assert screen.query_one("#learning-reject", Button).disabled


def test_learn_is_listed_on_tui_command_path() -> None:
    from novacode_cli.tui.app import TUI_COMMANDS

    assert TUI_COMMANDS["learn"].handler == "_passthrough_command"


@pytest.mark.asyncio
async def test_learning_review_command_opens_screen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from novacode_cli.config import config as config_module
    from novacode_cli.config import nova_config
    from novacode_cli.tui.app import NovaApp

    monkeypatch.setattr(
        nova_config,
        "NovaConfig",
        lambda: SimpleNamespace(
            get_learning_enabled=lambda: True,
        ),
    )
    monkeypatch.setattr(
        config_module,
        "settings",
        SimpleNamespace(
            get_agent_dir=lambda _assistant: tmp_path,
        ),
    )
    fake_app = SimpleNamespace(assistant_id="nova-agent", push_screen_wait=AsyncMock())
    await NovaApp._run_learning(fake_app, "/learning review")
    opened = fake_app.push_screen_wait.await_args.args[0]
    assert isinstance(opened, LearningScreen)
    assert opened._agent_dir == tmp_path


@pytest.mark.asyncio
async def test_learning_screen_shows_and_runs_the_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import Static

    from novacode_cli.hermes import candidate_eval

    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    skill = ledger.propose(
        content="Check pytest first",
        kind="skill",
        project="project",
        target="pytest-check",
        evidence=("signature:abc",),
    )
    prompt = ledger.propose(content="p", kind="prompt", target="x.jinja", scope="shared")
    calls = []

    async def fake_evaluate_now(
        reference: str,
        *,
        agent_dir: Path,
        project: str,
        model: object = None,  # noqa: ARG001 - the TUI passes the session's model
    ) -> str:
        calls.append((reference, agent_dir, project))
        ledger.record_evaluation(
            reference, {"verdict": "pass", "score": 0.9, "addresses": ["a"], "cited": 1}
        )
        return f"{reference}: pass 0.90"

    monkeypatch.setattr(candidate_eval, "evaluate_now", fake_evaluate_now)
    app = LearningApp(tmp_path, "project")
    async with app.run_test() as pilot:
        await app.push_screen(LearningScreen(tmp_path, "project"))
        await pilot.pause()
        screen = app.screen
        options = screen.query_one("#learning-list", OptionList)
        evaluate = screen.query_one("#learning-evaluate", Button)
        detail = screen.query_one("#learning-detail", Static)

        options.highlighted = next(i for i, r in enumerate(screen._records) if r.id == prompt.id)
        await pilot.pause()
        assert evaluate.disabled, "prompt proposals have their own A/B check"

        options.highlighted = next(i for i, r in enumerate(screen._records) if r.id == skill.id)
        await pilot.pause()
        assert "Evaluation" in str(detail.content)
        assert "not evaluated" in str(detail.content)
        assert not evaluate.disabled
        await pilot.press("e")
        for _ in range(50):  # a worker: the screen stays responsive while it runs
            if "pass 0.90" in str(screen.query_one("#learning-message", Static).content):
                break
            await pilot.pause(0.05)
        await pilot.pause()
        assert calls == [(skill.reference, tmp_path, "project")]
        assert screen._selected().id == skill.id, "selection kept after the reload"
        assert "pass 0.90 · addresses 1/1 cited failures" in str(detail.content)
        assert "pass 0.90" in str(screen.query_one("#learning-message", Static).content)

        ledger.transition(skill.reference, "approve")
        await pilot.click("#learning-refresh")
        await pilot.pause()
        assert evaluate.disabled, "only pending candidates are evaluated"


@pytest.mark.asyncio
async def test_learning_evaluate_command_reports_in_the_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from novacode_cli.config import config as config_module
    from novacode_cli.config import nova_config
    from novacode_cli.hermes import candidate_eval
    from novacode_cli.tui.app import NovaApp

    monkeypatch.setattr(
        nova_config, "NovaConfig", lambda: SimpleNamespace(get_learning_enabled=lambda: True)
    )
    monkeypatch.setattr(
        config_module, "settings", SimpleNamespace(get_agent_dir=lambda _assistant: tmp_path)
    )

    async def fake_evaluate_now(
        reference: str,
        *,
        agent_dir: Path,
        project: str,
        model: object = None,  # noqa: ARG001 - the TUI passes the session's model
    ) -> str:
        if reference == "bad@1":
            raise ValueError("Proposal does not belong to this project")
        return f"{reference}: fail 0.20"

    monkeypatch.setattr(candidate_eval, "evaluate_now", fake_evaluate_now)
    logged = []
    fake_app = SimpleNamespace(
        assistant_id="nova-agent",
        session_state=None,
        notify=lambda *a, **k: logged.append(("toast", str(a[0]))),
        _log=lambda text, **k: logged.append(("log", str(text), k.get("transcript", False))),
    )
    await NovaApp._run_learning(fake_app, "/learning evaluate abc123@2")
    assert logged == [("toast", "Evaluating abc123@2…"), ("log", "abc123@2: fail 0.20", True)]
    logged.clear()
    await NovaApp._run_learning(fake_app, "/learning evaluate bad@1")
    assert logged[-1] == ("log", "Proposal does not belong to this project", False)
    logged.clear()
    await NovaApp._run_learning(fake_app, "/learning evaluate")
    assert logged == [("log", "Usage: /learning evaluate <id@revision>|all", False)]


@pytest.mark.asyncio
async def test_learning_screen_stays_responsive_while_the_judge_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from textual.widgets import Static

    from novacode_cli.hermes import candidate_eval

    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    for name in ("one", "two"):
        ledger.propose(content=name, kind="lesson", project="project", target=name)
    release = asyncio.Event()

    async def slow_evaluate_now(
        reference: str,
        *,
        agent_dir: Path,
        project: str,
        model: object = None,  # noqa: ARG001 - the TUI passes the session's model
    ) -> str:
        await release.wait()  # a model call that takes as long as it takes
        return f"{reference}: unknown (slow)"

    monkeypatch.setattr(candidate_eval, "evaluate_now", slow_evaluate_now)
    app = LearningApp(tmp_path, "project")
    async with app.run_test() as pilot:
        await app.push_screen(LearningScreen(tmp_path, "project"))
        await pilot.pause()
        screen = app.screen
        options = screen.query_one("#learning-list", OptionList)
        first = screen._selected().reference
        await pilot.press("e")
        await pilot.press("down")  # processed while the judge is still running
        await pilot.pause()
        assert options.highlighted == 1
        assert screen.query_one("#learning-evaluate", Button).disabled, "one at a time"
        assert "Evaluating" in str(screen.query_one("#learning-message", Static).content)
        release.set()
        for _ in range(50):
            if "unknown (slow)" in str(screen.query_one("#learning-message", Static).content):
                break
            await pilot.pause(0.05)
        assert str(screen.query_one("#learning-message", Static).content).startswith(first)
