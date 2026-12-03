"""The Agent Mode character select: portraits, grid navigation, choosing and backing out."""

from __future__ import annotations

import pytest

from novacode_cli.agents.profiles import AGENT_COLORS
from novacode_cli.tui import agent_select
from novacode_cli.tui.agent_select import CREW, ORDER, AgentCard, AgentSelectScreen
from tests.test_tui_sessions import _app, isolated_session_config  # noqa: F401


def test_every_agent_has_a_bundled_portrait_and_a_quote():
    assert set(ORDER) == set(AGENT_COLORS)
    for profile in ORDER:
        assert (CREW / f"{profile}.jpg").is_file()
        assert agent_select.QUOTES[profile]


async def _open(size: tuple[int, int], current: str = "nova"):
    app = _app()
    results: list = []
    pilot_cm = app.run_test(size=size)
    pilot = await pilot_cm.__aenter__()
    app.push_screen(AgentSelectScreen(current), results.append)
    await pilot.pause()
    return app, pilot, pilot_cm, results


@pytest.mark.parametrize(
    ("keys", "chosen"),
    [
        ([], "nova"),
        (["right"], "serena"),
        (["down"], "nora"),
        (["down", "right", "right"], "team"),
        (["end", "left"], "bambi"),
        (["right", "home"], "nova"),
        (["left", "up"], "nova"),  # the grid's edges hold
    ],
)
async def test_arrows_move_across_the_grid_and_enter_chooses(keys, chosen):
    app, pilot, cm, results = await _open((160, 46))
    try:
        await pilot.press(*keys, "enter")
        await pilot.pause()
        assert results == [chosen]
    finally:
        await cm.__aexit__(None, None, None)


async def test_escape_keeps_the_current_agent():
    app, pilot, cm, results = await _open((160, 46), current="ralph")
    try:
        screen = app.screen
        assert screen.selected == ORDER.index("ralph"), "opens on the active agent"
        await pilot.press("escape")
        await pilot.pause()
        assert results == [None]
    finally:
        await cm.__aexit__(None, None, None)


async def test_a_click_highlights_and_a_second_click_chooses():
    app, pilot, cm, results = await _open((160, 46))
    try:
        await pilot.click("#agent-card-bambi")
        await pilot.pause()
        assert app.screen.selected == ORDER.index("bambi")
        assert app.screen.query_one("#agent-card-bambi", AgentCard).has_class("selected")
        assert results == []
        await pilot.click("#agent-card-bambi")
        await pilot.pause()
        assert results == ["bambi"]
    finally:
        await cm.__aexit__(None, None, None)


async def test_the_details_panel_follows_the_highlight_and_narrow_terminals_drop_it():
    app, pilot, cm, _ = await _open((160, 46))
    try:
        await pilot.press("right")
        await pilot.pause()
        details = str(app.screen.query_one("#details-about").render())
        assert "Stay in scope. Cut once." in details
        assert not app.screen.has_class("narrow")
    finally:
        await cm.__aexit__(None, None, None)
    app, pilot, cm, _ = await _open((100, 36))
    try:
        assert app.screen.has_class("narrow")
    finally:
        await cm.__aexit__(None, None, None)


async def test_the_team_portrait_is_a_grid_of_the_whole_crew():
    app, pilot, cm, _ = await _open((160, 46))
    try:
        await pilot.press("end")
        await pilot.pause()
        for where in ("#agent-card-team", "#details-portrait"):
            crew = app.screen.query(f"{where} CrewGrid Portrait")
            assert [p.profile for p in crew] == [p for p in ORDER if p != "team"]
    finally:
        await cm.__aexit__(None, None, None)


def test_without_terminal_graphics_portraits_fall_back_to_half_blocks(monkeypatch):
    monkeypatch.setattr(agent_select, "graphics_image", lambda: None)
    text = agent_select.half_blocks("bambi", 12, 6)
    assert text.plain.count("▀") == 12 * 6
    image = agent_select.fitted("nova", 16, 8)
    assert image.size == (16 * 20, 8 * 40), "cropped to the box, never stretched"
