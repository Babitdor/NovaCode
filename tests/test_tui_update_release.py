"""Release notices stay in the transcript and open a usable changelog page."""

import asyncio
from unittest.mock import Mock

from textual.widgets import Button, Link, ProgressBar, Static

from novacode_cli import updates
from novacode_cli.tui.update_notice import ChangelogScreen, UpdateDownload, UpdateNotice
from tests.test_tui_sessions import _app, isolated_session_config  # noqa: F401


async def test_available_release_notice_is_deduplicated_and_view_more_opens_changelog(monkeypatch):
    status = updates.UpdateStatus(
        True,
        "old",
        "new",
        release_version="1.0.15",
        release_title="NovaCode 1.0.15 · Responsive shells",
        release_notes="# NovaCode 1.0.15\n\n- Ctrl+B works\n",
        changelog_url="https://github.com/Babitdor/NovaCode/blob/main/changelog/CHANGELOG-v1.0.15.md",
    )
    app = _app()
    check = Mock(return_value=status)
    monkeypatch.setattr(updates, "check_for_update", check)
    monkeypatch.setattr(updates, "release_details", lambda value: value)
    async with app.run_test(size=(70, 25)) as pilot:
        monkeypatch.delenv("NOVA_DISABLE_UPDATE_CHECK")
        await asyncio.gather(app._check_nova_update(), app._check_nova_update())
        notices = list(app.query(UpdateNotice))
        assert len(notices) == 1
        assert "1.0.15" in str(notices[0].query_one(Static).content)
        notices[0].query_one(Button).press()
        await pilot.pause()
        assert isinstance(app.screen, ChangelogScreen)
        assert "1.0.15" in str(app.screen.query_one("#modal-title", Static).content)
        assert app.screen.query_one("#changelog-link", Link).url == status.changelog_url
        await pilot.press("escape")
        assert not isinstance(app.screen, ChangelogScreen)


async def test_update_downloads_then_offers_the_restart_and_release_notes(monkeypatch):
    status = updates.UpdateStatus(
        True,
        "old",
        "new",
        release_version="1.0.15",
        release_title="NovaCode 1.0.15",
        changelog_url="https://github.com/Babitdor/NovaCode/tree/main/changelog",
    )
    downloaded = []

    def prefetch(value, *, on_progress):
        on_progress(0.5, "Downloading 1.0 of 2.0 MB")
        downloaded.append(value)
        return True

    monkeypatch.setattr(updates, "check_for_update", lambda **_kwargs: status)
    monkeypatch.setattr(updates, "release_details", lambda value: value)
    monkeypatch.setattr(updates, "prefetch_update", prefetch)
    app = _app()
    async with app.run_test(size=(70, 24)) as pilot:
        panel = app.query_one(UpdateDownload)
        assert not panel.display, "hidden until /update"
        await app._run_update_check("/update")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert downloaded == [status], "downloaded before asking to restart"
        assert app._update_ready == "new"
        assert panel.display
        assert "NovaCode 1.0.15 is ready to install" in str(
            panel.query_one("#update-download-label", Static).content
        )
        assert not panel.query_one(ProgressBar).display
        assert app.focused is not panel.query_one("#update-restart", Button), "never steals typing"

        panel.query_one("#update-whats-new", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, ChangelogScreen)
        await pilot.press("escape")

        restarted = []

        async def restart():
            restarted.append(True)

        monkeypatch.setattr(app, "_update_and_restart", restart)
        panel.query_one("#update-restart", Button).press()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert restarted == [True] and not panel.display


async def test_the_bar_follows_the_download(monkeypatch):
    app = _app()
    async with app.run_test(size=(70, 24)) as pilot:
        panel = app.query_one(UpdateDownload)
        panel.downloading("1.0.15", 0.25, "Downloading 1.0 of 4.0 MB")
        await pilot.pause()
        assert panel.display and panel.query_one(ProgressBar).progress == 25
        assert "Downloading 1.0 of 4.0 MB" in str(
            panel.query_one("#update-download-label", Static).content
        )
