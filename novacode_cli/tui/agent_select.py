"""Agent Mode selection as a neon-terminal character select.

The composer's agent button opens this instead of a plain list. Six cards
(Nova, Serena, Ralph / Nora, Bambi, Team) with portraits from
``assets/crew``, and a details panel for the highlighted agent. Arrows move,
Enter chooses, Esc goes back; a click highlights and a second click chooses.

Portraits are drawn as real images where the terminal speaks a graphics
protocol (the same probe as Nova's avatar), and as colour half-blocks elsewhere.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Static

from novacode_cli.agents.profiles import AGENT_COLORS, AGENT_SUMMARIES

if TYPE_CHECKING:
    from textual import events
    from textual.app import ComposeResult

CREW = Path(__file__).resolve().parent.parent / "assets" / "crew"
ORDER: tuple[str, ...] = ("nova", "serena", "ralph", "nora", "bambi", "team")
COLUMNS = 3

GREEN, AMBER, DIM, TEXT = "#39e58c", "#f5b740", "#4d6b62", "#cfe8dc"

#: What each agent says about itself (the crew section of the landing page).
QUOTES = {
    "nova": "Spec understood. Executing.",
    "serena": "Stay in scope. Cut once.",
    "ralph": "Failed? Cool. Running iteration 14.",
    "nora": "Let me pull up a browser and check.",
    "bambi": "I'm already awake. Show me the cursed logs.",
    "team": "Nova leads; the crew splits the work.",
}


def role(profile: str) -> str:
    """The agent's discipline, as the pickers have always named it."""
    return "Nova + crew" if profile == "team" else AGENT_SUMMARIES[profile].split(" · ", 1)[0]


def line(text: str, style: str) -> Text:
    """One line that ends in an ellipsis rather than wrapping."""
    return Text(text, style=style, no_wrap=True, overflow="ellipsis")


def name_color(profile: str) -> str:
    return AGENT_COLORS.get(profile) or GREEN


def status_chip(active: bool) -> Text:
    return Text.assemble(
        ("■ ", GREEN if active else AMBER),
        ("ACTIVE" if active else "AVAILABLE", f"bold {GREEN if active else AMBER}"),
    )


@cache
def _portrait(profile: str) -> Any:  # noqa: ANN401 -- a PIL image, imported lazily.
    from PIL import Image

    with Image.open(CREW / f"{profile}.jpg") as image:
        return image.convert("RGB")


@cache
def half_blocks(profile: str, columns: int, rows: int) -> Text:
    """The portrait in colour half-blocks: two pixels per cell, for any terminal."""
    from PIL import Image, ImageOps
    from rich.color import Color
    from rich.style import Style

    # A half-block pixel is about square, so crop to the box rather than stretch.
    image = ImageOps.fit(
        _portrait(profile), (columns, rows * 2), Image.LANCZOS, centering=(0.5, 0.2)
    )
    pixels = image.load()
    out = Text()
    for y in range(rows):
        for x in range(columns):
            top, bottom = pixels[x, y * 2], pixels[x, y * 2 + 1]
            out.append(
                "▀", style=Style(color=Color.from_rgb(*top), bgcolor=Color.from_rgb(*bottom))
            )
        if y < rows - 1:
            out.append("\n")
    return out


def graphics_image() -> Any:  # noqa: ANN401 -- textual-image's widget class, or None.
    """textual-image's own ``Image`` where the terminal shows real pixels (Sixel or Kitty).

    The terminal was probed at launch (``avatar.native_image_type``, before
    Textual owned stdin); this only asks what it found.
    """
    from novacode_cli.tui.avatar import native_image_type

    if native_image_type() is None:
        return None
    from textual_image.widget import Image

    return Image


@cache
def fitted(profile: str, columns: int, rows: int) -> Any:  # noqa: ANN401 -- a PIL image.
    """The portrait cropped to a box of ``columns`` x ``rows`` cells (a cell is ~1:2)."""
    from PIL import Image, ImageOps

    return ImageOps.fit(
        _portrait(profile), (columns * 20, rows * 40), Image.LANCZOS, centering=(0.5, 0.2)
    )


class Portrait(Widget):
    """A crew portrait at the widget's size: high definition where the terminal can."""

    DEFAULT_CSS = """
    Portrait { width: 16; height: 9; }
    Portrait > * { width: 100%; height: 100%; }
    """

    def __init__(self, profile: str, **kwargs: Any) -> None:  # noqa: ANN401
        """Show ``profile``'s portrait."""
        super().__init__(**kwargs)
        self.profile = profile
        self._shown: tuple[str, int, int] | None = None

    def on_resize(self) -> None:
        """Redraw for the new box."""
        self._draw()

    def show(self, profile: str) -> None:
        """Switch to another agent's portrait."""
        self.profile = profile
        self._draw()

    def _draw(self) -> None:
        columns, rows = self.size.width, self.size.height
        if columns < 2 or rows < 2 or self._shown == (self.profile, columns, rows):
            return
        self._shown = (self.profile, columns, rows)
        image_type = graphics_image()
        self.remove_children()
        if image_type is not None:
            self.mount(image_type(fitted(self.profile, columns, rows)))
        else:
            self.mount(_HalfBlocks(self.profile))


class _HalfBlocks(Static):
    DEFAULT_CSS = "_HalfBlocks { width: 100%; height: 100%; }"

    def __init__(self, profile: str) -> None:
        super().__init__()
        self.profile = profile

    def render(self) -> Text:
        return half_blocks(self.profile, max(1, self.size.width), max(1, self.size.height))


class AgentCard(Vertical):
    """One agent: number, portrait, name, role and status."""

    def __init__(self, index: int, profile: str, *, active: bool) -> None:
        """Card ``index`` (0-based) for ``profile``."""
        super().__init__(id=f"agent-card-{profile}", classes="agent-card")
        self.index, self.profile, self.active = index, profile, active

    def compose(self) -> ComposeResult:
        """[0N] over a portrait beside the agent's details."""
        yield Static(Text(f"[{self.index + 1:02}]", style=DIM), classes="card-number")
        yield Portrait(self.profile, classes="card-portrait")
        yield Static(self._title(selected=False), classes="card-name")

    def _title(self, *, selected: bool) -> Text:
        """``> NOVA  // Integrator  ■`` under the portrait."""
        title = line(("> " if selected else "") + self.profile.upper(), f"bold {name_color(self.profile)}")
        title.append(f"  // {role(self.profile)}  ", style=AMBER)
        title.append("■", style=GREEN if self.active else AMBER)
        return title

    def mark(self, *, selected: bool) -> None:
        """Light the card up as the highlighted one."""
        self.set_class(selected, "selected")
        self.query_one(".card-name", Static).update(self._title(selected=selected))

    def on_click(self, event: events.Click) -> None:
        """First click highlights; a click on the highlighted card chooses it."""
        event.stop()
        screen = self.screen
        if isinstance(screen, AgentSelectScreen):
            if screen.selected == self.index:
                screen.action_choose()
            else:
                screen.select(self.index)


class AgentSelectScreen(ModalScreen[str | None]):
    """Choose the speaking agent, character-select style. Returns the profile or None."""

    DEFAULT_CSS = f"""
    AgentSelectScreen {{ align: center middle; background: #000000 60%; }}
    AgentSelectScreen #select-frame {{
        width: 96%; max-width: 168; height: 94%; max-height: 46;
        background: #070d0c; border: round {DIM}; padding: 0 1;
    }}
    AgentSelectScreen #select-topbar {{ height: 1; color: {TEXT}; }}
    AgentSelectScreen #select-title {{
        height: 3; padding: 1 0 0 0; border-bottom: solid {GREEN} 60%;
    }}
    AgentSelectScreen #select-main {{ height: 1fr; margin-top: 1; }}
    AgentSelectScreen #agent-grid {{
        grid-size: {COLUMNS} 2; grid-gutter: 1 1; width: 1fr; height: 1fr;
    }}
    AgentSelectScreen .agent-card {{
        border: round {DIM}; background: #0b1513; padding: 0 1; height: 100%;
    }}
    AgentSelectScreen .agent-card:hover {{ border: round {GREEN} 50%; }}
    AgentSelectScreen .agent-card.selected {{ border: double {GREEN}; background: #0d1d18; }}
    AgentSelectScreen .card-number {{ height: 1; }}
    AgentSelectScreen .card-portrait {{ width: 100%; height: 1fr; min-height: 4; }}
    AgentSelectScreen .card-name {{
        height: 1; text-wrap: nowrap; text-overflow: ellipsis; text-align: center;
    }}
    AgentSelectScreen #select-details {{
        width: 44; margin-left: 1; border: round {AMBER}; background: #0b1513; padding: 0 1;
    }}
    AgentSelectScreen #details-heading {{ height: 2; color: {AMBER}; }}
    AgentSelectScreen #details-portrait {{ width: 100%; height: 1fr; min-height: 10; }}
    AgentSelectScreen #details-identity {{ height: auto; margin-top: 1; }}
    AgentSelectScreen #details-about {{ height: auto; margin-top: 1; color: {TEXT}; }}
    AgentSelectScreen #select-footer {{
        height: 2; border-top: solid {GREEN} 40%; color: {TEXT};
    }}
    AgentSelectScreen.narrow #select-details {{ display: none; }}
    AgentSelectScreen.tiny .card-portrait {{ display: none; }}
    """
    BINDINGS = [
        Binding("left", "move(-1)", "Left", show=False),
        Binding("right", "move(1)", "Right", show=False),
        Binding("up", f"move(-{COLUMNS})", "Up", show=False),
        Binding("down", f"move({COLUMNS})", "Down", show=False),
        Binding("home", "jump(0)", "First", show=False),
        Binding("end", f"jump({len(ORDER) - 1})", "Last", show=False),
        Binding("enter", "choose", "Select", show=False),
        Binding("escape", "back", "Back", show=False),
    ]

    def __init__(self, current: str = "nova", *, version: str = "") -> None:
        """Open with ``current`` highlighted and marked active."""
        super().__init__()
        self.current = current if current in ORDER else "nova"
        self.selected = ORDER.index(self.current)
        self.version = version

    def compose(self) -> ComposeResult:
        """Console header, the grid and the details panel, the key legend."""
        with Vertical(id="select-frame"):
            top = Text()
            top.append("● ", style="#ff5f57")
            top.append("● ", style="#febc2e")
            top.append("●  ", style="#28c840")
            top.append(f"NOVA CONSOLE {self.version}".rstrip(), style=TEXT)
            top.append(f"   // AGENT ROSTER [ {len(ORDER)} ]", style=DIM)
            yield Static(top, id="select-topbar")
            title = Text("> AGENT SELECT", style=f"bold {GREEN}")
            title.append("  │  ", style=DIM)
            title.append("Use arrow keys to choose an agent", style=TEXT)
            title.append("   ////", style=f"bold {GREEN}")
            yield Static(title, id="select-title")
            with Horizontal(id="select-main"):
                with Grid(id="agent-grid"):
                    for index, profile in enumerate(ORDER):
                        yield AgentCard(index, profile, active=profile == self.current)
                with Vertical(id="select-details"):
                    yield Static(Text("// AGENT DETAILS", style=f"bold {AMBER}"), id="details-heading")
                    yield Portrait(self.current, id="details-portrait")
                    yield Static(id="details-identity")
                    yield Static(id="details-about")
            legend = Text()
            for key, label in (("[↑↓←→]", " Navigate   "), ("[Enter]", " Select   "), ("[Esc]", " Back")):
                legend.append(key, style=f"bold {GREEN}")
                legend.append(label, style=TEXT)
            legend.append(f"     ║  {len(ORDER)} AGENTS  │  ACTIVE: ", style=DIM)
            legend.append(self.current.upper(), style=f"bold {GREEN}")
            legend.append("  │  SYSTEM: ", style=DIM)
            legend.append("READY", style=f"bold {GREEN}")
            yield Static(legend, id="select-footer")

    def on_mount(self) -> None:
        """Highlight the active agent."""
        self.select(self.selected)

    def on_resize(self, event: events.Resize) -> None:
        """Drop the details panel, then the portraits, as the terminal narrows."""
        self.set_class(event.size.width < 120, "narrow")
        self.set_class(event.size.width < 80 or event.size.height < 30, "tiny")

    def select(self, index: int) -> None:
        """Highlight card ``index`` and describe it in the details panel."""
        self.selected = index % len(ORDER)
        profile = ORDER[self.selected]
        for card in self.query(AgentCard):
            card.mark(selected=card.index == self.selected)
        name = "TEAM" if profile == "team" else profile.upper()
        identity = Text(name, style=f"bold {name_color(profile)}")
        identity.append(f"  // {role(profile)}\n", style=AMBER)
        identity.append_text(status_chip(profile == self.current))
        self.query_one("#details-identity", Static).update(identity)
        summary = AGENT_SUMMARIES[profile].split(" · ", 1)[1]
        about = Text(summary[:1].upper() + summary[1:] + ".\n\n", style=TEXT)
        about.append(f"“{QUOTES[profile]}”", style=f"italic {AMBER}")
        self.query_one("#details-about", Static).update(about)
        self.query_one("#details-portrait", Portrait).show(profile)

    def action_move(self, step: int) -> None:
        """Arrow keys: across a row, or a whole row up or down."""
        target = self.selected + step
        if 0 <= target < len(ORDER):
            self.select(target)

    def action_jump(self, index: int) -> None:
        """Home and End."""
        self.select(index)

    def action_choose(self) -> None:
        """Enter: use the highlighted agent."""
        self.dismiss(ORDER[self.selected])

    def action_back(self) -> None:
        """Esc: keep the current agent."""
        self.dismiss(None)
