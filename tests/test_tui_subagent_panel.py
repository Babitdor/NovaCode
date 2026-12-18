"""Subagent status rows open isolated live Markdown and tool previews."""

from __future__ import annotations

import asyncio
import time
from io import StringIO
from typing import TYPE_CHECKING

import pytest

from novacode_cli import ui_events as ev

if TYPE_CHECKING:
    from textual.screen import Screen

try:
    import textual  # noqa: F401

    _HAS_TEXTUAL = True
except ImportError:  # pragma: no cover
    _HAS_TEXTUAL = False


@pytest.fixture(autouse=True)
def _isolate_panel_tests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("NOVA_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    import novacode_cli.config.config as config_module
    from novacode_cli.config.nova_config import NovaConfig

    monkeypatch.setattr(config_module, "HOME_DIR", tmp_path / ".nova")

    def isolated_config(config):
        config.config_dir = tmp_path / ".nova"
        config.config_path = config.config_dir / "Nova.config.json"
        config._config = {}
        config._loaded = {}
        config._load()

    monkeypatch.setattr(NovaConfig, "__init__", isolated_config)
    if _HAS_TEXTUAL:
        from novacode_cli.tui.app import NovaApp

        async def no_warmup(self: object) -> None:
            pass

        monkeypatch.setattr(NovaApp, "_eager_voice_warmup", no_warmup)


def _app():
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker
    from tests.test_tui_app import _SS, _FakeAgent

    return NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="deepseek-v4.1-flash",
    )


def _task(task_id: str, **kwargs) -> ev.SubagentTask:
    base: dict[str, object] = {
        "task_id": task_id,
        "status": "running",
        "label": "research: docling",
        "started_at": 0.0,
    }
    base.update(kwargs)
    return ev.SubagentTask(**base)  # type: ignore[arg-type]


def _preview_text(screen: Screen, width: int) -> str:
    """Everything the preview draws, as plain text: each Static's own content."""
    from rich.console import Console

    console = Console(width=width, record=True, file=StringIO())
    for widget in screen.query("#preview-body Static"):
        visual = widget.visual
        # Text becomes Textual Content; Markdown stays a Rich renderable.
        if getattr(visual, "plain", None) is not None:
            console.print(visual.plain, markup=False)
        elif getattr(visual, "_renderable", None) is not None:
            console.print(visual._renderable)
    return console.export_text()


@pytest.mark.timeout(90)
@pytest.mark.parametrize("phase_kind", ["direct", "eval"])
@pytest.mark.parametrize("size", [(120, 44), (55, 24)])
async def test_local_task_opens_live_preview_without_leaking_details(
    phase_kind: str, size: tuple[int, int]
) -> None:
    from textual.widgets import Static

    from novacode_cli.tui.screens import SubagentPreviewScreen

    app = _app()
    async with app.run_test(size=size) as pilot:
        app._set_home_visible(visible=False)
        await app._render(_task("a", phase_kind=phase_kind, subagent_type="reviewer"))
        await pilot.pause()
        widget = app._inline_subagents["a"]
        assert isinstance(widget, Static)
        assert widget.can_focus
        assert "reviewer" in str(widget.render())
        assert "running" in str(widget.render())
        assert not app.query_one("#subagents-dock").has_class("active")
        assert app._subagents_tick is None
        screen = app.screen
        await app._render(ev.SubagentPreview("a", "text", "## Findings\n\n**Two** hits."))
        await app._render(ev.SubagentPreview("a", "tool", "grep(secret)", "c1"))
        await app._render(_task("b", phase_kind=phase_kind, subagent_type="other"))
        await app._render(ev.SubagentPreview("b", "text", "Other agent's private output"))
        await pilot.pause()
        widget.scroll_visible(animate=False, immediate=True)
        await pilot.pause()
        assert await pilot.click(widget)
        await pilot.pause()
        preview = app.screen
        assert isinstance(preview, SubagentPreviewScreen)
        # The agent's prose is the main page's message widget, under the agent's name.
        assert len(list(preview.query("ChatMessage.user"))) == 1  # The task it was given.
        messages = list(preview.query("ChatMessage.nova"))
        assert len(messages) == 1
        assert "reviewer" in str(messages[0]._header)
        await app._render(ev.SubagentPreview("a", "result", "2 matches", "c1"))
        await preview._refresh()
        rendered = _preview_text(preview, size[0])
        assert "Two hits." in rendered
        assert "**Two**" not in rendered
        assert "grep(secret)" in rendered
        assert "2 matches" in rendered
        assert "Other agent's private output" not in rendered
        assert "grep(secret)" not in str(widget.render())
        await pilot.press("escape")
        assert app.screen is screen
        await app._render(_task("a", phase_kind=phase_kind, status="done"))
        widget.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SubagentPreviewScreen)
        assert "2 matches" in str(app.screen._state)
        await pilot.press("escape")


@pytest.mark.timeout(90)
async def test_preview_draws_calls_with_their_arguments_and_output() -> None:
    """Fed the call's name, arguments and output, a row reads like the main page's."""
    from novacode_cli.tui.code_mode_panel import CodeModePanel
    from novacode_cli.tui.screens import SubagentPreviewScreen

    app = _app()
    async with app.run_test(size=(120, 44)) as pilot:
        app._set_home_visible(visible=False)
        await app._render(_task("a", phase_kind="direct", subagent_type="reviewer"))
        await app._render(
            ev.SubagentPreview(
                "a", "tool", "grep(todo)", "c1", name="grep", args={"pattern": "todo"}
            )
        )
        await app._render(
            ev.SubagentPreview(
                "a", "result", "✓ 2 matches", "c1", output="a.py:3: todo\nb.py:9: todo"
            )
        )
        await app._render(
            ev.SubagentPreview(
                "a", "tool", "write_file(x.py)", "c2", name="write_file", args={"file_path": "x.py"}
            )
        )
        await app._render(ev.SubagentPreview("a", "error", "✗ read-only", "c2", output="denied"))
        await app._render(
            ev.SubagentPreview("a", "tool", "ls()", "c3", name="ls", args={"path": "/"})
        )
        await pilot.pause()
        app._open_subagent_preview("a")
        await pilot.pause()
        preview = app.screen
        assert isinstance(preview, SubagentPreviewScreen)
        grep, write, listing = preview.query(CodeModePanel)
        # Done, with its own arguments and the full output behind the disclosure.
        assert not grep.has_class("tool-active")
        assert not grep.has_class("failed")
        assert grep._output_text == "a.py:3: todo\nb.py:9: todo"
        assert '"pattern": "todo"' in grep._source_text
        # A failure is marked the same way, and an edit shows its own output rather
        # than an empty diff (this preview is never sent the file record that fills one).
        assert write.has_class("failed")
        assert write._output_text == "denied"
        assert write.output is None
        # No result yet: still running.
        assert listing.has_class("tool-active")


@pytest.mark.timeout(90)
async def test_ctrl_o_expands_the_previews_own_rows_not_the_page_behind_it() -> None:
    from novacode_cli.tui.code_mode_panel import CodeModePanel

    app = _app()
    async with app.run_test(size=(110, 40)) as pilot:
        app._set_home_visible(visible=False)
        await app._render(_task("a", phase_kind="direct", subagent_type="reviewer"))
        await app._render(ev.SubagentPreview("a", "tool", "ls()", "c1", name="ls", args={}))
        await app._render(ev.SubagentPreview("a", "result", "", "c1", output="README.md"))
        await pilot.pause()
        app._open_subagent_preview("a")
        await pilot.pause()
        (panel,) = app.screen.query(CodeModePanel)
        assert panel.collapsed
        await pilot.press("ctrl+o")
        await pilot.pause()
        assert not panel.collapsed
        assert not app._tools_expanded  # The transcript behind it was left alone.
        await pilot.press("ctrl+o")
        await pilot.pause()
        assert panel.collapsed


@pytest.mark.timeout(90)
async def test_preview_updates_in_place_as_the_agent_works() -> None:
    from novacode_cli.tui.code_mode_panel import CodeModePanel

    app = _app()
    async with app.run_test(size=(100, 40)) as pilot:
        app._set_home_visible(visible=False)
        await app._render(_task("a", phase_kind="direct", subagent_type="reviewer"))
        await app._render(ev.SubagentPreview("a", "text", "Reading"))
        await pilot.pause()
        app._open_subagent_preview("a")
        await pilot.pause()
        preview = app.screen
        (message,) = preview.query("ChatMessage.nova")
        await app._render(ev.SubagentPreview("a", "text", " the code."))
        await app._render(ev.SubagentPreview("a", "tool", "ls()", "c1", name="ls", args={}))
        await preview._refresh()
        # The same widgets, extended: streaming prose does not rebuild the page.
        assert list(preview.query("ChatMessage.nova")) == [message]
        assert "Reading the code." in message.raw_text
        (panel,) = preview.query(CodeModePanel)
        await app._render(ev.SubagentPreview("a", "result", "", "c1", output="README.md"))
        await preview._refresh()
        assert list(preview.query(CodeModePanel)) == [panel]
        assert panel._output_text == "README.md"


@pytest.mark.asyncio
async def test_subagent_compaction_updates_only_its_panel_row():
    app = _app()
    async with app.run_test(size=(110, 40)):
        app._ingest_subagent_task(_task("worker-a", label="research: docs"))
        app._ingest_subagent_task(_task("worker-b", label="tests: package"))
        await app._render(ev.SubagentCompaction("worker-a", True))
        app._paint_subagents()
        body = str(app.query_one("#subagents-body").render())
        assert "compacting" in body
        assert app._subagent_rows["worker-a"].compacting
        assert not app._subagent_rows["worker-b"].compacting
        await app._render(ev.SubagentCompaction("worker-a", False))
        assert not app._subagent_rows["worker-a"].compacting


@pytest.mark.parametrize(
    "status,word", [("done", "completed"), ("failed", "failed"), ("stopped", "stopped")]
)
async def test_inline_status_updates_same_line_and_keeps_other_agent_running(status, word):
    app = _app()
    async with app.run_test(size=(120, 44)):
        await app._render(_task("a", subagent_type="reviewer"))
        await app._render(_task("b", subagent_type="reviewer"))
        widget = app._inline_subagents["a"]
        await app._render(
            _task(
                "a",
                status=status,
                duration_ms=2500,
                error="provider unavailable" if status == "failed" else "",
            )
        )
        assert app._inline_subagents["a"] is widget
        assert word in str(widget.render())
        assert "2.5s" in str(widget.render())
        if status == "failed":
            assert "provider unavailable" in str(widget.render())
        assert len(app.query(".subagent-inline")) == 2
        assert set(app._subagent_widgets) == {"b"}
        assert "running" in str(app._inline_subagents["b"].render())


async def test_activity_and_detailed_events_share_one_inline_line():
    app = _app()
    async with app.run_test(size=(120, 44)):
        await app._render(ev.SubagentActivity("dispatched", subagent_type="reviewer", call_id="a"))
        widget = app._inline_subagents["a"]
        await app._render(_task("a", phase_kind="direct", subagent_type="reviewer"))
        await app._render(
            ev.SubagentActivity("tool_start", call_id="a", message="grep(secret)", detail="tool")
        )
        await app._render(ev.SubagentActivity("status", call_id="a", message="verbose progress"))
        assert app._inline_subagents["a"] is widget
        assert len(app.query(".subagent-inline")) == 1
        assert "grep" not in str(widget.render())
        assert not app._subagent_tool_to_task
        await app._render(ev.SubagentActivity("completed", subagent_type="reviewer", call_id="a"))
        await app._render(_task("a", phase_kind="direct", status="failed", error="rate limit"))
        assert "failed" in str(widget.render())
        assert "rate limit" in str(widget.render())
        assert len(app.query(".subagent-inline")) == 1


@pytest.mark.parametrize("event", [ev.Done(), ev.Cancelled(), ev.Error("provider stopped")])
async def test_turn_end_marks_inline_tasks_stopped(event):
    app = _app()
    async with app.run_test(size=(120, 44)):
        await app._render(_task("a", started_at=time.time() - 3))
        await app._render(event)
        assert app._subagent_rows["a"].status == "stopped"
        assert "stopped" in str(app._inline_subagents["a"].render())
        assert not app._subagent_widgets
        assert app._subagents_tick is None


async def test_async_panel_survives_local_turn_and_local_tasks_stay_inline():
    app = _app()
    async with app.run_test(size=(120, 44)):
        app._ingest_async_tasks(
            {"a": {"task_id": "a", "agent_name": "remote-reviewer", "status": "running"}}
        )
        await app._render(_task("local", subagent_type="local-reviewer"))
        app._paint_subagents()
        assert {row.task_id for row in app._subagent_task_list()} == {"async:a"}
        body = str(app.query_one("#subagents-body").render())
        assert "remote-reviewer" in body
        assert "local-reviewer" not in body
        await app._render(ev.Cancelled())
        assert app._subagent_rows["async:a"].status == "running"
        assert app._subagents_tick is not None
        app._ingest_async_tasks({"a": {"task_id": "a", "status": "success"}})
        app._paint_subagents()
        assert not app.query_one("#subagents-dock").has_class("active")
        assert app._subagents_tick is None


async def test_code_mode_delegations_live_in_the_dock_not_inline():
    """A `task()` call from a Code Mode snippet shows in the SubagentsDock —
    the same panel async tasks use — instead of an inline transcript card."""
    app = _app()
    async with app.run_test(size=(120, 44)):
        app._set_home_visible(visible=False)
        code_task = _task(
            "mcp-code-abc123",
            phase_kind="code",
            subagent_type="researcher",
            label="research: docling",
        )
        await app._render(code_task)
        app._paint_subagents()
        body = str(app.query_one("#subagents-body").render())
        assert "research: docling" in body
        assert {row.task_id for row in app._subagent_task_list()} == {"mcp-code-abc123"}
        assert not app._inline_subagents, "code delegations skip the inline card"

        # Completion flips the row and collapses the dock.
        await app._render(
            _task("mcp-code-abc123", phase_kind="code", status="done", duration_ms=4200)
        )
        app._paint_subagents()
        assert app._subagent_rows["mcp-code-abc123"].status == "done"
        assert not app.query_one("#subagents-dock").has_class("active")


async def test_code_mode_error_lands_in_the_dock_row():
    app = _app()
    async with app.run_test(size=(120, 44)):
        app._set_home_visible(visible=False)
        await app._render(_task("mcp-code-err", phase_kind="code", subagent_type="reviewer"))
        await app._render(
            _task(
                "mcp-code-err",
                phase_kind="code",
                status="failed",
                error="Subagent timed out",
                duration_ms=900,
            )
        )
        app._paint_subagents()
        row = app._subagent_rows["mcp-code-err"]
        assert row.status == "failed"
        assert row.error == "Subagent timed out"


async def test_ingest_freezes_finished_async_duration_and_drops_stale_rows(
    monkeypatch: pytest.MonkeyPatch,
):
    """Finished rows keep their duration; rows gone from state are removed.

    Regression: the finished entry stays in graph state, so every sync
    recomputed duration from created_at — the TIME column inflated forever —
    and tasks removed from async_tasks left stale rows for the session.
    """
    app = _app()
    clock = {"now": 2000.0}
    monkeypatch.setattr("novacode_cli.tui.app.time.time", lambda: clock["now"])
    async with app.run_test(size=(120, 44)):
        app._ingest_async_tasks(
            {"a": {"task_id": "a", "agent_name": "r", "status": "success", "created_at": 1900.0}}
        )
        first = app._subagent_rows["async:a"].duration_ms
        assert first == 100_000, first
        clock["now"] = 2900.0
        app._ingest_async_tasks({"a": {"task_id": "a", "status": "success"}})
        assert app._subagent_rows["async:a"].duration_ms == first, "duration must stay frozen"
        # Vanished from state → row dropped.
        app._ingest_async_tasks({})
        assert "async:a" not in app._subagent_rows


async def test_clear_removes_inline_state(monkeypatch):
    app = _app()

    async def no_learning():
        pass

    monkeypatch.setattr(app, "_consolidate_learning", no_learning)
    async with app.run_test(size=(120, 44)) as pilot:
        await app._render(_task("a"))
        await app._run_clear()
        await pilot.pause()
        assert not app._inline_subagents
        assert not app._subagent_rows
        assert not app._subagent_widgets
        assert not app.query(".subagent-inline")


async def test_escape_cancels_stream_and_stops_inline_subagent(monkeypatch):
    app = _app()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def stream(_text, _assistant_id=None):
        await app._render(_task("live", subagent_type="researcher", started_at=time.time()))
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(app, "_do_stream", stream)
    async with app.run_test(size=(120, 44)) as pilot:
        app.run_worker(app._stream_prompt("run a subagent"), group="turn")
        from tests.test_tui_app import _wait_until

        assert await _wait_until(pilot, started.is_set, timeout=5)
        await pilot.press("escape")
        assert await _wait_until(pilot, cancelled.is_set, timeout=5)
        assert await _wait_until(pilot, lambda: not app._turn_active)
        assert app._subagent_rows["live"].status == "stopped"
        assert "stopped" in str(app._inline_subagents["live"].render())
        assert app._subagents_tick is None


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
async def test_worker_cleanup_stops_rows_without_a_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
    failure: type[BaseException],
) -> None:
    app = _app()

    async def interrupted_stream(_text: str, _assistant_id: str | None) -> None:
        await app._render(_task("unfinished", phase_kind="direct", started_at=time.time()))
        raise failure()

    monkeypatch.setattr(app, "_do_stream", interrupted_stream)
    async with app.run_test(size=(120, 44)) as pilot:
        turn = app._dispatch("start")
        await turn.wait()
        await pilot.pause()
        assert not app._turn_active
        assert app._subagent_rows["unfinished"].status == "stopped"
        assert app._subagent_rows["unfinished"].duration_ms is not None
        assert app._subagents_tick is None


@pytest.mark.timeout(30)
async def test_spawned_teammate_uses_inline_lifecycle_without_agent_server(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from novacode_cli.teams.coordinator import TeamCoordinator
    from novacode_cli.teams.models import Identity

    server_specs = Mock(
        side_effect=AssertionError("Team display must not consult the agent server")
    )
    monkeypatch.setattr(
        "novacode_cli.agents.default_subagents.async_subagents.retrieve_async_subagents",
        server_specs,
    )
    adapter = AsyncMock()
    adapter.start.return_value.stop.return_value = True
    host = TeamCoordinator(tmp_path, Identity("project", "root"), {"default": adapter})
    app = _app()
    try:
        team = await host.request(host.lead, "team_create", {"name": "review"})
        agent = await host.spawn(host.lead, "Review the code", team["id"])
        await host.on_event(agent["id"], "running", {"model": "configured-model"})
        events = host.drain_events()
        assert events and all(event.phase_kind == "team" for event in events)
        async with app.run_test(size=(120, 44)) as pilot:
            for event in events:
                await app._render(event)
            await pilot.pause()
            widget = app._inline_subagents[agent["id"]]
            assert "running" in str(widget.render())
            assert not app.query_one("#subagents-dock").has_class("active")
            await app._render(ev.Done())
            await app._render(ev.Cancelled())
            assert app._subagent_rows[agent["id"]].status == "running"
            assert agent["id"] in app._subagent_widgets
            assert "running" in str(widget.render())
            screen = app.screen
            await pilot.click(widget)
            app._open_subagent_preview(agent["id"])
            await pilot.pause()
            assert app.screen is screen
            server_specs.assert_not_called()
            await host.on_event(agent["id"], "idle", {"summary": "Review completed"})
            for event in host.drain_events():
                await app._render(event)
            assert app._inline_subagents[agent["id"]] is widget
            assert "completed" in str(widget.render())
            assert app._subagent_rows[agent["id"]].model == "configured-model"
            assert agent["id"] not in app._subagent_widgets
            server_specs.assert_not_called()
    finally:
        await host.close()
