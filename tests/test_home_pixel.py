"""Pixel-scene and wordmark homes: fixed size, room-aware, and motion that keeps the art."""

from __future__ import annotations

import pytest
from rich.cells import cell_len

from novacode_cli.tui.home import HomeIdentity, home_presentation
from novacode_cli.tui.home_pixel import SCENE_HEIGHT, SCENE_WIDTH, SCENES, pixel_frame, scene_art
from novacode_cli.tui.home_scene import ANIMATED_HOME_STYLES, scene_frame
from novacode_cli.tui.palette import palette_for
from novacode_cli.tui.widgets import NOVA_TOKYO_NIGHT

PALETTE = palette_for(NOVA_TOKYO_NIGHT)
IDENTITY = HomeIdentity(
    version="9.9.9",
    model="test-model",
    provider="openai",
    workspace="/work/a/rather/long/path/to/the/project",
    session_id="abc123",
    context_percent=None,
)


@pytest.mark.parametrize("style", sorted(SCENES))
def test_every_scene_fills_one_fixed_canvas(style: str) -> None:
    rows = scene_art(SCENES[style], PALETTE).plain.split("\n")
    assert len(rows) == SCENE_HEIGHT
    assert {cell_len(row) for row in rows} == {SCENE_WIDTH}


@pytest.mark.parametrize("style", sorted(SCENES))
def test_motion_keeps_the_art_in_place_and_leaves_the_greeting_alone(style: str) -> None:
    art = home_presentation(style, 120, IDENTITY, PALETTE, 40).art
    frames = {pixel_frame(style, art.plain, frame) for frame in range(24)}
    assert style in ANIMATED_HOME_STYLES
    assert len(frames) > 1  # it moves
    for frame in frames:
        assert len(frame) == len(art.plain)
        assert frame.split("\n")[:2] == art.plain.split("\n")[:2]
    assert scene_frame(style, art, PALETTE, 5).spans == art.spans


@pytest.mark.parametrize("style", sorted(SCENES))
def test_a_scene_needs_room_and_the_greeting_does_not(style: str) -> None:
    roomy = home_presentation(style, 120, IDENTITY, PALETTE, 40).art.plain
    for width, height in ((120, 24), (60, 40)):
        cramped = home_presentation(style, width, IDENTITY, PALETTE, height).art.plain
        assert cramped.count("\n") == 1
        assert cramped.startswith(SCENES[style].greeting)
    assert roomy.count("\n") == 1 + SCENE_HEIGHT


@pytest.mark.parametrize("style", ["slash", "prism"])
@pytest.mark.parametrize("width", [40, 55, 80, 140])
def test_wordmark_homes_fit_the_header(style: str, width: int) -> None:
    art = home_presentation(style, width, IDENTITY, PALETTE, 40).art
    # The header pads two cells a side and may show a scrollbar.
    assert max(cell_len(row) for row in art.plain.split("\n")) <= width - 6


def test_prism_keeps_its_session_card_beside_the_wordmark_at_80_columns() -> None:
    art = home_presentation("prism", 80, IDENTITY, PALETTE, 40).art.plain
    assert "Nova Code (v9.9.9)" in art.split("\n")[1]
    assert "openai | test-model" in art
