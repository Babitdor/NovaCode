"""NovaConnect's mode pill: a phone reads and switches the composer's modes."""

from __future__ import annotations

import asyncio

import pytest
from textual.widgets import Button

from novacode_cli.config.nova_config import NovaConfig
from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.mobile_bridge import MobileBridge
from novacode_cli.tui.app import NovaApp
from tests.test_mobile_peers import rpc
from tests.test_tui_app import _disable_live_update_checks  # noqa: F401
from tests.test_tui_home_preferences import _app, no_system_sampling  # noqa: F401
from tests.test_tui_sessions import _add_pane


def _bridge(app: NovaApp | None) -> MobileBridge:
    bridge = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "t" * 43, "0"), asyncio.Queue(), port=0
    )
    bridge.app = app
    return bridge


@pytest.mark.timeout(60)
async def test_the_phone_switches_the_terminals_modes(monkeypatch):
    async def enable(self):
        self.session_state.plan_mode_enabled = True
        self._update_mode_badge()
        return True

    async def saved(self):
        return None

    monkeypatch.setattr(NovaApp, "_enable_plan_mode", enable)
    monkeypatch.setattr(NovaApp, "_save_session", saved)
    app = _app()
    bridge = _bridge(app)

    async def read(task="cli"):
        answer, error = await rpc(bridge, "read_modes", {"taskId": task})
        assert not error, answer
        return {m["id"]: m for m in answer["modes"]}

    async def put(mode, value, task="cli"):
        answer, error = await rpc(
            bridge, "set_mode", {"taskId": task, "id": mode, "value": value}
        )
        return answer if error else {m["id"]: m for m in answer["modes"]}

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        modes = await read()
        assert modes["code"]["value"] is True and modes["freehand"]["value"] is False
        assert modes["agent"]["value"] == "nova" and modes["lite"]["value"] == "off"
        assert "strength" not in modes, "nothing to tune while Lite Mode is off"
        assert modes["approval"]["value"] == "manual" and "plan" not in modes

        # A saved preference: the file, the terminal's button and the answer agree.
        assert (await put("code", False))["code"]["value"] is False
        assert not NovaConfig().get_code_mode_enabled()
        assert not app.query_one("#code-mode-toggle", Button).has_class("enabled")

        assert (await put("lite", "ponytail"))["strength"]["value"] == "full"
        assert (await put("strength", "ultra"))["strength"]["value"] == "ultra"
        assert NovaConfig().get_ponytail_level() == "ultra"
        assert app.query_one("#caveman-toggle", Button).has_class("mode-ponytail")

        # Session modes go through the same handlers as the buttons.
        assert (await put("approval", "plan"))["approval"]["value"] == "plan"
        assert app.query_one("#plan-toggle", Button).has_class("enabled")
        assert (await put("approval", "acceptEdits"))["approval"]["value"] == "acceptEdits"
        assert app.session_state.auto_approve is True and not app.session_state.plan_mode_enabled
        assert (await put("approval", "manual"))["approval"]["value"] == "manual"
        assert app.session_state.auto_approve is False
        for mode, flag in (
            ("oracle", "oracle_enabled"),
            ("prime", "prime_enabled"),
            ("passing", "handoff_enabled"),
            ("browser", "browser_mode_enabled"),
        ):
            assert (await put(mode, True))[mode]["value"] is True, mode
            assert getattr(app.session_state, flag) is True
            assert (await put(mode, False))[mode]["value"] is False, mode
        assert (await put("agent", "nora"))["agent"]["value"] == "nora"
        assert app.session_state.agent_profile == "nora"

        # Only what was offered, and only in its own type.
        for mode, value in (
            ("agent", "mallory"),
            ("code", "yes"),
            ("code", 1),
            ("strength", "wenyan-full"),
            ("lite", None),
            ("auto_approve", True),
            ("approval", "auto"),
            ("approval", True),
        ):
            assert isinstance(await put(mode, value), str), (mode, value)

        # A running turn holds the modes that swap the toolset, not the others.
        app._turn_active = True
        assert "Nova is working" in await put("approval", "plan")
        assert (await put("approval", "acceptEdits"))["approval"]["value"] == "acceptEdits", "mid-turn"
        assert (await put("approval", "manual"))["approval"]["value"] == "manual"
        assert (await put("code", True))["code"]["value"] is True
        app._turn_active = False

        # Freehand replaces the rest, as it greys out their buttons.
        modes = await put("freehand", True)
        assert modes["code"]["locked"] and modes["strength"]["locked"]
        assert app.query_one("#plan-toggle", Button).disabled
        assert "Freehand is on" in await put("approval", "plan")
        assert not app.session_state.plan_mode_enabled
        assert (await put("freehand", False))["freehand"]["value"] is False

        # A session tab has only what its own process reads; the main session's modes
        # still reach the main session while that tab is on screen.
        pane = await _add_pane(app)
        pane.state["session_state"] = type(app.session_state)()
        bridge._feed_for("child-1", "child")
        assert set(await read("child-1")) == {"lite", "strength", "code", "freehand"}
        assert isinstance(await put("approval", "plan", "child-1"), str)
        main = app.session_state
        await app._switch_to(pane)
        assert (await put("approval", "plan"))["approval"]["value"] == "plan"
        assert main.plan_mode_enabled is True and app._active_pane is app._root_pane


async def test_a_refused_mode_says_why(monkeypatch):
    from novacode_cli.agents import serena_mode

    monkeypatch.setattr(serena_mode, "serena_mcp_ready", lambda: (False, "Serena is not set up."))
    app = _app()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        answer, error = await rpc(_bridge(app), "set_mode", {"id": "serena", "value": True})
        assert error and answer == "Serena is not set up."


async def test_modes_survive_a_bridge_restart_and_need_a_terminal():
    answer, error = await rpc(_bridge(None), "read_modes", {})
    assert error and "no modes" in answer
    before, after = _bridge(object()), _bridge(None)
    after.adopt(before)
    assert after.app is before.app
