"""NovaConnect in the TUI: the /remote dialog starts the phone and shows its QR code,
and the composer shows a Phone badge while a phone can reach the session."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from textual.widgets import Button, Static

from novacode_cli.tui.app import NovaApp
from novacode_cli.tui.screens import RemoteScreen
from tests.test_tui_sessions import _app, isolated_session_config  # noqa: F401

LINK = (
    "novaconnect://pair?v=1&r=https%3A%2F%2Frelay.example.com&h="
    + "h" * 22
    + "&k="
    + "k" * 43
    + "&s="
    + "s" * 43
)


@pytest.mark.parametrize("size", [(110, 50), (70, 30)])
async def test_the_remote_dialog_starts_the_phone_and_shows_its_qr_code(
    monkeypatch, tmp_path, size
):
    from novacode_cli.remote import config

    monkeypatch.setattr(config, "_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "_CONFIG_FILE", tmp_path / "remote.json")
    app = _app()
    async with app.run_test(size=size) as pilot:
        screen = RemoteScreen(app.session_state)
        await app.push_screen(screen)
        await pilot.pause()
        calls: list[str] = []
        monkeypatch.setattr(screen, "_run_remote", calls.append)
        screen.query_one("#start-mobile", Button).press()
        await pilot.pause()
        screen.query_one("#remote-relay").value = "https://relay.example.com"
        screen.query_one("#start-mobile", Button).press()
        await pilot.pause()
        assert calls == ["start mobile", "start mobile --relay https://relay.example.com"]

        box = screen.query_one("#remote-qr-box")
        assert not box.has_class("shown"), "no code until a phone bridge starts"
        screen._show_pairing(
            "NovaConnect is connected through https://relay.example.com.\n"
            "Scan this with the NovaConnect app, on any network:\n\n  " + LINK + "\n"
        )
        await pilot.pause()
        assert box.has_class("shown")
        shown = str(screen.query_one("#remote-qr", Static).render())
        assert "works once, for 5 minutes" in shown and LINK in shown
        assert "█" in shown or "▀" in shown, "the QR code itself is drawn"

        screen._show_pairing("NovaConnect error: no relay")
        await pilot.pause()
        assert not box.has_class("shown"), "an error leaves no stale code"


async def test_the_composer_shows_a_phone_badge_while_novaconnect_runs(monkeypatch):
    app = _app()
    bridges: list = []
    monkeypatch.setattr(NovaApp, "_remote_mobile_bridges", lambda self: bridges)
    async with app.run_test(size=(120, 40)) as pilot:
        badge = app.query_one("#phone-badge", Button)
        app._refresh_phone_badge()
        await pilot.pause()
        assert not badge.has_class("shown"), "hidden while no phone bridge runs"

        relay = SimpleNamespace(
            relay="https://relay.example.com",
            devices=lambda: [{"id": "a", "online": True}, {"id": "b", "online": False}],
        )
        bridges.append(SimpleNamespace(is_connected=True, relay=relay))
        app._refresh_phone_badge()
        await pilot.pause()
        assert badge.has_class("shown") and str(badge.label) == "● Phone · 1"
        assert "1 phone online of 2 paired" in str(badge.tooltip)

        bridges[0] = SimpleNamespace(is_connected=True, relay=None)
        app._refresh_phone_badge()
        assert str(badge.label) == "● Phone · Wi-Fi"

        bridges.clear()
        app._refresh_phone_badge()
        assert not badge.has_class("shown"), "gone after /remote stop"
