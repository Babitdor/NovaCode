"""Pixel-scene homes: a greeting over a small block-art scene that Nova stands in.

Each scene is plain data (sprites, their positions and palette roles), drawn on
one fixed canvas so every scene shares the same size rules. Motion swaps glyphs
in place (:func:`pixel_frame`), so a frame keeps the base art's spans and size.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.text import Text

if TYPE_CHECKING:
    from novacode_cli.tui.home import HomeIdentity, HomePresentation
    from novacode_cli.tui.palette import FooterPalette

SCENE_WIDTH = 58
SCENE_HEIGHT = 9
#: Below this terminal height a scene crowds out the composer; the greeting stays.
SCENE_MIN_TERMINAL_HEIGHT = 30
#: The header's side padding plus the scrollbar it shows when content overflows.
HEADER_CHROME = 8
#: Greeting and rule: motion starts below them, so a version's "v" never flaps.
_HEADER_LINES = 2

_Sprite = tuple[tuple[str, ...], int, int, str]  # rows, x, y, palette role


@dataclass(frozen=True)
class PixelScene:
    """One home: its greeting, the rule under it, its prompt hint and its art."""

    greeting: str
    rule: str
    tip: str
    sprites: tuple[_Sprite, ...]


def _dots(glyph: str, role: str, *points: tuple[int, int]) -> tuple[_Sprite, ...]:
    return tuple(((glyph,), x, y, role) for x, y in points)


_MASCOT = ("   ▄█▄   ", "▄▄█ █ █▄▄", " ▀█████▀ ", " ▄█▀ ▀█▄ ")
_TREE = ("   ▄   ", "  ▄█▄  ", " ▄███▄ ", "▄█████▄")
_SMALL_TREE = (" ▄ ", "▄█▄", "███")
_FULL = SCENE_WIDTH

SCENES: dict[str, PixelScene] = {
    "nightfall": PixelScene(
        "Welcome to Nova Code",
        "┄",
        "Describe a task below, or type / to see everything Nova can do.",
        (
            *_dots(
                "*", "text", (3, 0), (24, 1), (51, 6), (19, 4), (1, 5), (37, 7), (33, 2), (56, 3)
            ),
            (("     ░░░░░     ", "  ░░░░░░░░░░   ", "░░░░░░░░░░░░░░░"), 4, 1, "faint"),
            (("   ░░░░   ", "░░░░░░░░░░"), 27, 5, "faint"),
            ((" ▄██▄  ", "   ▀██▄", "    ███", "   ▄██▀", " ▀██▀  "), 43, 0, "bold text"),
            (("┄" * _FULL,), 0, 8, "faint"),
            (_MASCOT, 7, 5, "bold accent"),
        ),
    ),
    "meadow": PixelScene(
        "Good day from Nova Code",
        "",
        "What should we grow today? Describe it below, or type / for commands.",
        (
            (("   ░░░░   ", "░░░░░░░░░░"), 4, 0, "faint"),
            *_dots("v", "muted", (21, 1), (24, 0), (27, 2), (34, 1)),
            ((" \\ │ / ", "", "─     ─", "", " / │ \\ "), 45, 0, "warning"),
            (("  ▄█▄  ", " █████ ", "  ▀█▀  "), 45, 1, "bold warning"),
            (
                (
                    "                  ▄▄▄▄▄▄▄                   ▄▄▄▄▄▄       ",
                    "  ▄▄▄▄▄▄▄▄▄▄▄▄████████████▄▄▄▄       ▄▄▄██████████▄▄▄▄  ",
                    "█" * _FULL,
                ),
                0,
                6,
                "success",
            ),
            *_dots("╻", "success", (32, 7), (35, 7)),
            *_dots("*", "error", (32, 6), (35, 6)),
            (_MASCOT, 6, 4, "bold accent"),
        ),
    ),
    "harbor": PixelScene(
        "Ahoy from Nova Code",
        "",
        "Chart a course below, or type / for commands.",
        (
            (("   ░░░░░   ", "░░░░░░░░░░░"), 27, 0, "faint"),
            *_dots("v", "muted", (4, 1), (7, 0), (40, 2)),
            (("   ▄▄▄▄▄   ", " ▄███████▄ "), 28, 4, "error"),
            ((" ▄█▄ ",), 48, 0, "bold warning"),
            ((" ███ ", "", " ███ "), 48, 1, "error"),
            (("", " ███ ", "", " ███ "), 48, 1, "text"),
            (("▄███▄",), 48, 5, "faint"),
            (("█▖", "██▖", "███▖", "████▖"), 21, 0, "warning"),
            (_MASCOT, 11, 1, "bold accent"),
            (("█▄▄▄▄▄▄▄▄▄▄▄▄▄▄█", " ▀████████████▀ "), 9, 4, "text"),
            (
                (
                    " ~~   ~≈~   ~~~  ≈~   ~~   ~≈~   ~~ ~   ≈~~   ~~   ~≈  ~ ",
                    "~≈~~≈~ ~~≈~~ ~≈~~ ≈~~~ ~≈~ ~~≈~ ~~ ~≈~~ ~≈~ ~~≈~ ~≈~~ ~≈",
                    "≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~≈≈~",
                ),
                0,
                6,
                "primary",
            ),
        ),
    ),
    "snowfall": PixelScene(
        "Warm up with Nova Code",
        "",
        "Settle in and describe a task, or type / for commands.",
        (
            *_dots(
                "·",
                "",
                (3, 0),
                (11, 1),
                (19, 0),
                (45, 1),
                (52, 0),
                (56, 2),
                (8, 3),
                (22, 2),
                (49, 4),
                (42, 5),
                (14, 6),
                (55, 6),
            ),
            (("°", " °"), 38, 0, "muted"),
            (("▐█",), 37, 2, "faint"),
            (
                ("     ▄▄▄▄▄▄▄▄     ", "  ▄████████████▄  ", "▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀"),
                24,
                2,
                "error",
            ),
            (("  ██████████████  ",) * 3, 24, 5, "muted"),
            (("███", "███"), 28, 5, "bold warning"),
            (("██", "██"), 35, 6, "primary"),
            (_TREE, 1, 3, "success"),
            (("   █   ",), 1, 7, "faint"),
            (_TREE, 45, 3, "success"),
            (("   █   ",), 45, 7, "faint"),
            (_SMALL_TREE, 54, 5, "success"),
            (("▄" * _FULL,), 0, 8, "text"),
            (_MASCOT, 13, 4, "bold accent"),
        ),
    ),
    "orbit": PixelScene(
        "Nova Code, ready for launch",
        "",
        "Give Nova a mission below, or type / for commands.",
        (
            *_dots("*", "text", (2, 0), (20, 2), (30, 0), (55, 1), (44, 6), (55, 6), (40, 8)),
            *_dots("·", "muted", (16, 5), (34, 7), (24, 0)),
            (
                (
                    "     ▄▄▄▄▄▄▄▄     ",
                    "   ▄████████████▄   ",
                    "  ████████████████  ",
                    "   ▀████████████▀   ",
                    "     ▀▀▀▀▀▀▀▀     ",
                ),
                36,
                0,
                "primary",
            ),
            (("════", "", "", "", ""), 33, 2, "warning"),
            (("════",), 54, 2, "warning"),
            (("  ▄  ", " ▄█▄ "), 8, 0, "error"),
            ((" ███ ", " ███ ", " ███ "), 8, 2, "text"),
            (("█",), 10, 3, "primary"),
            (("▄███▄",), 8, 5, "error"),
            (("  ▒  ", "  ░  "), 8, 6, "warning"),
            (("▄█▄", "▀█▀"), 17, 1, "faint"),
            (_MASCOT, 24, 4, "bold accent"),
            (("▀▀█████████▀▀",), 22, 8, "faint"),
        ),
    ),
}


def _role(palette: FooterPalette, role: str) -> str:
    if not role:
        return ""
    bold, _, name = role.rpartition(" ")
    colour = getattr(palette, name)
    return f"{bold} {colour}" if bold else colour


def scene_art(scene: PixelScene, palette: FooterPalette) -> Text:
    """Draw a scene's sprites in order onto the fixed canvas."""
    grid = [[(" ", "")] * SCENE_WIDTH for _ in range(SCENE_HEIGHT)]
    for rows, x, y, role in scene.sprites:
        style = _role(palette, role)
        for dy, row in enumerate(rows):
            for dx, char in enumerate(row):
                if char != " " and 0 <= y + dy < SCENE_HEIGHT and 0 <= x + dx < SCENE_WIDTH:
                    grid[y + dy][x + dx] = (char, style)
    art = Text(no_wrap=True)
    for index, row in enumerate(grid):
        for char, style in row:
            art.append(char, style=style)
        if index < SCENE_HEIGHT - 1:
            art.append("\n")
    return art


def pixel_home(
    style: str,
    width: int,
    height: int | None,
    identity: HomeIdentity,
    palette: FooterPalette,
) -> HomePresentation:
    """A pixel home: the scene when the terminal has room, else just the greeting."""
    from novacode_cli.tui.home import HomePresentation, home_metadata

    scene = SCENES[style]
    room = width - HEADER_CHROME
    art = Text(no_wrap=True, overflow="ellipsis")
    art.append(scene.greeting, style=f"bold {palette.accent}")
    art.append(f" v{identity.version}\n", style=palette.muted)
    art.append(scene.rule * max(0, min(room, SCENE_WIDTH)), style=palette.faint)
    if room >= SCENE_WIDTH and (height is None or height >= SCENE_MIN_TERMINAL_HEIGHT):
        art.append("\n")
        art.append_text(scene_art(scene, palette))
    details = Text(f"Working in {identity.workspace} with {identity.model}.", style=palette.text)
    return HomePresentation(
        art, details, Text(scene.tip, style=palette.muted), home_metadata(identity, palette)
    )


def _body_start(plain: str) -> int:
    start = 0
    for _ in range(_HEADER_LINES):
        start = plain.find("\n", start) + 1
        if start == 0:
            return len(plain)
    return start


def _snow(body: str, frame: int) -> str:
    """Flakes fall a row every half second and only through empty sky."""
    grid = [list(line) for line in body.split("\n")]
    flakes = [(r, c) for r, line in enumerate(grid) for c, ch in enumerate(line) if ch == "·"]
    for r, c in flakes:
        grid[r][c] = " "
    sky = max(1, len(grid) - 1)  # never into the ground row
    step = frame // 3
    for r, c in flakes:
        row = (r + step) % sky
        if c < len(grid[row]) and grid[row][c] == " ":
            grid[row][c] = "·"
    return "\n".join("".join(line) for line in grid)


def pixel_frame(style: str, plain: str, frame: int) -> str:
    """One frame of a pixel home, as plain text the same length as ``plain``."""
    start = _body_start(plain)
    head, body = plain[:start], plain[start:]
    if style == "snowfall":
        return head + _snow(body, frame)
    chars = list(body)
    for index, char in enumerate(chars):
        if char == "*" and style in {"nightfall", "orbit"}:
            chars[index] = "*+·*"[(index + frame) % 7 % 4]
        elif char == "v" and style in {"meadow", "harbor"}:
            chars[index] = "v" if (index + frame // 2) % 3 else "^"
        elif char in "\\│/─" and style == "meadow":
            chars[index] = char if (frame // 4) % 2 == 0 else "·"
        elif char in "~≈" and style == "harbor":
            chars[index] = "~≈≈~"[(index + frame // 2) % 4]
        elif char in "▒░" and style == "orbit":
            chars[index] = {"▒": "▓", "░": "▒"}[char] if frame % 2 else char
    return head + "".join(chars)
