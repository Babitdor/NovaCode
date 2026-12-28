"""Home dashboard panels and local, non-blocking system telemetry."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Static

from novacode_cli.tui.home_pixel import HEADER_CHROME
from novacode_cli.tui.home_scene import PORTRAIT_HOME_MIN_WIDTH
from novacode_cli.ui.home import HOME_STYLES, home_style

if TYPE_CHECKING:
    from textual import events
    from textual.app import ComposeResult
    from textual.binding import BindingType

    from novacode_cli.tui.palette import FooterPalette

_KIB = 1024
_WORDMARK_MIN_WIDTH = 50
_BANNER_DOUBLE_WIDTH = 100

# `home_style`/`HOME_STYLES` live in `novacode_cli.ui.home` so the socket client
# reads the same layout keys without importing Textual.
__all__ = ["HOME_STYLES", "home_style"]

# These layouts use the shared, lightweight home widgets and continue into chat.
CONVERSATION_STYLES = frozenset(key for _, key in HOME_STYLES) - {
    "dashboard",
    "classic",
    "centered",
}
STYLED_HOME_STYLES = (CONVERSATION_STYLES - {"signal"}) | {"centered"}
LAUNCHPAD_STYLES = CONVERSATION_STYLES - {
    "banner",
    "minimal",
    "signal",
    "nightfall",
    "meadow",
    "harbor",
    "snowfall",
    "orbit",
    "slash",
    "prism",
}


@dataclass(frozen=True)
class HomeIdentity:
    """Actual session facts displayed by the alternative home layouts."""

    version: str
    model: str
    provider: str
    workspace: str
    session_id: str
    context_percent: float | None


@dataclass(frozen=True)
class HomePresentation:
    """The themed text shared by the home layout widgets."""

    art: Text
    details: Text
    tip: Text
    metadata: Text


def home_metadata(identity: HomeIdentity, palette: FooterPalette) -> Text:
    """The composer's one-line session facts, shared by every styled home."""
    metadata = Text("Nova", style=palette.accent)
    metadata.append(f"  ·  {identity.provider}  ·  {identity.model}", style=palette.text)
    if identity.context_percent is not None:
        metadata.append(f"  ·  ctx {identity.context_percent:.0f}%", style=palette.muted)
    return metadata


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def _blend(start: str, end: str, amount: float) -> str:
    """A colour between two ``#rrggbb`` theme colours; the start one otherwise."""
    try:
        a = [int(start[i : i + 2], 16) for i in (1, 3, 5)]
        b = [int(end[i : i + 2], 16) for i in (1, 3, 5)]
    except (ValueError, IndexError):
        return start
    return "#" + "".join(f"{round(x + (y - x) * amount):02x}" for x, y in zip(a, b, strict=True))


def _slash(
    width: int, _height: int | None, identity: HomeIdentity, palette: FooterPalette
) -> HomePresentation:
    from novacode_cli.brand import WORDMARK_LINES

    # Nova's wordmark redrawn in strokes and sheared into italics; its
    # shadow row is all box glyphs, so it drops out.
    rows = [line for line in WORDMARK_LINES if "█" in line]
    if width - HEADER_CHROME >= len(WORDMARK_LINES[0]) + len(rows):
        mark = "\n".join(
            " " * (len(rows) - 1 - index) + "".join("/" if c == "█" else " " for c in line)
            for index, line in enumerate(rows)
        )
    else:
        mark = "// NOVA"
    art = Text(mark, style=f"bold {palette.accent}", no_wrap=True)
    art.append(f"\n\nv{identity.version}", style=palette.muted)
    details = Text()
    for key, label in (
        ("/", "available commands"),
        ("@", "attach a file or a folder"),
        ("!", "run a shell command"),
        ("/help", "show help"),
    ):
        details.append(key, style=f"bold {palette.accent}")
        details.append(f" {label}\n", style=palette.muted)
    details.rstrip()
    tip = Text("Welcome to Nova Code!\n", style=f"bold {palette.text}")
    tip.append("What are we building today?", style=palette.text)
    return HomePresentation(art, details, tip, home_metadata(identity, palette))


def _prism(
    width: int, _height: int | None, identity: HomeIdentity, palette: FooterPalette
) -> HomePresentation:
    from novacode_cli.brand import WORDMARK_LINES, WORDMARK_WIDTH

    room = width - HEADER_CHROME
    tip = Text("Tips: Type / for commands, @ to attach a file, ! to run a shell command.")
    tip.stylize(palette.muted)
    if room < WORDMARK_WIDTH:
        art = Text("◆ NOVA", style=f"bold {palette.accent}")
        art.append(f"  v{identity.version}  ·  {identity.model}", style=palette.muted)
        return HomePresentation(art, Text(), tip, home_metadata(identity, palette))
    end = palette.primary if palette.primary != palette.accent else palette.success
    colours = [_blend(palette.accent, end, i / (WORDMARK_WIDTH - 1)) for i in range(WORDMARK_WIDTH)]
    beside = room >= WORDMARK_WIDTH + 2 + 28  # a card of at least 24 columns
    inner = min(44, room - WORDMARK_WIDTH - 6) if beside else min(44, room - 4)
    card = [
        [
            (">_ ", f"bold {palette.accent}"),
            ("Nova Code", f"bold {palette.text}"),
            (f" (v{identity.version})", palette.muted),
        ],
        [],
        [(_clip(f"{identity.provider} | {identity.model}", inner), palette.muted)],
        [(_clip(identity.workspace, inner), palette.muted)],
    ]
    box: list[list[tuple[str, str]]] = [[("╭" + "─" * (inner + 2) + "╮", palette.faint)]]
    for parts in card:
        used = sum(len(part) for part, _ in parts)
        line = [("│ ", palette.faint), *parts, (" " * max(0, inner - used) + " │", palette.faint)]
        box.append(line)
    box.append([("╰" + "─" * (inner + 2) + "╯", palette.faint)])
    art = Text(no_wrap=True, overflow="ellipsis")
    for index, line in enumerate(WORDMARK_LINES):
        for column, char in enumerate(line):
            art.append(char, style=f"bold {colours[column]}")
        if beside:
            art.append("  ")
            for part, style in box[index]:
                art.append(part, style=style)
        art.append("\n")
    if not beside:
        for line in box:
            for part, style in line:
                art.append(part, style=style)
            art.append("\n")
    art.rstrip()
    return HomePresentation(art, Text(), tip, home_metadata(identity, palette))


_SCENE_HOMES = {"slash": _slash, "prism": _prism}


def home_presentation(
    style: str,
    width: int,
    identity: HomeIdentity,
    palette: FooterPalette,
    height: int | None = None,
) -> HomePresentation:
    """Apply Nova's branding to each layout without inventing session metrics."""
    from novacode_cli.tui.home_pixel import SCENES, pixel_home

    if style in SCENES:
        return pixel_home(style, width, height, identity, palette)
    if style in _SCENE_HOMES:
        return _SCENE_HOMES[style](width, height, identity, palette)
    from novacode_cli.brand import WORDMARK_LINES, compact_mark, lockup, portrait, wordmark

    logo = wordmark() if width >= _WORDMARK_MIN_WIDTH else compact_mark()
    details = f"Nova Code  v{identity.version}"
    if style == "banner" and width >= _BANNER_DOUBLE_WIDTH:
        logo = "\n".join("".join(char * 2 for char in line) for line in WORDMARK_LINES)
    art = Text(logo, style=f"bold {palette.text if style == 'centered' else palette.accent}")
    if style == "minimal":
        facts = [details, f"model  {identity.model}", f"cwd    {identity.workspace}"]
        art = Text(no_wrap=True, overflow="ellipsis")
        for index, line in enumerate(WORDMARK_LINES):
            art.append(line[:10] + "   ", style=palette.text)
            art.append((facts[index] if index < len(facts) else "") + "\n", style=palette.muted)
        details = (
            f"Started session {identity.session_id[:12]}" if identity.session_id else "New session"
        )
    introductions = {
        "terminal": ("> NOVA CODE", "A workspace, a prompt, and room to think."),
        "workbench": ("NOVA / WORKBENCH", "Inspect the project. Build the next change."),
        "notebook": ("Nova / working notes", "Start with a question. Keep the reasoning readable."),
        "outline": ("[ NOVA CODE ]", "Plain frames. Clear boundaries. Your next task."),
        "focus": ("Nova", "One conversation. One next step."),
        "studio": ("NOVA STUDIO", "Make something worth shipping."),
        "ledger": ("NOVA  /  SESSION LEDGER", "Describe a task to open the first entry."),
        "blueprint": ("NOVA :: BLUEPRINT", "Turn a specification into a working change."),
    }
    if style in introductions:
        title = introductions[style][0]
        art = Text(title, style=f"bold {palette.accent}")
        details = f"v{identity.version}  /  {identity.model}\n{identity.workspace}"
        if width >= _WORDMARK_MIN_WIDTH:
            drawings = {
                "terminal": "$ nova\n  Your next change starts here.",
                "workbench": "\n".join(portrait()),
                "notebook": (
                    "Nova / field notes\n────────────────────────────\n"
                    "A fresh page for the next idea."
                ),
                "outline": "+  N O V A  +\n\n[ explore ]   [ build ]   [ refine ]",
                "focus": wordmark(),
                "studio": "\n".join(lockup())
                if width >= PORTRAIT_HOME_MIN_WIDTH
                else "\n".join(portrait()),
                "ledger": "NOVA / SESSION LEDGER\n────────────────────────────────",
                "blueprint": (
                    "     NOVA :: BLUEPRINT\n─────┼──────────────────────────\n"
                    "     ├── SPEC → BUILD → VERIFY\n     └── Your workspace, in focus."
                ),
            }
            art = Text(drawings[style], style=f"bold {palette.accent}")
        if style == "ledger":
            details = (
                f"MODEL      {identity.model}\n"
                f"WORKSPACE  {identity.workspace}\n"
                f"SESSION    {identity.session_id[:12] or 'New session'}"
            )
    tip = "Explore this project: /onboard"
    return HomePresentation(
        art,
        Text(details, style=palette.muted),
        Text(tip, style=palette.muted),
        home_metadata(identity, palette),
    )


@dataclass(frozen=True)
class SystemSnapshot:
    """A single sample of host resource usage and network throughput."""

    cpu: float
    memory: float
    received_per_second: float | None
    sent_per_second: float | None


class SystemSampler:
    """Read local counters; the first sample establishes the network baseline."""

    def __init__(self) -> None:
        """Start without a prior network-counter sample."""
        self._previous: tuple[float, int, int] | None = None

    def sample(self) -> SystemSnapshot | None:
        """Return current usage, or no data if host counters are unavailable."""
        try:
            import psutil

            cpu = psutil.cpu_percent(interval=None)
            memory = psutil.virtual_memory().percent
            counters = psutil.net_io_counters()
            now = time.monotonic()
            current = (now, counters.bytes_recv, counters.bytes_sent)
            previous = self._previous
            self._previous = current
            if previous is None or now <= previous[0]:
                return SystemSnapshot(cpu, memory, None, None)
            elapsed = now - previous[0]
            received = max(0, current[1] - previous[1]) / elapsed
            sent = max(0, current[2] - previous[2]) / elapsed
            return SystemSnapshot(cpu, memory, received, sent)
        except (ImportError, OSError, AttributeError):
            return None


def _rate(value: float | None) -> str:
    """Format bytes per second without implying a reading before the baseline."""
    if value is None:
        return "sampling"
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if value < _KIB or unit == "GB/s":
            return f"{value:.0f} {unit}" if unit == "B/s" else f"{value:.1f} {unit}"
        value /= _KIB
    return "0 B/s"


def _meter(label: str, percentage: float, accent: str, muted: str) -> Text:
    """Keep the value readable when a terminal or sensor reports an edge value."""
    value = max(0.0, min(100.0, percentage))
    filled = round(value / 10)
    line = Text(f"{label:<4} ")
    line.append("━" * filled, style=f"bold {accent}".strip())
    line.append("─" * (10 - filled), style=muted)
    line.append(f" {value:>3.0f}%")
    return line


def system_text(snapshot: SystemSnapshot | None, *, accent: str = "", muted: str = "dim") -> Text:
    """Render actual host readings, including both network directions."""
    body = Text()
    body.append("SYSTEM\n", style=f"bold {accent}" if accent else "bold")
    if snapshot is None:
        body.append("Host counters unavailable", style=muted)
        return body
    body.append_text(_meter("CPU", snapshot.cpu, accent, muted))
    body.append("\n")
    body.append_text(_meter("RAM", snapshot.memory, accent, muted))
    body.append("\n")
    body.append("\n↓ ", style=muted)
    # Padded to the longest rate so a new sample repaints without a relayout.
    body.append(f"{_rate(snapshot.received_per_second):<11}")
    body.append("   ↑ ", style=muted)
    body.append(f"{_rate(snapshot.sent_per_second):<11}")
    return body


class HomeNavItem(Static, can_focus=True):
    """A keyboard and mouse accessible, left-aligned sidebar tab."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("enter", "activate", "Open", show=False)]

    class Activated(Message):
        """A sidebar tab was selected."""

        def __init__(self, item: HomeNavItem) -> None:
            """Keep the selected item for the app's command router."""
            super().__init__()
            self.item = item

    def action_activate(self) -> None:
        """Open this tab through Nova's shared command path."""
        self.post_message(self.Activated(self))

    def on_click(self, event: events.Click) -> None:
        """Treat pointer activation the same as Enter."""
        self.action_activate()
        event.stop()


class HomeSidebar(VerticalScroll):
    """Navigation to existing Nova commands and the current workspace."""

    def compose(self) -> ComposeResult:
        """Build navigation links and workspace information."""
        yield Static("WORKSPACE", classes="home-card-title")
        for label, identifier in (
            (">  New conversation", "chat"),
            ("▣  Codebase", "codebase"),
            ("⌁  Run tests", "run"),
            ("⌘  Tools", "tools"),
            ("♧  Agents", "agents"),
            ("⬡  Artifacts", "artifacts"),
            ("≡  Settings", "settings"),
        ):
            yield HomeNavItem(label, id=f"home-nav-{identifier}", classes="home-nav")
        yield Static("PROJECT", classes="home-card-title home-section")
        yield Static("", id="home-workspace", classes="home-side-detail")
        yield Static("BRANCH", classes="home-card-title home-section")
        yield Static("", id="home-branch", classes="home-side-detail")
        yield Static(
            "New to this project? Try /onboard for a code map and guided tour.",
            classes="home-side-detail home-section",
        )


class HomeRightRail(VerticalScroll):
    """Live host and session facts shown beside the empty conversation."""

    def compose(self) -> ComposeResult:
        """Build the live system and session cards."""
        yield Static(system_text(None), id="home-system", classes="home-card")
        yield Static("", id="home-model", classes="home-card")
        yield Static("", id="home-tasks", classes="home-card")
        yield Static("", id="home-context", classes="home-card")


class HomeActions(Horizontal):
    """Quick prompts that put editable text into the main composer."""

    def compose(self) -> ComposeResult:
        """Build four editable task starters with a clear action and purpose."""
        for label, identifier in (
            ("[b]Explain[/b]\n[dim]Read the code[/dim]", "explain"),
            ("[b]Refactor[/b]\n[dim]Clean it up[/dim]", "refactor"),
            ("[b]Build[/b]\n[dim]New feature[/dim]", "build"),
            ("[b]Debug[/b]\n[dim]Fix a problem[/dim]", "debug"),
        ):
            prefix = "home-action" if self.id == "home-actions" else "home-style-action"
            yield Button(label, id=f"{prefix}-{identifier}", name=identifier, classes="home-action")

    def set_presentation(self, style: str) -> None:
        """Use compact command labels or descriptive task cards for each home."""
        labels = {
            "explain": ("Explain", "Read the code"),
            "refactor": ("Refactor", "Clean it up"),
            "build": ("Build", "New feature"),
            "debug": ("Debug", "Fix a problem"),
        }
        for button in self.query(Button):
            if button.name not in labels:
                continue
            title, description = labels[button.name]
            if style in {"workbench", "studio"}:
                button.label = f"[b]{title}[/b]\n[dim]{description}[/dim]"
            else:
                button.label = f"> {title}" if style == "terminal" else title
