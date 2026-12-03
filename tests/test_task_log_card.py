"""Task logs open as a folding card that follows the task until it ends."""

from novacode_cli.shell.jobs import JobRegistry
from novacode_cli.tui.widgets import TaskLogCard, task_log_lines
from tests.test_tui_sessions import _app, isolated_session_config  # noqa: F401


def test_progress_redraws_keep_only_what_the_terminal_shows():
    output = "start\r\ndownloading  10%\rdownloading  80%\rdownloading 100%\ndone\n"
    assert task_log_lines(output) == ["start", "downloading 100%", "done"]
    assert task_log_lines("") == []
    assert task_log_lines("a\nb\nc\n", limit=2) == ["b", "c"]


async def test_the_card_follows_a_running_task_then_stops(monkeypatch):
    monkeypatch.setattr(TaskLogCard, "PAINT_INTERVAL", 0.01)
    registry = JobRegistry()
    job = registry.add("npm run dev", "execute")
    app = _app()
    async with app.run_test(size=(90, 30)) as pilot:
        card = TaskLogCard(job, registry)
        await app._mount(card)
        await pilot.pause()
        header = card._header.plain
        assert f"{job.task_id} logs" in header and "no output yet" in header
        assert "$ npm run dev" in header

        registry.append_log(job.id, "\x1b[32mVITE\x1b[0m ready\n  -> http://localhost:5173/\n")
        await pilot.pause(0.1)
        assert card._shown == ["VITE ready", "  -> http://localhost:5173/"]
        assert "2 lines" in card._header.plain

        card.toggle_collapsed()
        await pilot.pause()
        assert card.has_class("collapsed") and "▸" in str(card.query_one(".role").content)

        registry.complete(job.id, 1)
        await pilot.pause(0.1)
        assert "failed · exit 1" in card._header.plain
        assert card._on_job_event not in registry._observers, "detached once the task ended"


async def test_a_snapshot_card_never_subscribes():
    registry = JobRegistry()
    job = registry.add("pytest", "execute")
    app = _app()
    async with app.run_test(size=(90, 30)) as pilot:
        card = TaskLogCard(job, registry, output="1 passed\n")
        await app._mount(card)
        await pilot.pause()
        assert card._shown == ["1 passed"]
        assert not registry._observers
