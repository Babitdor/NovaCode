"""Ticking screens do work only for what changed."""

from __future__ import annotations

from textual.widgets import OptionList, Static

from novacode_cli.shell.jobs import JobRegistry
from novacode_cli.tui.command_center import CommandCenterScreen, CommandSession
from novacode_cli.tui.screens import BackgroundTasksScreen, ContextScreen
from novacode_cli.ui.ui_elements import TokenTracker
from tests.test_command_center import Host
from tests.test_tasks_panel_refresh import _app


def _count(monkeypatch, cls, name):
    calls = []
    original = getattr(cls, name)

    def spy(self, *args, **kwargs):
        calls.append(self.id)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(cls, name, spy)
    return calls


async def test_command_center_tick_leaves_unchanged_rows_alone(monkeypatch):
    rows = [
        CommandSession(key=f"pane:{n}", pane_id=str(n), title=f"task {n}", status="Working")
        for n in range(3)
    ]
    screen = CommandCenterScreen(None, lambda: rows)
    async with Host(screen).run_test(size=(140, 36)) as pilot:
        await screen.workers.wait_for_complete()
        await pilot.pause()
        screen._paint()
        updates = _count(monkeypatch, Static, "update")
        rebuilds = _count(monkeypatch, OptionList, "clear_options")
        replaced = _count(monkeypatch, OptionList, "replace_option_prompt_at_index")
        screen._paint()
        assert not updates and not rebuilds and not replaced

        rows[1] = CommandSession(key="pane:1", pane_id="1", title="task 1", status="Ready")
        screen._group_index = 2  # no grouping: a status change keeps every row's place
        screen._paint()  # regrouping drops the headers, so this one rebuilds
        rebuilds.clear()
        rows[1] = CommandSession(key="pane:1", pane_id="1", title="task 1", status="Needs you")
        screen._paint()
        assert not rebuilds
        assert len(replaced) == 1
        listing = screen.query_one("#cc-list", OptionList)
        assert "Needs you" in str(listing.get_option("pane:1").prompt)


async def test_tasks_panel_rebuild_reuses_finished_rows():
    registry = JobRegistry()
    done = registry.add("finished", tool_name="tui-shell")
    registry.complete(done.id, 0)
    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        screen = BackgroundTasksScreen(registry=registry)
        app._post_to_ui = lambda callback, *args: callback(*args)
        app.push_screen(screen)
        await pilot.pause()
        ol = screen.query_one("#tasks-list", OptionList)
        for command in ("first", "second"):  # each new running job forces a rebuild
            registry.add(command, tool_name="tui-shell")
            screen._refresh()
            if command == "first":
                row = ol.get_option_at_index(1)
        assert ol.option_count == 3
        assert ol.get_option_at_index(2) is row


async def test_context_screen_tick_without_new_usage_updates_nothing(monkeypatch):
    tracker = TokenTracker()
    tracker.set_model("claude-opus-5")
    tracker.set_baseline(400)
    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        screen = ContextScreen(tracker, "claude-opus-5")
        app.push_screen(screen)
        await pilot.pause()
        screen.refresh_data()
        updates = _count(monkeypatch, Static, "update")
        screen.refresh_data()
        assert not [i for i in updates if i and i.startswith("context-")]


async def test_tasks_panel_trailing_refresh_keeps_the_throttle_window_open(monkeypatch):
    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        screen = BackgroundTasksScreen(registry=JobRegistry())
        app.push_screen(screen)
        await pilot.pause()
        refreshes = []
        monkeypatch.setattr(screen, "_refresh", lambda: refreshes.append(1))
        monkeypatch.setattr(screen, "set_timer", lambda _delay, callback: callback)
        screen._mark_events_dirty()  # leading edge
        screen._mark_events_dirty()
        screen._event_flush_timer()  # the window closes: trailing refresh
        screen._mark_events_dirty()  # still inside the next window
        assert len(refreshes) == 2
