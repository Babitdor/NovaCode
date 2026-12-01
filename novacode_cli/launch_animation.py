"""The first thing ``nova`` draws: comets orbiting the wordmark while the runtime loads.

Shown from the console entry point, before the heavy imports, so it may import
nothing but Rich. Every frame is a pure function of elapsed time; the boot
screen (``config.BootAnimation``) takes over once the agent is being built.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING

from rich.text import Text

if TYPE_CHECKING:
    from rich.console import Console, ConsoleOptions, RenderResult

WIDTH, HEIGHT = 33, 7
_CX, _CY = WIDTH // 2, HEIGHT // 2
_RX, _RY = 14.5, 2.7
_WORD = "N O V A"
_TRACK = "grey27"
#: A comet's head, then its fading tail, brightest first.
_COMET = [
    ("●", "bold bright_white"),
    ("•", "bright_magenta"),
    ("∙", "magenta"),
    ("·", "medium_purple4"),
    ("·", "grey35"),
]
_SPIN = "◐◓◑◒"
_SPEED = 2.2  # radians per second
_SHIMMER = 1.5  # letters within this distance of the sweep are lit


def _orbit_cell(angle: float) -> tuple[int, int]:
    return round(_CX + _RX * math.cos(angle)), round(_CY + _RY * math.sin(angle))


def frame(elapsed: float, label: str = "Preparing workspace") -> list[Text]:
    """The rows drawn ``elapsed`` seconds after launch."""
    grid: list[list[tuple[str, str]]] = [[(" ", "")] * WIDTH for _ in range(HEIGHT)]
    for step in range(48):  # the faint track
        x, y = _orbit_cell(step * math.tau / 48)
        grid[y][x] = ("·", _TRACK)

    word_left = _CX - len(_WORD) // 2
    sweep = (elapsed * 9) % (len(_WORD) + 10)  # a shimmer crossing the letters
    for i, char in enumerate(_WORD):
        if char != " ":
            lit = abs(i - sweep) < _SHIMMER
            grid[_CY][word_left + i] = (char, "bold bright_white" if lit else "bold cyan")

    for phase in (0.0, math.pi):  # two comets, opposite each other
        head = elapsed * _SPEED + phase
        for age, (char, style) in reversed(list(enumerate(_COMET))):
            angle = head - age * 0.23
            x, y = _orbit_cell(angle)
            behind = math.sin(angle) < 0 and y == _CY and word_left <= x < word_left + len(_WORD)
            if not behind:  # the far side of the orbit passes behind the word
                grid[y][x] = (char, style)

    rows = [Text.assemble(*grid_row) for grid_row in grid]
    caption = Text("  ")
    caption.append(_SPIN[int(elapsed * 8) % len(_SPIN)] + " ", style="bright_magenta")
    caption.append(label, style="grey62")
    caption.append(f"  {elapsed:4.1f}s", style="grey35")
    return [*rows, caption]


class LaunchOrbit:
    """A Rich renderable whose frame follows the clock, for ``rich.live.Live``."""

    def __init__(self, label: str = "Preparing workspace") -> None:
        """Start the clock now; each refresh draws the frame for the time since."""
        self.label = label
        self.started = time.monotonic()

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Draw the current frame."""
        yield from frame(time.monotonic() - self.started, self.label)
