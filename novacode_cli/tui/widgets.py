"""Widgets for the Nova TUI.

Extracted verbatim from :mod:`novacode_cli.tui.app` (which re-exports these
names for backward compatibility). This module must not import from app.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from rich.cells import cell_len
from rich.console import Group
from rich.markdown import CodeBlock, Markdown
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.message import Message
from textual.selection import Selection
from textual.strip import Strip
from textual.theme import Theme
from textual.widget import Widget
from textual.widgets import Input, Static, TextArea
from novacode_cli.tui.palette import themed

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from novacode_cli.session.adapters import HarnessMessage
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.scrollback import Scrollback

from novacode_cli.image_utils import ImageData

from novacode_cli.input_utils import (
    PASTE_MIN_CHARS,
    PASTE_MIN_NEWLINES,
    PasteTracker,
    format_paste_placeholder,
)


class _UncachedMarkdown:
    """Renders a Markdown through rich's own implementation (see CachedMarkdown)."""

    def __init__(self, markdown: Markdown) -> None:
        self._markdown = markdown

    def __rich_console__(self, console: Any, options: Any) -> Any:
        return Markdown.__rich_console__(self._markdown, console, options)


class _ThemedCodeBlock(CodeBlock):
    """A fenced block on the theme's surface instead of Monokai's own olive-black.

    Rich paints every block with its code theme's background, so each reply's
    code sat in the same dark box on every theme, a black slab on light ones.
    The background comes from ``nova.code_surface``, which only the active
    theme's markdown styles define (:func:`~novacode_cli.tui.palette.markdown_styles`);
    the token colours come from a light or dark style to match it, as the diff
    preview does. Without a Nova theme the block renders exactly as Rich's.
    """

    def __rich_console__(self, console: Any, options: Any) -> Any:
        background = console.get_style("nova.code_surface", default="").bgcolor
        if background is None:
            yield from super().__rich_console__(console, options)
            return
        red, green, blue = background.get_truecolor()
        dark = 0.299 * red + 0.587 * green + 0.114 * blue < 128
        yield Syntax(
            str(self.text).rstrip(),
            self.lexer_name,
            theme="monokai" if dark else "default",
            word_wrap=True,
            padding=1,
            background_color=background.name,
        )


class CachedMarkdown(Markdown):
    """A ``rich`` Markdown that renders once per width and theme.

    Textual renders a Static's content to *measure* its height and then again to
    *paint* it, and repaints it whenever a neighbour mounts or the layout moves.
    For Markdown each of those is a full parse-highlight-wrap: measured on six
    long answers, 2.1 s went on height measurement (352 ms each) and 1.6 s on
    fifteen paints (104 ms each) — over half a second of the UI loop per answer,
    for output that is identical every time at a given width.

    The segments are kept for the last width only: a resize re-renders, as it
    must, and an old width is never asked for again.
    """

    elements: ClassVar[dict[str, Any]] = {
        **Markdown.elements,
        "fence": _ThemedCodeBlock,
        "code_block": _ThemedCodeBlock,
    }
    _cache_key: Any = None
    _cache_segments: list | None = None
    _style_names = tuple(
        "markdown." + name
        for name in (
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "h7",
            "code",
            "code_block",
            "block_quote",
            "item.bullet",
            "item.number",
            "list",
            "link",
            "link_url",
            "table.border",
            "table.header",
            "kbd",
        )
    ) + ("nova.code_surface",)

    def __rich_console__(self, console: Any, options: Any) -> Any:
        # Rich segments contain resolved colours. Reuse them only while those
        # styles still match, including when a restored reply changes theme.
        styles = tuple(console.get_style(name, default="") for name in self._style_names)
        key = (options.max_width, options.no_wrap, options.overflow, options.justify, styles)
        if self._cache_segments is None or self._cache_key != key:
            self._cache_segments = list(console.render(_UncachedMarkdown(self), options))
            self._cache_key = key
        return iter(self._cache_segments)


#: Below this a reply renders on the UI thread in well under a frame; above it,
#: parsing, highlighting and wrapping (0.9 s for a 44 KB answer with code
#: blocks) would freeze the screen at the moment the reply finishes.
PRERENDER_CHARS = 4000


async def prerender_markdown(markdown: CachedMarkdown, widget: Any) -> bool:  # noqa: ANN401
    """Fill a long reply's render cache in a worker thread, at *widget*'s width.

    Uses the exact options Textual renders a Static's Rich content with
    (``RichVisual``: ``app.console_options.update_width(width)``, no
    highlighting), so the following height measurement and paint on the UI
    thread hit :class:`CachedMarkdown`'s cache instead of rendering. Returns
    whether it pre-rendered; a short reply or an unsized widget is left to the
    normal path.
    """
    if len(markdown.markup) < PRERENDER_CHARS:
        return False
    width = widget.content_size.width
    if not width:
        return False
    app = widget.app
    console = app.console
    options = app.console_options.update_width(width).update(highlight=False)

    def render() -> None:
        for _segment in markdown.__rich_console__(console, options):
            pass

    try:
        await asyncio.to_thread(render)
    except Exception:  # noqa: BLE001 - the UI thread renders it as before
        return False
    return True


# ---------------------------------------------------------------------------
# Matrix rain — animated home screen banner
# ---------------------------------------------------------------------------


class MatrixRain(Static):
    """A matrix-style digital rain with the NOVA ASCII logo composited on top.

    Columns of falling half-width katakana/hex characters cascade down with a
    fading trail (bright head, dimmer green tail). The ASCII banner is stamped
    over the rain each frame: its solid cells occlude the rain (logo in front),
    while regular-space gaps stay transparent so the rain shows *through* the
    art — "rain behind the banner". The logo is tinted with the active TUI
    theme's primary color, so it recolors live when the theme changes.

    Half-width katakana (U+FF66–FF9D) are single-cell, so they align exactly
    with the width-1 ASCII art — full-width katakana would drift the columns.
    """

    KATAKANA = "ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜｦﾝｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅ"

    def __init__(
        self,
        art: str = "",
        width: int | None = None,
        *,
        animate: bool | None = None,
        fps: int = 30,
        compact: bool = False,
        viewport_height: int | None = None,
        matrix3: bool = False,
    ) -> None:
        super().__init__("", id="matrix-rain")
        self._matrix3 = matrix3
        self._animation_enabled = animate
        self._compact = compact
        self._viewport_height = viewport_height
        self._canvas_size: tuple[int, int] | None = None
        from novacode_cli.tui.animation_rate import animation_fps

        self._animation_fps = animation_fps(fps)
        self._columns: list[dict] = []
        self._chars = list(MatrixRain.KATAKANA)
        self._width: int | None = None
        self._timer: Any = None  # set_interval handle for pause/resume
        self._needs_layout = True  # one layout pass after mount/reflow
        # Theme-derived render values, recomputed only when the theme changes
        # (keyed by _theme_key) instead of every frame.
        self._palette: tuple[str, str, str, str] | None = None
        self._art_style_str: str = ""
        self._palette_key: str | None = None
        # Rich Style objects for the palette, built once per theme. Segments
        # take a Style, and the buffers hold these objects directly so a frame
        # never parses a color string.
        self._styles: tuple[Style, Style, Style, Style] | None = None
        self._art_style_obj: Style | None = None
        # The rendered frame, as one Strip per row. render_line() serves from
        # here; _tick() replaces it.
        self._strips: list[Strip] = []
        self._configure(art, width)

    def _configure(self, art: str, width: int | None) -> None:
        """(Re)compute the grid + logo placement for the given art and width."""
        self._art_source = art
        # Trim blank top/bottom lines so the logo sits tightly in the rain.
        art_lines = art.splitlines() if art else []
        while art_lines and not art_lines[0].strip():
            art_lines.pop(0)
        while art_lines and not art_lines[-1].strip():
            art_lines.pop()
        if self._viewport_height is not None and len(art_lines) + 2 > self._viewport_height:
            from novacode_cli._version import __version__
            from novacode_cli.brand import art_for, compact_mark

            fallback = art_for(
                width=(width or 80) - 1, version=__version__, height=0, lower_wordmark=True
            )
            art_lines = fallback.strip("\n").splitlines()
            if len(art_lines) + 2 > self._viewport_height:
                art_lines = [compact_mark()]
        self._art_lines = art_lines

        art_w = max((cell_len(ln) for ln in art_lines), default=0)
        art_h = len(art_lines)
        # Fill the content width and centre the lockup within it. Subtract the
        # transcript's horizontal padding (2 cells each side, see
        # `#transcript { padding: 1 2 }`); the scrollbar reserves no column (it is
        # hidden and the gutter is `auto`), so the content width is exactly
        # ``width - 4`` and the art is centred across all of it.
        #
        # The grid is *exactly* the content width -- no clamp in either
        # direction. It used to be ``min(max(usable, art_w, 60), 200)``, and both
        # ends of that were wrong:
        #
        # * the 200 ceiling left a blank band down the right-hand side of the
        #   backdrop on any terminal wider than ~204 columns. Measured in the real
        #   app: at 200 columns the grid filled the content width exactly, but at
        #   260 it pinned at 200 against 256 available, and at 320 it was 200
        #   against 316 -- a 116-column empty stripe, which is the "rain does not
        #   go across the window" report.
        # * the 60 floor made the grid *wider* than the content area on a narrow
        #   terminal (at 50 columns the grid was 60 against 46 available), so
        #   every row wrapped.
        #
        # The ceiling's stated justification was per-frame cost, but measurement
        # does not support it: a frame build is ~2 ms at 320 columns and ~7 ms at
        # 640 (15 fps leaves a 66 ms budget), the cost is dominated by the strip
        # build rather than the simulation, and the p99 spikes at wide grids are
        # GC, not the grid. No real terminal reaches a width where this bites.
        #
        # `art_w` stays in the max() as a floor: the art must never be wider
        # than the grid, or the composite would clip its right edge. (`art_for`
        # keeps the art within the content width already, so in practice this
        # guards art handed in from elsewhere.)
        usable = (width or 80) - 4
        self._col_count = max(usable, art_w)
        self._row_count = max(art_h + 2, 10) if self._compact else max(art_h + 6, 18)
        self._art_left = max(0, (self._col_count - art_w) // 2)
        self._art_top = 1 if self._compact else 2
        if self._viewport_height is not None:
            self._row_count = max(1, self._viewport_height)
            self._art_left = 1
            self._art_top = max(0, self._row_count - art_h - 2)
        self._art_w = art_w  # the art's bounding box, measured with cell_len
        self._width = width

    def reflow(
        self,
        art: str,
        width: int | None,
        *,
        compact: bool | None = None,
        viewport_height: int | None = None,
        matrix3: bool | None = None,
    ) -> None:
        """Re-grid when the terminal width or banner layout changes."""
        if viewport_height is not None and self.is_mounted:
            # Once laid out, the canvas owns the grid dimensions. Reopening
            # home in another session does not resize this shared widget, so
            # replacing them with terminal estimates would never be corrected
            # by on_resize and would push the logo below its original position.
            canvas = (self.size.width, self.size.height) if self.size.area else self._canvas_size
            if canvas is not None:
                width, viewport_height = canvas[0] + 4, canvas[1]
                # The widget's own box is derived from the first width guess,
                # so canvas[0] propagates that guess's padding error forever:
                # classic's home header border costs 2 columns, the default
                # layout's padding 4. The parent slot's content width is the
                # layout truth, whatever the style's chain adds up to.
                parent = self.parent
                measured = getattr(parent, "content_size", None)
                if measured is not None and measured.width:
                    width = measured.width + 4
        if (
            width == self._width
            and (compact is None or compact == self._compact)
            and art == getattr(self, "_art_source", art)
            and viewport_height == self._viewport_height
            and (matrix3 is None or matrix3 == self._matrix3)
        ):
            return
        self._art_source = art
        self._viewport_height = viewport_height
        if matrix3 is not None and matrix3 != self._matrix3:
            self._palette_key = None
            self._matrix3 = matrix3
        if compact is not None:
            self._compact = compact
        self._configure(art, width)
        if self.is_mounted:
            self._init_columns()  # rebuild rain columns for the new width
            self._apply_size()  # the grid changed, so the widget box must too
            self._needs_layout = True  # next frame must re-layout (size changed)
            self.redraw_frame()

    def redraw_frame(self, _theme: Theme | None = None) -> None:
        """Refresh the logo on resize/theme changes, even with animation off."""
        self._strips = self._build_strips()
        self.refresh(layout=self._needs_layout)
        self._needs_layout = False

    def _theme_base_color(self):
        """The active theme's primary color as a Textual ``Color`` object.

        Handles ANSI theme names (``ansi_blue`` → ``blue``). A theme colour that
        cannot be read or parsed falls back to :data:`brand.FALLBACK_ACCENT` —
        the same accent the pre-TUI boot screen uses — rather than the old
        hardcoded green, which was a third brand colour disagreeing with both
        the red boot splash and the blue TUI.
        """
        from textual.color import Color

        from novacode_cli.brand import FALLBACK_ACCENT

        raw = None
        try:
            raw = self.app.current_theme.primary
        except Exception:  # noqa: BLE001
            try:
                raw = self.app.theme_variables.get("primary")
            except Exception:  # noqa: BLE001
                raw = None
        raw = (raw or FALLBACK_ACCENT).strip()
        if raw.startswith("ansi_"):
            raw = raw[len("ansi_") :]
        try:
            return Color.parse(raw)
        except Exception:  # noqa: BLE001
            return Color.parse(FALLBACK_ACCENT)

    def _art_style(self) -> str:
        """Bold style for the logo — the theme's primary color at full strength."""
        return f"bold {self._theme_base_color().hex}"

    def _theme_key(self) -> str:
        """The active theme's primary color string — the palette cache key."""
        from novacode_cli.brand import FALLBACK_ACCENT

        raw = None
        try:
            raw = self.app.current_theme.primary
        except Exception:  # noqa: BLE001
            try:
                raw = self.app.theme_variables.get("primary")
            except Exception:  # noqa: BLE001
                raw = None
        return (raw or FALLBACK_ACCENT).strip()

    def _ensure_theme_cache(self) -> None:
        """Recompute the palette + art style only when the theme color changes."""
        key = self._theme_key()
        if self._matrix3:
            variables = self.app.theme_variables
            key = f"{key}:{variables['background']}:{variables['foreground']}"
        if key != self._palette_key:
            self._palette = self._rain_palette()
            self._art_style_str = self._art_style()
            # Parsed once per theme, then stored in the frame buffers directly.
            # These are the identity-comparable singletons the run-length scan
            # in _build_strips relies on.
            self._styles = tuple(Style.parse(c) for c in self._palette)
            self._art_style_obj = Style.parse(self._art_style_str)
            self._palette_key = key
            if self._matrix3:
                from textual.color import Color

                from novacode_cli.tui.palette import cached_palette

                base = self._theme_base_color()
                resolved = cached_palette(self.app.current_theme)
                background = Color.parse(variables["background"])
                if background.ansi is not None:
                    background = Color.parse(resolved.surface)
                foreground = resolved.text
                self._matrix3_styles = (
                    Style(color=foreground, bold=True),
                    *(Style(color=base.blend(background, level / 16).hex) for level in range(16)),
                )

    def _rain_palette(self) -> tuple[str, str, str, str]:
        """(head, near, mid, tail) hex colors — a *dimmed* theme-tinted gradient.

        Derived from the theme color and darkened progressively so the rain reads
        as a subtle backdrop (no bright white head) and recolors with the theme.
        """
        base = self._theme_base_color()
        return (
            base.darken(0.15).hex,  # head — muted, not white
            base.darken(0.40).hex,  # near head
            base.darken(0.60).hex,  # mid trail
            base.darken(0.78).hex,  # tail — barely there
        )

    def _apply_size(self) -> None:
        """Pin the widget to the grid it renders.

        ``render_line`` produces no renderable for Textual to measure, so the
        auto-sizing a ``Static`` used to get from its content is gone and the
        box would collapse to zero height. The grid dimensions are the size.
        """
        # Width always fills the container: each home style's chain between the
        # terminal and this widget differs (classic's header border, the
        # dashboard's header padding), so a grid-pinned width would lock in the
        # first guess's padding error — a permanent blank band. The grid itself
        # converges via on_resize.
        self.styles.width = "1fr"
        self.styles.height = "1fr" if self._viewport_height is not None else self._row_count

    def on_resize(self, event: events.Resize) -> None:
        """Fit the rain to its laid-out container, including composer growth."""
        if not event.size.area:
            return
        self._canvas_size = (event.size.width, event.size.height)
        if self._viewport_height is not None:
            self._viewport_height = event.size.height
        # The laid-out box is the container truth; +4 offsets _configure's
        # padding subtraction so the grid fills the box exactly.
        self._configure(self._art_source, event.size.width + 4)
        self._init_columns()
        self.redraw_frame()

    def on_mount(self) -> None:
        self._init_columns()
        self._apply_size()
        self._strips = self._build_strips()  # paint something on the first frame
        self._needs_layout = True  # first frame must establish the widget size
        self.app.theme_changed_signal.subscribe(self, self.redraw_frame)
        # Frame rate is configurable; scale movement to keep the fall rate
        # stable rather than making a higher refresh rate accelerate the rain.
        # An idle terminal should not continuously repaint a decorative banner.
        # Keep its first themed frame, with the original rain available opt-in.
        if self._animation_enabled is None:
            import os

            self._animation_enabled = os.environ.get("NOVA_ANIMATIONS", "").strip().lower() in {
                "1",
                "true",
                "yes",
            }
        # Start the timer directly: ``is_mounted`` is still False inside
        # ``on_mount``, so ``set_animation_enabled`` would return early and the
        # rain would never run even when it was asked for.
        if self._animation_enabled:
            self._start_timer()

    def set_animation_enabled(self, enabled: bool) -> None:
        """Start or stop the rain timer without rebuilding the banner."""
        self._animation_enabled = enabled
        if not self.is_mounted:
            return
        if enabled and self._timer is None:
            self._start_timer()
        elif not enabled and self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _start_timer(self) -> None:
        """Create the rain timer, honouring the current OS-focus state."""
        if self._timer is not None:
            return
        self._timer = self.set_interval(1 / self._animation_fps, self._tick)
        if not getattr(self.app, "_os_focused", True):
            self._timer.pause()

    def set_frame_rate(self, fps: int) -> None:
        """Change the active rain cadence without starting disabled animation."""
        from novacode_cli.tui.animation_rate import animation_fps

        fps = animation_fps(fps)
        if fps == self._animation_fps:
            return
        self._animation_fps = fps
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
            self._start_timer()

    def pause(self) -> None:
        """Pause the rain timer (called when the app loses OS focus or rain is
        scrolled out of view)."""
        if self._timer is not None:
            self._timer.pause()

    def resume(self) -> None:
        """Resume the rain timer (called when the app regains OS focus)."""
        if self._timer is not None:
            self._timer.resume()

    def _init_columns(self) -> None:
        """Seed a column per grid column, already in flight.

        Heads are spread across the whole grid (and just above it) rather than
        stacked above row 0. The old seeding used ``uniform(-span, 0)``, which
        put every head off-screen, so the banner opened empty and the rain only
        filled in over the next ~10-20 seconds -- the "rain does not cover the
        window" complaint. Recycling a column still restarts it above the top
        (see ``_fill_buffers``), which is what keeps the fall continuous.
        """
        self._chars = list("0123456789" if self._viewport_height is not None else self.KATAKANA)
        self._columns = []
        for column_index in range(self._col_count):
            trail = random.randint(5, 14)
            if self._viewport_height is not None:
                trail = (
                    random.randint(10, max(14, self._row_count))  # noqa: S311 — decorative rain
                    if column_index % 3
                    else 0
                )
            self._columns.append(
                {
                    "pos": random.uniform(-trail, self._row_count),
                    "speed": random.uniform(0.07, 0.18),  # adjusted for 15fps
                    "trail": trail,
                }
            )
        # Pre-allocate frame buffers (reused per frame to avoid GC churn).
        # The style buffer holds Rich ``Style`` objects (None = blank cell), not
        # color strings: they go straight into Segments, so a frame does no
        # style parsing at all.
        self._frame_lines = [[" "] * self._col_count for _ in range(self._row_count)]
        self._frame_styles = [[None] * self._col_count for _ in range(self._row_count)]
        # Prebuilt blank rows copied in (slice-assign) to clear buffers at C speed.
        self._blank_line = [" "] * self._col_count
        self._blank_style = [None] * self._col_count
        # Precomputed random-char pool: strided per frame from a random offset so
        # the look stays random without a random.choice() call per cell.
        self._char_pool = [random.choice(self._chars) for _ in range(512)]
        if self._matrix3:
            from novacode_cli.tui.matrix3 import Matrix3

            self._matrix3_engine = Matrix3(self._col_count, self._row_count)

    def _tick(self) -> None:
        """Advance one frame of the rain, then stamp the logo over it.

        Early-returns (no work) when the widget is scrolled out of the visible
        viewport, so transcript messages push the rain off-screen cheaply.
        """
        self._tick_count = getattr(self, "_tick_count", 0) + 1
        # Pause animation updates while TTS is playing to prevent audio stuttering
        # due to thread / GIL contention on the main loop.
        try:
            vp = getattr(self.app, "_voice_pipeline", None)
            if vp is not None and vp.tts_active:
                return
        except Exception:  # noqa: BLE001
            pass

        # A modal on top (the image preview, settings, …) is re-composited on
        # every frame the rain marks damaged — with the preview's full-screen
        # image in the blend that is the "preview stutters and glitches"
        # report. Nothing on the modal needs the rain to move. The stack depth
        # is true the moment a screen is pushed; app.screen can lag a frame.
        try:
            if len(self.app.screen_stack) > 1:
                return
        except Exception:  # noqa: BLE001
            pass

        # Skip the (expensive) frame build when the banner is scrolled out of the
        # transcript viewport. Both regions are in SCREEN coordinates, so they're
        # directly comparable: if the widget sits entirely above or below the
        # parent scroll-container's visible area, there's nothing to draw.
        import sys

        is_testing = "pytest" in sys.modules or getattr(self.app, "_driving", False)
        try:
            # The compositor's visible set, NOT `self.region`. `region` goes
            # through `screen.find_widget` -> `compositor.full_map`, which any
            # scroll invalidates — so asking "am I on screen?" re-arranged every
            # widget in the app, 15 times a second, for as long as the banner
            # existed (measured: 96 full arranges in 97 ticks, ~17 ms each).
            # `visible_widgets` is what the renderer already keeps current.
            if not is_testing and self not in self.screen._compositor.visible_widgets:
                return
        except Exception:  # noqa: BLE001
            pass

        # layout=False: the frame's row/col count is constant between reflows,
        # so a repaint suffices. The default layout=True re-laid-out the WHOLE
        # screen DOM (up to ~400 transcript widgets) on every frame — the
        # single biggest source of TUI jank while the rain was visible. A
        # one-shot layout pass still runs after mount/reflow (size changes).
        self._frame_count = getattr(self, "_frame_count", 0) + 1
        needs_layout = self._needs_layout
        self._needs_layout = False
        self._strips = self._build_strips()
        self.refresh(layout=needs_layout)

    def _refit_if_box_changed(self) -> None:
        """Re-grid when the laid-out box no longer matches the grid.

        A resize event only fires when the widget's own box changes. With a
        ``1fr`` width the box follows its container, but the first layout can
        hand the widget a transient width, and after that no further resize
        fires even though box and grid disagree — the grid stays at the initial
        terminal-width guess and leaves a blank band beside the rain. Rendering
        is the one point that definitely sees the settled box, so the refit is
        pulled from here, once per mismatch, outside this render pass.
        """
        if (
            getattr(self, "_refit_pending", False)
            or not self.is_mounted
            or not self.size.area
            or self._width == self.size.width + 4
        ):
            return
        self._refit_pending = True
        self.call_after_refresh(self._refit_to_box)

    def _refit_to_box(self) -> None:
        self._refit_pending = False
        if not self.is_mounted or not self.size.area:
            return
        self._configure(self._art_source, self.size.width + 4)
        self._init_columns()
        self._apply_size()
        self._needs_layout = True
        self.redraw_frame()

    def render_line(self, y: int) -> Strip:
        """Serve row *y* from the frame built by :meth:`_tick`.

        Rendering through ``render_line`` rather than ``Static.update()`` is the
        whole performance story of this widget. Handing Textual a Rich ``Text``
        of ~1000 style spans cost **14.7 ms per frame** on a 194-column grid —
        four times the cost of simulating the rain itself — so at 15 fps the
        banner burned 220 ms of every second on the main thread. That is what
        made typing feel laggy. Building Segments straight into Strips costs
        **1.6 ms** (9x), and measured event-loop p99 went 66 ms -> 16 ms, which
        is the same as with no rain at all.

        Note the fix is NOT "avoid re-parsing style strings" — that was the
        obvious guess and it is wrong. Passing pre-parsed ``Style`` objects into
        a ``Text`` measured *worse* (28 ms); the cost is ``Text``'s own span
        resolution and line division, so the only real fix is to not build one.
        """
        self._refit_if_box_changed()
        if 0 <= y < len(self._strips):
            return self._strips[y]
        return Strip.blank(self.size.width or self._col_count, self.rich_style)

    def _build_strips(self) -> list[Strip]:
        """Advance one frame and render it as one ``Strip`` per row."""
        self._fill_buffers()
        background = Style(bgcolor=self.rich_style.bgcolor)
        cols = self._col_count
        lines = self._frame_lines
        styles = self._frame_styles
        strips: list[Strip] = []
        for y in range(self._row_count):
            line = lines[y]
            st = styles[y]
            segments: list[Segment] = []
            x = 0
            while x < cols:
                s = st[x]
                j = x + 1
                # Identity, not equality: every style in the buffer is one of
                # the cached per-theme singletons (or None), so `is` is both
                # correct here and cheaper than Style.__eq__ per cell.
                while j < cols and st[j] is s:
                    j += 1
                segments.append(
                    Segment("".join(line[x:j]) if s else " " * (j - x), s or Style.null())
                )
                x = j
            strip = Strip(segments)
            if strip.cell_length != cols:
                # One buffer cell is one terminal cell, except where a glyph is
                # two (Matrix3's Japanese characters, whose neighbour is a ""
                # filler). Joining such a pair with the next cell renders wider
                # than the cells it covers, and a Strip that claims less than it
                # paints shifts every column after it into the next cell's
                # place. Measure, then crop/pad so the declared width is true.
                strip = (
                    strip.crop(0, cols)
                    if strip.cell_length > cols
                    else strip.extend_cell_length(cols, Style.null())
                )
            strips.append(strip.apply_style(background))
        return strips

    def render(self) -> Text:
        """The current frame as text.

        Textual never calls this — :meth:`render_line` is overridden, which
        takes precedence — but ``Static.render`` would otherwise return the
        empty renderable this widget no longer sets, which reads as "the banner
        is blank" to anything that inspects it. Returning the live frame keeps
        that honest. It does NOT advance the rain.
        """
        return self._frame_text()

    def _build_frame(self) -> Text:
        """Advance one frame and return it as a Rich ``Text``.

        NOT the render path — :meth:`render_line` is. Kept because plain text is
        the readable form to assert against (grid width, which glyphs may
        appear), and those checks are worth keeping.
        """
        self._fill_buffers()
        return self._frame_text()

    def _frame_text(self) -> Text:
        """Render the buffers as text, without advancing the simulation."""
        if not hasattr(self, "_frame_lines"):
            # Textual may measure content before on_mount allocates the grid.
            return Text("\n".join(self._art_lines), style=self._art_style())
        cols = self._col_count
        text = Text()
        for y in range(self._row_count):
            line = self._frame_lines[y]
            st = self._frame_styles[y]
            x = 0
            while x < cols:
                s = st[x]
                j = x + 1
                while j < cols and st[j] is s:
                    j += 1
                text.append("".join(line[x:j]) if s else " " * (j - x), s)
                x = j
            if y < self._row_count - 1:
                text.append("\n")
        return text

    def _fill_buffers(self) -> None:
        """Advance the simulation one frame into the reusable cell buffers."""
        if self._matrix3:
            self._ensure_theme_cache()
            self._matrix3_engine.draw(
                self._frame_lines,
                self._frame_styles,
                self._matrix3_styles,
                self._animation_fps,
            )
            self._composite_art()
            return
        rows = self._row_count
        lines = self._frame_lines
        styles = self._frame_styles

        # Clear buffers for the new frame (C-level slice copy of prebuilt rows).
        blank_l = self._blank_line
        blank_s = self._blank_style
        for y in range(rows):
            lines[y][:] = blank_l
            styles[y][:] = blank_s

        self._ensure_theme_cache()
        head_c, near_c, mid_c, tail_c = self._styles
        pool = self._char_pool
        pool_len = len(pool)
        idx = random.randrange(pool_len)  # one RNG call per frame

        # The rain is drawn on every column, including the ones the art covers.
        # Confining it was tried and removed: the art is stamped *after* the
        # rain, so it overwrites every inked cell anyway -- masking those cells
        # changed nothing observable (measured 0 katakana visible on inked cells
        # with the confinement removed). Skipping the art's *bounding box* was
        # worse than useless: it is ~74 of the 76 columns an 80-column terminal
        # draws, so skipping it on every row carved a full-height dead stripe and
        # the rain looked like it stopped at the portrait.
        for col, d in enumerate(self._columns):
            d["pos"] += d["speed"] * 15 / self._animation_fps
            if d["pos"] > rows + d["trail"]:  # reset when fully off-screen
                d["pos"] = random.uniform(-rows, -3)
                d["speed"] = random.uniform(0.08, 0.23)  # adjusted for 15fps
                d["trail"] = random.randint(5, 14)

            tail_start = max(0, int(d["pos"]) - d["trail"])
            head = min(rows - 1, int(d["pos"]))
            for y in range(tail_start, head + 1):
                dist = head - y
                lines[y][col] = pool[idx]
                idx += 1
                if idx == pool_len:
                    idx = 0
                if dist == 0:
                    styles[y][col] = head_c
                elif dist <= 2:
                    styles[y][col] = near_c
                elif dist <= 5:
                    styles[y][col] = mid_c
                else:
                    styles[y][col] = tail_c

        self._composite_art()

    def _composite_art(self) -> None:
        """Stamp the shared brand over either rain simulation."""
        rows, cols = self._row_count, self._col_count
        lines, styles = self._frame_lines, self._frame_styles
        # Composite the logo on top. Solid art cells occlude the rain; regular
        # spaces stay transparent so the rain shows through the gaps.
        if self._art_lines:
            art_style = self._art_style_obj
            for ay, art_line in enumerate(self._art_lines):
                gy = self._art_top + ay
                if not 0 <= gy < rows:
                    continue
                row_l = lines[gy]
                row_s = styles[gy]
                left = self._art_left
                # Advance by CELL, not by codepoint. Rich gives a zero-width
                # variation selector (U+FE0E/U+FE0F) no cell of its own, so
                # indexing a per-codepoint loop by that number would shift every
                # cell after it one column right. brand.py keeps such pairs out
                # of the art; this makes the compositor agree with cell_len
                # regardless.
                ax = 0
                for ch in art_line:
                    if ch in ("\ufe0e", "\ufe0f"):
                        continue  # zero-width: shares the previous char's cell
                    if ch != " ":
                        gx = left + ax
                        if 0 <= gx < cols:
                            # Matrix3 uses two-cell Japanese glyphs. Occluding either
                            # half must erase the whole glyph before stamping the logo.
                            if row_l[gx] == "" and gx > 0:
                                row_l[gx - 1] = " "
                                row_s[gx - 1] = None
                            if gx + 1 < cols and row_l[gx + 1] == "":
                                row_l[gx + 1] = " "
                                row_s[gx + 1] = None
                            row_l[gx] = ch
                            row_s[gx] = art_style
                    ax += cell_len(ch)


# Nova's default palette, registered as a real Textual theme so /theme can swap
# it for any other theme. Previously these colors were hardcoded as CSS
# variables ($primary: …) at the top of NovaApp.CSS, which *overrode* the active
# theme and made theme switching a no-op. Defining them here instead lets the
# active theme drive every $variable, so /theme actually changes the UI.
NOVA_TOKYO_NIGHT = Theme(
    name="tokyo-night",
    primary="#7aa2f7",
    secondary="#9ece6a",
    accent="#bb9af7",
    success="#73daca",
    warning="#e0af68",
    error="#f7768e",
    surface="#1a1b26",
    panel="#24283b",
    background="#13141d",
    foreground="#c0caf5",
    boost="#2f3346",
    dark=True,
    variables={
        "text-muted": "#565f89",
        "border": "#3b4261",
    },
)
# The Matrix theme: phosphor green on near-black, the palette of the film's
# terminal. Registered alongside tokyo-night so /theme can select it. Kept
# deliberately monochrome-green — the accent/secondary/success hues are all
# shades of the same phosphor so the UI reads as one CRT, with `error` the only
# non-green (a red alert must still stand out on a green screen).
NOVA_MATRIX = Theme(
    name="matrix",
    primary="#00ff41",  # the classic Matrix green
    secondary="#00b32d",  # dimmer phosphor
    accent="#39ff14",  # neon green, for highlights
    success="#00ff41",
    warning="#c8ff00",  # acid yellow-green
    error="#ff3b30",  # the one non-green: alerts must not blend in
    surface="#0a0f0a",
    panel="#0d140d",
    background="#000600",
    foreground="#b6ffb6",
    boost="#12200f",
    dark=True,
    variables={
        "text-muted": "#3f7a3f",
        "border": "#1f4d1f",
    },
)
DEFAULT_THEME = "tokyo-night"


class SessionHeader(Horizontal):
    """A structured header showing session metadata as pills.

    Pills include: Model, Sandbox, Memory, and CWD breadcrumbs.
    """

    DEFAULT_CSS = """
    SessionHeader {
        classes: "session-header";
    }
    """

    def __init__(self, model: str, sandbox: str, cwd: str, memory: str) -> None:
        super().__init__()
        self.model = model
        self.sandbox = sandbox
        self.cwd = cwd
        self.memory = memory

    def compose(self) -> ComposeResult:
        yield Static(f"◇ {self.model}", classes="session-pill pill-model")
        yield Static(f"▣ {self.sandbox}", classes="session-pill pill-sandbox")
        yield Static(f"◈ {self.memory}", classes="session-pill pill-memory")
        yield Static(f"▸ {self.cwd}", classes="breadcrumb")

    def update_info(self, model: str, sandbox: str, cwd: str, memory: str) -> None:
        self.model = model
        self.sandbox = sandbox
        self.cwd = cwd
        self.memory = memory
        self.refresh()


class NovaStatusBar:
    """Legacy dummy class preserved for tests compatibility."""

    pass


def _selectable_line(widget: Widget, strip: Strip, x: int, y: int) -> Strip:
    """Make one rendered line selectable: tag it with offsets, paint the selection.

    Textual maps a mouse position to a character through an ``offset`` in each
    segment's style meta. It writes that only for its own ``Content`` visuals; a
    Rich renderable (Markdown or a table) has none, so a
    drag could not tell where it started and selected from the top of the widget
    instead, which read as the whole message being one block.

    ``(x, y)`` is where the strip's first cell sits in the widget's content: the
    same coordinates ``get_selection`` extracts with.
    """
    selection = widget.text_selection
    if selection is not None and (span := selection.get_span(y)) is not None:
        start, end = span
        width = strip.cell_length
        start = max(0, start - x)
        end = width if end == -1 else min(width, end - x)
        if end > start:
            strip = Strip.join(
                [
                    strip.crop(0, start),
                    # Post style: the selection has to win over the text's own
                    # background, or the highlight is painted and then hidden.
                    # Background only: the theme's selection foreground is
                    # "transparent", which resolves to the background colour
                    # here and would make the selected text invisible.
                    Strip(
                        list(
                            Segment.apply_style(
                                strip.crop(start, end),
                                post_style=Style(bgcolor=widget.selection_style.bgcolor),
                            )
                        ),
                        end - start,
                    ),
                    strip.crop(end, width),
                ]
            )
    return strip.apply_offsets(x, y)


class SelectableStatic(Static):
    """A ``Static`` whose Rich-rendered content can be text-selected.

    Textual's default ``Widget.get_selection`` reads ``self._render()`` and only
    handles a ``Text``/``Content`` visual. A ``Static`` holding a Rich renderable
    (``Markdown``, ``Table``, ``Group``, …) renders to a ``RichVisual`` instead,
    so ``get_selection`` returns ``None`` and drag-selecting the widget yields
    nothing — the text is visible but not selectable.

    This subclass falls back to the *rendered* text (the strips the compositor
    actually paints) so selection works for any Rich renderable, and the offsets
    line up with what the user sees. Plain ``Text``/``Content`` bodies keep the
    base implementation, which is already correct and cheaper.
    """

    def render_line(self, y: int) -> Strip:
        strip = super().render_line(y)
        from textual.visual import RichVisual

        # Text/Content visuals already carry offsets; adding more would
        # double-paint the selection.
        if isinstance(self._render(), RichVisual):
            strip = _selectable_line(self, strip, 0, y)
        return strip

    def on_unmount(self) -> None:
        # Parent layout/query caches may briefly retain removed widgets. Release
        # their expensive markdown/text visuals immediately rather than waiting
        # for that parent to be laid out again.
        self.update("", layout=False)
        self._styles_cache.clear()

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        """Extract the selected text, falling back to the rendered strips.

        Args:
            selection: The selection range, in cell offsets.

        Returns:
            A ``(text, ending)`` tuple, or ``None`` if nothing could be extracted.
        """
        visual = self._render()
        # Text/Content visuals are handled correctly by the base class.
        from textual.content import Content

        if isinstance(visual, (Text, Content)):
            return super().get_selection(selection)

        # Rich renderable → RichVisual. Re-render it to strips and join the
        # visible line text, which is what the selection offsets index into.
        try:
            from textual.visual import RichVisual, Visual

            if not isinstance(visual, RichVisual):
                return super().get_selection(selection)
            width = max(1, self.size.width or self.content_size.width or 1)
            strips = Visual.to_strips(self, visual, width, None, self.visual_style)
            # rstrip each line: the compositor pads every strip to the widget
            # width, so a copied selection would otherwise carry a screenful of
            # trailing spaces per line.
            text = "\n".join(strip.text.rstrip() for strip in strips)
        except Exception:  # noqa: BLE001 — selection must never break rendering
            return super().get_selection(selection)
        return selection.extract(text), "\n"


def _stable_boundary(text: str, start: int) -> int:
    """Where *text* can be cut after *start* without splitting a Markdown block.

    The end of the last blank line (``\\n\\n``) at or after *start* that is not
    inside a code fence; *start* when there is none yet. *start* is always a
    previous boundary, so it is outside any fence.
    """
    boundary = start
    fenced = False
    pos = start
    while True:
        nl = text.find("\n", pos)
        if nl < 0:
            return boundary
        line = text[pos:nl]
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and not line.strip() and nl > start:
            boundary = nl + 1  # after a blank line
        pos = nl + 1


class StreamingMarkdown(Vertical):
    """A reply being streamed: finished blocks render once, only the tail repaints.

    Repainting the whole live answer every 100 ms re-wrapped up to 20 KB of
    Markdown per flush, and growing the one widget re-laid-out the screen:
    measured on a 44 KB answer, 385 flushes cost 67 s of UI time and the turn
    took 51 s instead of 7. Here each paragraph, list, table or code block is
    committed to its own cached widget the moment the next blank line (outside
    a code fence) arrives, and only the open tail is rendered per flush, so a
    flush costs the size of the last block, not of the whole answer.
    """

    DEFAULT_CSS = """
    StreamingMarkdown { height: auto; }
    StreamingMarkdown > SelectableStatic { height: auto; }
    """

    def __init__(self, tail_renderable: Callable[[str], Any], **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(**kwargs)
        self.text = ""
        self._committed = 0
        self._blocks: list[str] = []
        self._tail_renderable = tail_renderable
        self._live = SelectableStatic("", classes="stream-tail")

    def compose(self) -> ComposeResult:
        yield self._live

    def on_mount(self) -> None:
        if self.text:  # text that arrived before Textual composed this widget
            self.update_text(self.text)

    def update_text(self, text: str) -> None:
        """Show *text* (the whole answer so far)."""
        self.text = text
        if not self._live.is_attached:
            return  # on_mount shows it
        boundary = _stable_boundary(text, self._committed)
        if boundary > self._committed:
            block = text[self._committed : boundary].strip("\n")
            self._committed = boundary
            if block.strip():
                self._blocks.append(block)
                self.mount(SelectableStatic(CachedMarkdown(block)), before=self._live)
        tail = text[self._committed :]
        ChatMessage._paint_body(self._live, self._tail_renderable(tail) if tail.strip() else "")

    def finish(self, text: str) -> bool:
        """Commit the final answer; False if it is not what was streamed.

        When the streamed text is the final text, the open tail becomes the
        last block and nothing already on screen is rendered again.
        """
        if text.strip() != self.text.strip():
            return False
        tail = text[self._committed :].strip("\n")
        self._committed = len(text)
        self.text = text
        if tail.strip():
            self._blocks.append(tail)
            ChatMessage._paint_body(self._live, CachedMarkdown(tail))
        return True


class OutputLog(VerticalScroll):
    """Bounded, selectable output built from Textual scroll and Static widgets.

    Store logical lines immediately, even when hidden. Coalesce paints instead
    of retaining width-dependent rendered strips for every historical write.
    """

    DEFAULT_CSS = """
    OutputLog { height: auto; max-height: 20; }
    OutputLog > .output-text { height: auto; width: 1fr; }
    """

    def __init__(
        self,
        *,
        max_lines: int = 1000,
        max_chars: int = 200000,
        highlight: bool = False,
        markup: bool = False,
        wrap: bool = True,
        auto_scroll: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        from collections import deque

        self.max_lines = max(1, max_lines)
        self.max_chars = max(2, max_chars)
        self.markup = markup
        if highlight:
            from rich.highlighter import ReprHighlighter

            self._highlighter = ReprHighlighter()
        else:
            self._highlighter = None
        self.auto_scroll = auto_scroll
        self._output_lines: Any = deque()
        self._output_chars = 0
        self._paint_timer: Any = None
        from novacode_cli.tui.output_body import OutputBody

        self._output_body = OutputBody(wrap=wrap, highlighter=self._highlighter)

    def compose(self) -> ComposeResult:
        yield self._output_body

    @property
    def lines(self) -> list[Strip]:
        """Logical output lines, independent of visibility and terminal width."""
        return [Strip([Segment(line.plain)]) for line in self._output_lines]

    def write(self, content: Any) -> OutputLog:
        # A background producer can outlive its pruned transcript card. Textual
        # keeps is_mounted true after removal; never re-arm timers or retain new
        # output on a closed message pump.
        if self._closing or self._pruning:
            return self
        if isinstance(content, Text):
            text = content[-(self.max_chars - 1) :]
        elif isinstance(content, str):
            # Bound decoding too: a multi-megabyte result must not be parsed in
            # full on the UI loop just to discard its beginning afterwards.
            content = content[-(self.max_chars - 1) :]
            if not self.markup and all(c not in content for c in ("\x1b", "\r", "\t")):
                self._store_lines(Text(line) for line in content.split("\n"))
                return self
            try:
                if self.markup:
                    text = Text.from_markup(content)
                else:
                    text = Text.from_ansi(content)
            except Exception:  # noqa: BLE001 — malformed output stays visible
                text = Text(content)
        else:
            from rich.console import Console

            console = Console(width=max(20, self.size.width or 80), record=True)
            with console.capture() as capture:
                console.print(content)
            text = Text.from_ansi(capture.get())
        text = text[-(self.max_chars - 1) :]
        text.expand_tabs()
        text = text[-(self.max_chars - 1) :]
        self._store_lines(text.split("\n"))
        return self

    def write_lines(self, lines: list[Text]) -> OutputLog:
        """``write`` for already-split lines, skipping a costly join and re-split."""
        if not (self._closing or self._pruning):
            for line in lines:
                line.expand_tabs()
            self._store_lines(lines)
        return self

    def _store_lines(self, lines: Iterable[Text]) -> None:
        """Retain bounded logical lines and schedule one coalesced repaint."""
        for line in lines:
            self._output_lines.append(line)
            self._output_chars += len(line) + 1
        while len(self._output_lines) > self.max_lines or self._output_chars > self.max_chars:
            self._output_chars -= len(self._output_lines.popleft()) + 1
        if self.is_mounted and self._paint_timer is None:
            self._paint_timer = self.set_timer(0.05, self._flush_output)

    def on_mount(self) -> None:
        self._flush_output()

    def _flush_output(self) -> None:
        self._paint_timer = None
        if self._closing or self._pruning:
            return
        follow = self.auto_scroll and (self.is_vertical_scroll_end or not self._output_body._lines)
        self._output_body.replace_lines(self._output_lines)
        if follow:
            self.call_after_refresh(self.scroll_end, animate=False)

    def tail_matches(self, content: Any) -> bool:
        """True when the stored output already ends with ``content``.

        Lets a finalize step skip its clear()+write() rebuild when the live
        stream already painted the final output (up to the same bounding this
        class applies in ``write``). Compares plain text only — callers that
        need to change the *style* must not rely on this alone.
        """
        if isinstance(content, Text):
            text = content
        else:
            text = Text(str(content))
        text.expand_tabs()
        plain = text.plain[-(self.max_chars - 1) :]
        final_lines = plain.split("\n")
        stored = self._output_lines
        if len(final_lines) > len(stored):
            return False
        from itertools import islice

        start = len(stored) - len(final_lines)
        tail = islice(stored, start, len(stored))
        return "\n".join(line.plain for line in tail) == plain

    def clear(self) -> OutputLog:
        self._output_lines.clear()
        self._output_chars = 0
        if self._paint_timer is not None:
            self._paint_timer.stop()
            self._paint_timer = None
        self._output_body.replace_lines(())
        return self

    def on_unmount(self) -> None:
        if self._paint_timer is not None:
            self._paint_timer.stop()
            self._paint_timer = None
        self._output_lines.clear()
        self._output_chars = 0


class TranscriptScroll(VerticalScroll):
    """A scroll region that announces when it is (or stops being) at the bottom.

    Textual posts no message when a widget scrolls — the only hook is the
    ``scroll_y`` reactive watcher — so the "jump to latest" affordance had no
    way to know the user had scrolled up. This subclass posts
    :class:`TranscriptScroll.AtEndChanged` whenever the at-the-bottom state
    flips, which is exactly when the button must appear or hide.
    """

    class AtEndChanged(Message):
        """Posted when the scroll region reaches or leaves the bottom."""

        def __init__(self, scroll: TranscriptScroll, *, at_end: bool) -> None:
            """Record the scroll region and its new at-the-bottom state."""
            self.scroll = scroll
            self.at_end = at_end
            super().__init__()

    class Scrolled(Message):
        """Posted on every scroll position change (for the distance readout)."""

        def __init__(self, scroll: TranscriptScroll, *, old_y: float, new_y: float) -> None:
            """Record the scroll region that moved and its before/after offset.

            The delta is carried on the message rather than compared against a
            global "last position" in the app: with several session panes, a
            global would be stale after a pane switch and misread a downward
            scroll as an upward one.
            """
            self.scroll = scroll
            self.old_y = old_y
            self.new_y = new_y
            super().__init__()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Build the scroll region and seed the at-the-bottom state."""
        super().__init__(*args, **kwargs)
        self._scrollback: Scrollback | None = None
        self._at_end: bool | None = None
        self._styled_classes: frozenset[str] | None = None

    def _scrollback_widget(self) -> Scrollback:
        from novacode_cli.tui.scrollback import Scrollback

        if self._scrollback is None:
            self._scrollback = Scrollback(self)
            self.mount(self._scrollback, before=self.children[0] if self.children else None)
        return self._scrollback

    def set_older_history(self, source: Callable[[], list[HarnessMessage]]) -> None:
        """Provide saved history to this pane without loading it on startup."""
        self._scrollback_widget().set_source(source)

    def archive_removed(self, widgets: Iterable[Widget]) -> None:
        """Archive rows before the live transcript releases their widgets."""
        from novacode_cli.tui.scrollback import archived_row

        for widget in widgets:
            if (row := archived_row(widget)) is not None:
                self._scrollback_widget().append(row)

    def reset_scrollback(self) -> None:
        """Discard this pane's display history when its conversation changes."""
        if self._scrollback is not None:
            self._scrollback.close()
            self._scrollback = None

    def pause_following(self) -> None:
        """Keep app-global follow state scoped to this pane."""
        active = getattr(self.app, "_active_pane", None)
        if active is not None and active.scroll is self:
            self.app._follow_tail = False
            self.app._update_jump_latest(measure=True)

    def _request_history_at_top(self) -> bool:
        return self.scroll_y <= 1 and self._scrollback is not None and self._scrollback.request()

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if not (event.ctrl or event.shift) and self._request_history_at_top():
            event.prevent_default()
            event.stop()

    def action_scroll_up(self) -> None:
        if not self._request_history_at_top():
            super().action_scroll_up()

    def action_page_up(self) -> None:
        if not self._request_history_at_top():
            super().action_page_up()

    def update_node_styles(self, animate: bool = True) -> None:
        """Restyle this container alone when only its focus or hover changed.

        Textual restyles a node *and every descendant* on any pseudo-class
        change. For the transcript that is every widget of the chat, each time
        the mouse crosses a gap between messages or the chat takes focus: 3-9 s
        frozen on a long session (freeze.log, 2026-10-15), long enough to stall
        the checkpoint-lease heartbeat. No rule styles a descendant by the
        transcript's own focus or hover, so only a change of its classes (which
        rules could key on) still restyles the whole subtree.
        """
        classes = frozenset(self.classes)
        if classes != self._styled_classes:
            self._styled_classes = classes
            super().update_node_styles(animate)
            return
        with contextlib.suppress(Exception):  # no active app (tests, teardown)
            self.app.stylesheet.update_nodes([self], animate=animate)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        """Announce scroll changes so the jump-to-latest affordance can react."""
        super().watch_scroll_y(old_value, new_value)
        if self._scrollback is not None:
            self._scrollback.scroll_changed(old_value, new_value)
        # Record intent before queued layout callbacks can auto-scroll again.
        # A posted message alone arrives too late when both run in one refresh.
        track = getattr(self.app, "_track_transcript_scroll", None)
        if track is not None:
            track(self, old_value, new_value)
        # Post on every change so the "N lines below" readout stays current;
        # AtEndChanged only on a flip, so the show/hide work is not repeated.
        self.post_message(self.Scrolled(self, old_y=old_value, new_y=new_value))
        at_end = self.is_vertical_scroll_end or (self.max_scroll_y - self.scroll_y) <= 1
        if at_end != self._at_end:
            self._at_end = at_end
            self.post_message(self.AtEndChanged(self, at_end=at_end))


class _CollapsibleMessageHeader(Static, can_focus=True):
    """Focusable fold control for a transcript message."""

    ALLOW_SELECT = False
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("enter,space", "toggle", "Toggle reasoning", show=False)
    ]
    DEFAULT_CSS = """
    _CollapsibleMessageHeader { pointer: pointer; }
    _CollapsibleMessageHeader:hover { background: $boost; }
    _CollapsibleMessageHeader:focus { background: $boost; text-style: bold underline; }
    """

    def action_toggle(self) -> None:
        """Toggle the owning message without copying its body."""
        if isinstance(self.parent, ChatMessage):
            self.parent.toggle_collapsed()


class ChatMessage(Vertical):
    """A single transcript entry with a role header and a body.

    role_class selects the message styling (user / nova / reason). The body is set
    via :meth:`update_body` with any rich renderable (plain Text while streaming,
    Markdown once committed)."""

    DEFAULT_CSS = """
    /* Even, consistent cards use padding and role headers.
       The base background matches the app's own, so the agent's replies read as
       plain transcript rather than a raised card. */
    ChatMessage {
        height: auto;
        margin: 1 0;
        padding: 1 2;
        background: $background;
    }
    ChatMessage > .role { text-style: bold; }
    ChatMessage > .body { height: auto; }
    ChatMessage.user { border-left: none; }
    ChatMessage.reason { border-left: none; color: $text-muted; }
    ChatMessage.team { border-left: none; color: $text-muted; }
    /* Collapsed reasoning: only the header row remains, so a long thinking
       trace stays in the transcript as a one-line affordance. */
    ChatMessage.collapsed > .body { display: none; }
    ChatMessage.collapsed { height: auto; }
    /* User turns stand out from the agent's: a raised panel behind the text and
       full-brightness foreground, so what YOU typed is easy to find when
       scrolling back through a long transcript. */
    ChatMessage.user { background: $panel; color: $foreground; }
    ChatMessage.user > .role { color: $primary; }
    """

    def __init__(self, header: Text, role_class: str, *, collapsible: bool = False) -> None:
        super().__init__(classes=role_class)
        self._header = header
        # Plain-text form of the body, kept in sync by update_body so the message
        # can be copied verbatim (click-to-copy / the /copy command) without
        # re-deriving it from the rendered markdown.
        self.raw_text: str = ""
        # Body renderable received before compose() finished mounting the `.body`
        # child. Applied in on_mount so a fast first stream chunk isn't lost.
        self._pending_body: Any = None
        # Collapsible messages (reasoning traces) keep their body but can be
        # folded to a one-line header, so a long thinking trace stays in the
        # transcript without dominating it.
        self._collapsible = collapsible
        self._collapsed = False
        # Store the header's identity color for theme changes.
        self._custom_color = None
        if header.style:
            from rich.style import Style

            if isinstance(header.style, Style) and header.style.color:
                self._custom_color = header.style.color.name
            else:
                style_str = str(header.style)
                import re

                m = re.search(r"#(?:[0-9a-fA-F]{3}){1,2}\b", style_str)
                if m:
                    self._custom_color = m.group(0)
                elif "green" in style_str:
                    self._custom_color = "#10b981"

    def compose(self) -> ComposeResult:
        header_type = _CollapsibleMessageHeader if self._collapsible else Static
        yield header_type(self._header, classes="role")
        if isinstance(self._pending_body, Widget):
            self._pending_body.add_class("body")
            yield self._pending_body
        else:
            yield SelectableStatic(self._pending_body or "", classes="body")

    def on_mount(self) -> None:
        self._refresh_header_affordance()
        # If update_body ran before the `.body` child existed, apply the stashed
        # renderable now that the children are mounted.
        if self._pending_body is not None:
            if not isinstance(self._pending_body, Widget):
                try:
                    self.query_one(".body", Static).update(self._pending_body)
                except NoMatches:
                    pass
            self._pending_body = None

    def on_unmount(self) -> None:
        self.raw_text = ""
        self._pending_body = None

    def set_collapsed(self, *, collapsed: bool) -> None:
        """Fold/unfold a collapsible message's body (no-op for normal messages).

        Args:
            collapsed: True to hide the body, False to show it.
        """
        if not self._collapsible:
            return
        self._collapsed = collapsed
        self.set_class(collapsed, "collapsed")
        self._refresh_header_affordance()

    def toggle_collapsed(self) -> None:
        """Flip the collapsed state of a collapsible message."""
        self.set_collapsed(collapsed=not self._collapsed)

    def _refresh_header_affordance(self) -> None:
        """Append a ▸/▾ caret to the header so the fold state is visible."""
        if not self._collapsible:
            return
        caret = "▸" if self._collapsed else "▾"
        header = self._header.copy()
        header.append(f"  {caret}", style="dim")
        try:
            self.query_one(".role", Static).update(header)
        except Exception:  # noqa: BLE001 — header refresh must never break render
            pass

    def update_header(self, header: Text) -> None:
        self._header = header
        try:
            role_static = self.query_one(".role", Static)
            role_static.update(header)
        except Exception:
            pass
        self._refresh_header_affordance()

        # Store the header's identity color for theme changes.
        self._custom_color = None
        if header.style:
            from rich.style import Style

            if isinstance(header.style, Style) and header.style.color:
                self._custom_color = header.style.color.name
            else:
                style_str = str(header.style)
                import re

                m = re.search(r"#(?:[0-9a-fA-F]{3}){1,2}\b", style_str)
                if m:
                    self._custom_color = m.group(0)
                elif "green" in style_str:
                    self._custom_color = "#10b981"

    def update_body(self, renderable: Any) -> None:
        if self._closing or self._pruning:
            return
        # Keep raw_text in sync with exactly what was painted. Streaming callers
        # pass a bounded tail, so this copy is bounded too — never re-derive it
        # from the full buffer here.
        self.raw_text = self._renderable_text(renderable)
        try:
            body = self.query_one(".body")
        except NoMatches:
            # Children not mounted yet (Textual composes asynchronously). Stash
            # the renderable; on_mount/compose will apply it. Prevents the
            # "No nodes match '.body'" crash on a fast first stream chunk.
            self._pending_body = renderable
            return

        if isinstance(renderable, Widget):
            if body is not renderable:
                body.remove()
                renderable.add_class("body")
                self.mount(renderable)
        else:
            if isinstance(body, SelectableStatic):
                self._paint_body(body, renderable)
            else:
                body.remove()
                new_body = SelectableStatic(renderable, classes="body")
                self.mount(new_body)

    @staticmethod
    def _paint_body(body: SelectableStatic, renderable: Any) -> None:
        """``Static.update`` that re-lays-out only when the body's height changed.

        ``update()`` defaults to ``layout=True`` and a layout re-arranges the
        whole screen, which costs time proportional to every widget in the
        transcript. A streaming body grows a few characters per flush but gains
        a wrapped row only every so often, so the rest only need a repaint.
        Identical plain text is skipped entirely.

        The decision uses Textual's own wrapped height at the widget's current
        width (``refresh`` has just dropped its cache), so it is exact for any
        text, saturated tails included. A widget that has not been laid out yet
        always takes the layout path.
        """
        look = None  # only plain text is cheap to compare; anything else repaints
        if isinstance(renderable, (str, Text)):
            plain = renderable.plain if hasattr(renderable, "plain") else str(renderable)
            # Text.__eq__ compares plain text and spans but NOT the base style, so
            # a recoloured body would look "identical" — include the style.
            look = (
                plain,
                str(getattr(renderable, "style", "")),
                tuple(getattr(renderable, "spans", ())),
            )
            if getattr(body, "_nova_painted", None) == look:
                return
        body.update(renderable, layout=False)
        body._nova_painted = look
        width = body.content_size.width
        if not width or body.get_content_height(body.size, body.app.size, width) != (
            body.content_size.height
        ):
            # repaint=False keeps the height just measured (and cached) above.
            body.refresh(layout=True, repaint=False)

    @staticmethod
    def _renderable_text(renderable: Any) -> str:
        """Best-effort plain text for a body renderable (Markdown/Text/other)."""
        if isinstance(renderable, Markdown):
            return renderable.markup
        if isinstance(renderable, Group):
            return "".join(ChatMessage._renderable_text(part) for part in renderable.renderables)
        if isinstance(renderable, Text):
            return renderable.plain
        if hasattr(renderable, "initial_cmd"):
            return f"$ {renderable.initial_cmd}"
        return str(renderable)

    def on_click(self, event: events.Click) -> None:
        """Toggle a fold header, or copy the message's full text on other clicks.

        This is deterministic and terminal-independent — unlike mouse
        drag-selection, which a captured-mouse TUI can't reliably support.
        Drag-selection still works: Textual only fires Click when there was no
        drag, and an explicit selection takes precedence here.
        """
        if self._collapsible and event.widget is self.query_one(".role"):
            self.toggle_collapsed()
            event.stop()
            return
        body = (self.raw_text or "").strip()
        if not body:
            return
        app = self.app
        try:
            if app.screen.get_selected_text():
                return  # honor an explicit selection — ctrl+c will copy it
        except Exception:  # noqa: BLE001
            pass
        try:
            app.copy_to_clipboard(body)
            app._log(  # type: ignore[attr-defined]
                Text(f"≡ Copied message ({len(body):,} chars)", style="dim")
            )
            event.stop()
        except Exception:  # noqa: BLE001
            pass


def task_log_lines(output: str, limit: int = 400) -> list[str]:
    """The last ``limit`` lines of a task's output as a terminal would show them.

    Progress bars redraw a line with carriage returns; only what follows the
    last ``\\r`` stays on screen, so the preview keeps just that.
    """
    lines = output.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line.rsplit("\r", 1)[-1].rstrip() for line in lines[-limit:]]


class TaskLogCard(ChatMessage):
    """A background task's logs in the transcript: a fold header over a
    scrollable tail that follows the task while it runs."""

    DEFAULT_CSS = """
    TaskLogCard { margin: 0 0 1 0; padding: 0 1; }
    TaskLogCard OutputLog { max-height: 16; margin-top: 1; background: $boost; padding: 0 1; }
    """
    #: Live repaints at most this often; output can arrive per line.
    PAINT_INTERVAL = 0.2

    def __init__(self, job: Any, registry: Any = None, *, output: str | None = None) -> None:
        """``output`` fixes the text (a child pane's snapshot); otherwise the
        card reads ``job.output`` and follows ``registry`` while the job runs."""
        self._job = job
        self._registry = registry
        self._fixed_output = output
        self._shown: list[str] = []
        self._paint_timer: Any = None
        self._clock: Any = None
        self._log_view = OutputLog(max_lines=400, max_chars=200_000)
        super().__init__(self._title(None), "task-log", collapsible=True)
        self._pending_body = self._log_view

    def _output(self) -> str | None:
        return self._fixed_output if self._fixed_output is not None else self._job.output

    def _title(self, line_count: int | None) -> Text:
        from novacode_cli.shell.jobs import fmt_runtime

        job = self._job
        status = getattr(job, "status", "running")
        tone = {"running": themed("primary"), "done": themed("success"), "failed": themed("error"), "terminated": themed("warning")}
        title = Text()
        title.append(f"{job.status_glyph()} ", style=tone.get(status, "white"))
        title.append(f"{job.task_id} logs", style="bold")
        exit_code = getattr(job, "exit_code", None)
        details = [status + (f" · exit {exit_code}" if exit_code is not None else "")]
        if hasattr(job, "runtime"):
            details.append(fmt_runtime(job.runtime()))
        if line_count is not None:
            details.append(
                f"{line_count} line{'s' if line_count != 1 else ''}" if line_count else "no output yet"
            )
        title.append("  " + " · ".join(details), style="dim")
        title.append(f"\n$ {job.command[:200]}", style="dim")
        return title

    @property
    def _live(self) -> bool:
        return (
            self._fixed_output is None
            and getattr(self._job, "status", "") == "running"
            and hasattr(self._registry, "add_observer")
        )

    def on_mount(self) -> None:
        super().on_mount()
        self._paint()
        if self._live:
            self._registry.add_observer(self._on_job_event)
            # The header's runtime moves even when the task prints nothing.
            self._clock = self.set_interval(1.0, self._schedule_paint)

    def on_unmount(self) -> None:
        self._detach()
        super().on_unmount()

    def _detach(self) -> None:
        if hasattr(self._registry, "remove_observer"):
            self._registry.remove_observer(self._on_job_event)
        if self._clock is not None:
            self._clock.stop()
            self._clock = None

    def _on_job_event(self, _event: str, job: Any) -> None:
        """Registry events arrive on the job's thread; repaint on the UI loop."""
        if job is not self._job:
            return
        if _event == "output" and self._paint_timer is not None:
            # A paint is already queued and reads the whole output when it
            # runs, so a chatty job need not post one UI callback per chunk.
            return
        post = getattr(self.app, "_post_to_ui", None)
        if post is not None:
            post(self._schedule_paint)

    def _schedule_paint(self) -> None:
        if self._paint_timer is None and not self._closing:
            self._paint_timer = self.set_timer(self.PAINT_INTERVAL, self._paint)

    def _paint(self) -> None:
        self._paint_timer = None
        if self._closing or self._pruning:
            return
        output = self._output()
        lines = ["(logs unavailable)"] if output is None else task_log_lines(output)
        # Append while the shown tail is still a prefix; rewrite when the
        # bounded log rolled over or a progress line was redrawn in place.
        if lines[: len(self._shown)] == self._shown:
            new = lines[len(self._shown) :]
        else:
            self._log_view.clear()
            new = lines
        if new:
            self._log_view.write(Text("\n".join(new)))
        self._shown = lines
        self.raw_text = output or ""
        self.update_header(self._title(None if output is None else len(lines)))
        if getattr(self._job, "status", "") != "running":
            self._detach()


class ComposerActions(Horizontal):
    """Wrap composer controls using their actual width, including centered layouts."""

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 93, "wrapped")
        self.set_class(event.size.width < 50, "compact")


class PromptInput(TextArea):
    """Main prompt input that collapses large pastes into a compact placeholder.

    Textual's single-line ``Input`` keeps only the *first line* of a paste, so a
    multi-line paste would silently lose everything after the first newline.
    Instead, a large paste (>= ``PASTE_MIN_CHARS`` chars or ``PASTE_MIN_NEWLINES``
    newlines) is stored in the app's :class:`PasteTracker` and shown inline as
    ``[paste #N +M lines]``; the placeholder is resolved back to the full text on
    submit (see :meth:`NovaApp.on_input_submitted`). Small pastes fall through to
    Textual's default behaviour.

    Reuses the same tracker/threshold/format helpers as the legacy prompt_toolkit
    input (:mod:`novacode_cli.input`) so both UIs behave identically.
    """

    # After the last Paste fragment, how long an in-progress paste stays "open"
    # for more fragments to merge into it. A single large paste is often split
    # by the terminal into several Paste events that can arrive hundreds of ms
    # apart, so this is generous — it does NOT block typing (that's the separate
    # key-drop window below) and is also ended early by any real keystroke.
    PASTE_MERGE_WINDOW = 1.5
    # How long stray per-character key events are dropped after a Paste fragment
    # (Windows terminals echo a paste as queued keystrokes). Short, so real
    # typing right after a paste is never swallowed.
    PASTE_KEYDROP_WINDOW = 0.05

    def __init__(self, *args, **kwargs) -> None:
        self._paste_tracker: PasteTracker | None = kwargs.pop("paste_tracker", None)
        self._on_large_paste = kwargs.pop("on_large_paste", None)
        # Called with the new ImageData when Ctrl+V finds an image on the
        # clipboard; returns the id to insert as a placeholder, or "" to
        # decline. Left unset, Ctrl+V is a plain text paste.
        self._on_clipboard_image = kwargs.pop("on_clipboard_image", None)
        super().__init__(*args, **kwargs)
        # On Windows terminals, pasting fires BOTH a Paste event AND individual
        # key events for each character.  We stop the Paste event, but the
        # keystrokes are already queued.  This flag drops them until the key-drop
        # window expires.
        self._paste_active = False
        self._keydrop_timer: Any = None
        # Identity-merge state for coalescing a fragmented paste: while a paste
        # is "open", later fragments are appended to this SAME paste id (one
        # block, one placeholder) instead of each becoming its own [paste #N].
        self._active_paste_id: str | None = None
        self._active_paste_ph: str = ""
        self._merge_timer: Any = None

    class Submitted(Message):
        """Posted when the user presses enter to send the prompt.

        ``TextArea`` has no Submitted message of its own (enter inserts a
        newline there), so the prompt defines one to keep the app-side
        contract identical to the old ``Input``-based widget.
        """

        def __init__(self, prompt_input: "PromptInput", value: str) -> None:
            self.input = prompt_input
            self.value = value
            super().__init__()

    class CommandCenterRequested(Message):
        """Open the session overview from an empty composer."""

    class HelpRequested(Message):
        """Open the shortcuts/command reference from an empty composer (?)."""

    @property
    def value(self) -> str:
        """Alias of ``text`` so callers written against ``Input`` still work."""
        return self.text

    @value.setter
    def value(self, new: str) -> None:
        self.text = new

    @property
    def cursor_position(self) -> int:
        """Cursor offset into ``text`` (``Input``-compatible).

        ``TextArea`` exposes a (row, column) ``cursor_location``; the palette
        and @-completion were written against a flat offset, so translate.
        """
        try:
            row, col = self.cursor_location
        except Exception:  # noqa: BLE001
            return len(self.text)
        lines = self.text.split("\n")[:row]
        return sum(len(line) + 1 for line in lines) + col

    @cursor_position.setter
    def cursor_position(self, offset: int) -> None:
        text = self.text
        offset = max(0, min(offset, len(text)))
        before = text[:offset]
        row = before.count("\n")
        col = offset - (before.rfind("\n") + 1)
        self.move_cursor((row, col))

    #: Earlier inputs kept for Up/Down (see :meth:`remember`).
    HISTORY_MAX = 500

    def remember(self, text: str) -> None:
        """Add a sent input to the Up/Down history (a repeat of the last is skipped)."""
        text = text.strip()
        history = self.__dict__.setdefault("_history", [])
        if text and (not history or history[-1] != text):
            history.append(text)
            del history[: -self.HISTORY_MAX]
        self._history_pos = None

    def load_history(self, entries: list[str]) -> None:
        """Seed the history with earlier sessions' inputs, oldest first."""
        self._history = [e for e in entries if e.strip()][-self.HISTORY_MAX :]
        self._history_pos = None

    def _show(self, text: str) -> None:
        self.text = text
        self.move_cursor(self.document.end)

    def _recall(self, step: int) -> bool:
        """Up (-1) / Down (+1): a queued message first, then earlier inputs.

        Up in an empty box while the agent works takes back the newest message
        it has not picked up yet (the app decides; Claude Code does the same).
        Otherwise Up steps back through earlier inputs, and Down steps forward to
        the text that was being typed. True when the key was used.
        """
        history = self.__dict__.setdefault("_history", [])
        position = getattr(self, "_history_pos", None)
        if step < 0:
            if position is None and not self.text.strip():
                pull = getattr(self.app, "_pull_queued_message", None)
                queued = pull() if pull is not None else None
                if queued:
                    self._show(queued)
                    return True
            if not history:
                return False
            if position is None:
                self._history_draft = self.text
                position = len(history)
            position = max(0, position - 1)
        else:
            if position is None:
                return False
            position += 1
            if position >= len(history):
                self._history_pos = None
                self._show(getattr(self, "_history_draft", ""))
                return True
        self._history_pos = position
        self._show(history[position])
        return True

    def _palette_open(self) -> bool:
        try:
            return bool(self.app.query_one("#cmdpalette").display)
        except Exception:  # noqa: BLE001 - no palette: no conflict
            return False

    async def _on_key(self, event: events.Key) -> None:
        if (
            event.key == "left"
            and not self.text
            and not self._palette_open()
            and not self._paste_active
        ):
            event.prevent_default()
            event.stop()
            self.post_message(self.CommandCenterRequested())
            return
        # "?" on an empty composer opens the command/shortcuts reference — the
        # gesture the modes line advertises. Mid-text "?" still types itself.
        if (
            event.key == "question_mark"
            and not self.text
            and not self._palette_open()
            and not self._paste_active
        ):
            event.prevent_default()
            event.stop()
            self.post_message(self.HelpRequested())
            return
        # Up on the first line / Down on the last: input history (and queued
        # messages). Inside multi-line text the arrows still move the cursor,
        # and the command palette keeps them while it is open.
        if event.key in ("up", "down") and not self._palette_open():
            row = self.cursor_location[0]
            edge = row == 0 if event.key == "up" else row == self.document.line_count - 1
            if edge and self._recall(-1 if event.key == "up" else 1):
                event.prevent_default()
                event.stop()
                return
            # Down on the last line with no history left: open the background
            # tasks panel when the summary line is on screen (the natural
            # "look down at what's running" gesture).
            if (
                event.key == "down"
                and edge
                and getattr(self.app, "tasks_bar_active", lambda: False)()
            ):
                event.prevent_default()
                event.stop()
                self.app.open_background_tasks()
                return
        # Enter sends by default; the app preference can switch to multiline
        # Enter with Ctrl+Enter to send. Shift+Enter always inserts a newline.
        submit_on_enter = getattr(self.app, "_submit_on_enter", True)
        if event.key == "ctrl+enter" or (event.key == "enter" and submit_on_enter):
            event.prevent_default()
            event.stop()
            self._end_paste_merge()
            self.post_message(self.Submitted(self, self.text))
            return
        if event.key in ("shift+enter", "ctrl+j") or (event.key == "enter" and not submit_on_enter):
            event.prevent_default()
            event.stop()
            self._end_paste_merge()
            self.insert("\n")
            return
        # ctrl+v: prefer a clipboard IMAGE, else fall back to a text paste.
        #
        # Intercepting here is necessary rather than optional: when this
        # ``_on_key`` does not stop the event, Textual never runs the ctrl+v
        # binding, so the built-in ``action_paste`` is unreachable either way.
        # Reading the clipboard is blocking, so it runs in a worker.
        if event.key == "ctrl+v":
            event.prevent_default()
            event.stop()
            self._end_paste_merge()
            self.run_worker(self._paste_clipboard(), group="clipboard")
            return
        # Drop ALL key events during the key-drop window. On Windows terminals,
        # pasting fires per-character keystrokes after the Paste event — the old
        # `len(event.key) == 1` filter was too narrow because some terminals send
        # the *entire pasted text* as a single key event (e.g. event.key == "use"),
        # which has len > 1 and was let through, duplicating the paste.
        if self._paste_active:
            return
        # A real keystroke means the paste burst is over — stop merging further
        # fragments into it so the next paste starts fresh.
        self._end_paste_merge()
        await super()._on_key(event)

    async def _paste_clipboard(self) -> None:
        """Paste a clipboard image if there is one, else the clipboard text.

        The image read is platform-specific and blocking (PIL / a subprocess),
        so it happens on a worker thread; the widget stays responsive for the
        fraction of a second that takes.
        """
        if self._on_clipboard_image is not None:
            try:
                image = await asyncio.to_thread(self._read_clipboard_image)
            except Exception:  # noqa: BLE001 — never break input over this
                image = None
            if image is not None:
                try:
                    image_id = self._on_clipboard_image(image)
                except Exception:  # noqa: BLE001
                    image_id = ""
                if image_id:
                    # Trailing space so typing continues after the placeholder.
                    self.insert(f"[{image_id}] ")
                    return
        # No image (or the app declined it): plain text paste.
        self.action_paste()

    @staticmethod
    def _read_clipboard_image() -> ImageData | None:
        """Read an image off the system clipboard, or ``None``.

        Imported lazily so Pillow is only pulled in when a paste actually asks
        for it — it is not needed on the import path of the TUI.
        """
        from novacode_cli.image_utils import get_clipboard_image

        return get_clipboard_image()

    def _on_paste(self, event: events.Paste) -> None:
        text = event.text
        # Blank this out before Input._on_paste runs (Textual calls _on_* handlers
        # for every class in the MRO). Without this, the parent inserts the text a
        # second time, producing duplicates like "useuse".
        event.text = ""
        event.stop()

        if not text:
            # An EMPTY paste is how a terminal reports Ctrl+V on an image: the
            # terminal owns ctrl+v, so the key never reaches ``_on_key``, and
            # with no text for it to paste it delivers an empty bracketed paste
            # (verified on Windows Terminal). Treat it as "look at the clipboard
            # for an image" — the only signal available on this path.
            # Guarded on the callback so a plain empty paste stays a no-op.
            if self._on_clipboard_image is not None:
                self.run_worker(self._paste_clipboard(), group="clipboard")
            return
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        tracker = self._paste_tracker

        if self._active_paste_id is not None and tracker is not None:
            # Continuation of a fragmented paste: append to the SAME paste so the
            # whole thing stays one block for the agent, and refresh the inline
            # placeholder's line count in place (same id, updated count).
            old_ph = self._active_paste_ph
            tracker.extend_paste(self._active_paste_id, normalized)
            full = tracker.get_paste(self._active_paste_id) or normalized
            new_ph = format_paste_placeholder(self._active_paste_id, full)
            if new_ph != old_ph and old_ph in self.text:
                self.text = self.text.replace(old_ph, new_ph, 1)
                self.move_cursor(self.document.end)
            self._active_paste_ph = new_ph
        elif tracker is not None and (
            len(normalized) >= PASTE_MIN_CHARS or normalized.count("\n") >= PASTE_MIN_NEWLINES
        ):
            # First fragment of a large paste: create the placeholder and open
            # the merge window so any trailing fragments fold into this one.
            paste_id = tracker.add_paste(normalized)
            placeholder = format_paste_placeholder(paste_id, normalized)
            self.insert(placeholder + " ")
            self._active_paste_id = paste_id
            self._active_paste_ph = placeholder
        else:
            # Small paste — won't fragment; insert literally, no merge needed.
            self.insert(normalized)

        # Drop the echo keystrokes for a short moment after each fragment.
        self._paste_active = True
        if self._keydrop_timer is not None:
            self._keydrop_timer.stop()
        self._keydrop_timer = self.set_timer(
            self.PASTE_KEYDROP_WINDOW, lambda: setattr(self, "_paste_active", False)
        )
        # Keep the paste "open" for more fragments; close it after a quiet gap.
        if self._merge_timer is not None:
            self._merge_timer.stop()
        self._merge_timer = self.set_timer(self.PASTE_MERGE_WINDOW, self._end_paste_merge)

    def _end_paste_merge(self) -> None:
        """Close the current paste so the next paste/fragment starts fresh.

        Logs the collapsed-paste note to the transcript once, with the FINAL
        merged size, so a fragmented paste shows a single accurate notice.
        """
        if self._merge_timer is not None:
            self._merge_timer.stop()
            self._merge_timer = None
        if self._active_paste_id is None:
            return
        if self._on_large_paste is not None and self._paste_tracker is not None:
            full = self._paste_tracker.get_paste(self._active_paste_id)
            if full is not None:
                self._on_large_paste(self._active_paste_ph, len(full))
        self._active_paste_id = None
        self._active_paste_ph = ""


# ---------------------------------------------------------------------------
# Question dock — keyboard-first answer picker for ask_user_question
# ---------------------------------------------------------------------------

#: Label of the always-present final row: answer in free text instead.
CUSTOM_ANSWER_LABEL = "Type your own answer"

#: Keyboard legend: the key names brighter than their explanations, matching the
#: footer style. Assembled as ``Content`` rather than a markup string because a
#: plain ``str`` handed to ``Static`` is parsed as markup, and markup rejects a
#: ``$variable`` style value (it raised "Expected markup value"). No user text is
#: interpolated, so this stays a literal.
_HINTS = Content.assemble(
    ("↑↓", "$text"),
    (" select    ", "$text-muted"),
    ("enter", "$text"),
    (" confirm    ", "$text-muted"),
    ("esc", "$text"),
    (" dismiss", "$text-muted"),
)


def _choices_from(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Answer rows from an ``ask_user_question`` interrupt payload.

    Prefers the structured ``choices`` list and falls back to the flat
    ``options`` strings, which is all the remote bridges, the cowork server and
    any older caller send. ``display`` is the answer to hand back: it is the
    exact string the flat form carries, so the tool's ``value_map`` resolves a
    selection from any surface the same way.
    """
    raw = payload.get("choices")
    if isinstance(raw, list) and raw:
        rows: list[dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or item.get("value") or "")
            if not label:
                continue
            rows.append(
                {
                    "label": label,
                    "description": str(item.get("description") or ""),
                    "display": str(item.get("display") or label),
                }
            )
        if rows:
            return rows
    return [
        {"label": str(opt), "description": "", "display": str(opt)}
        for opt in (payload.get("options") or [])
    ]


class QuestionDock(Vertical):
    """A docked, keyboard-first answer list for an ``ask_user_question`` interrupt.

    Lives inside ``#prompt-dock`` and is revealed by :meth:`activate` instead of
    being pushed as a screen, so the transcript stays visible and the footer
    keeps a single layout. The agent keeps running underneath; only the dock
    takes the keyboard while a question is open.

    Rows are plain ``Static`` children coloured by CSS classes. Nothing is built
    from a markup string, so an option containing ``[`` cannot be parsed as
    markup and crash the render — the hazard ``QuestionModal`` had to work
    around by building a ``Text``.

    The result is announced as an :class:`Answered` or :class:`Dismissed`
    message rather than returned, because a docked widget is not a screen and
    has no ``dismiss``.
    """

    #: Focus is *dynamic*, not static. A permanently focusable widget inside
    #: ``#prompt-dock`` competes with ``#prompt`` for the initial focus and
    #: silently broke the ``/wiki`` path (measured: ``test_tui_wiki_screen``
    #: passes with this False, fails with it True). So the dock is only a focus
    #: stop while a question is actually open — see :meth:`activate`.
    can_focus = False

    class Answered(Message):
        """The user confirmed an answer."""

        def __init__(self, answer: str, selected_index: int | None) -> None:
            """Record the answer and where it came from.

            Args:
                answer: The answer to hand back to the tool.
                selected_index: Position among the listed options, or ``None``
                    for a free-text answer.
            """
            super().__init__()
            self.answer = answer
            self.selected_index = selected_index

    class Dismissed(Message):
        """The user dismissed the question instead of answering."""

    def __init__(self, **kwargs: Any) -> None:
        """Build an inert, empty dock; :meth:`activate` fills it."""
        # **kwargs so compose() can pass id=/classes= through to Widget.
        super().__init__(**kwargs)
        self._choices: list[dict[str, str]] = []
        self._rows: list[Vertical] = []
        self._index = 0
        self._custom = False

    def compose(self) -> ComposeResult:
        """Build the dock once; :meth:`populate` fills and rebuilds the rows."""
        yield Static("", id="question-context")
        yield Static("", id="question-text")
        yield Vertical(id="question-options")
        yield Input(placeholder="Type your answer…", id="question-input")
        yield Static(_HINTS, id="question-hints")

    # ── show / hide ────────────────────────────────────────────────────────

    def activate(self, payload: dict[str, Any]) -> None:
        """Fill the dock, reveal it, and hand it the keyboard."""
        self.populate(payload)
        self.can_focus = True
        self.add_class("active")
        self.focus()

    def deactivate(self) -> None:
        """Hide the dock and stop it competing for focus again."""
        self.remove_class("active")
        self.can_focus = False
        self._custom = False

    # ── populating ─────────────────────────────────────────────────────────

    def populate(self, payload: dict[str, Any]) -> None:
        """Fill the dock from an interrupt payload and select the first row."""
        payload = payload or {}
        self._choices = _choices_from(payload)
        self._index = 0
        self._custom = False

        context = str(payload.get("context") or "")
        ctx_row = self.query_one("#question-context", Static)
        ctx_row.display = bool(context)
        ctx_row.update(Text(context))

        question = str(payload.get("question") or payload.get("prompt") or "")
        self.query_one("#question-text", Static).update(Text(question))

        self.query_one("#question-options", Vertical).remove_class("hidden")
        field = self.query_one("#question-input", Input)
        field.remove_class("active")
        field.value = ""
        self._build_rows()

    def _make_row(self, number: int, label: str, description: str) -> Vertical:
        """One option: the numbered label, with its description indented below."""
        children: list[Static] = [Static(Text(f"{number}. {label}"), classes="q-label")]
        if description:
            children.append(Static(Text(description), classes="q-desc"))
        return Vertical(*children, classes="question-option")

    def _build_rows(self) -> None:
        container = self.query_one("#question-options", Vertical)
        container.remove_children()
        rows = [
            self._make_row(n, choice["label"], choice["description"])
            for n, choice in enumerate(self._choices, start=1)
        ]
        # The free-text row lives here, not in the tool: ask_user_question's
        # docstring promises an automatic "Other" option but never adds one, so
        # the widget owns it and every surface gets it.
        rows.append(
            self._make_row(
                len(self._choices) + 1,
                CUSTOM_ANSWER_LABEL,
                "Skip the list and answer in your own words.",
            )
        )
        self._rows = rows
        container.mount(*rows)
        self._sync_selection()

    def _sync_selection(self) -> None:
        for i, row in enumerate(self._rows):
            row.set_class(i == self._index, "selected")
        if 0 <= self._index < len(self._rows):
            # Keeps the highlighted row visible when the list overflows.
            self._rows[self._index].scroll_visible()

    @property
    def _on_custom_row(self) -> bool:
        return self._index == len(self._choices)

    def _move(self, delta: int) -> None:
        if not self._rows:
            return
        self._index = (self._index + delta) % len(self._rows)
        self._sync_selection()

    # ── custom answer ──────────────────────────────────────────────────────

    def _begin_custom(self) -> None:
        """Swap the list for the inline free-text field.

        No seed character: assigning ``Input.value`` selects the whole string
        (applied asynchronously, so it lands after any synchronous collapse) and
        the next keystroke then *replaces* rather than appends — measured,
        typing "use" one key at a time yielded "se". Typing therefore starts
        from an empty field, after the user has chosen this row, which is also
        what the reference interaction describes.
        """
        self._custom = True
        self.query_one("#question-options", Vertical).add_class("hidden")
        field = self.query_one("#question-input", Input)
        field.add_class("active")
        field.focus()

    def _return_to_list(self) -> None:
        """Back out of the free-text field and refocus the list."""
        self._custom = False
        field = self.query_one("#question-input", Input)
        field.remove_class("active")
        field.value = ""
        self.query_one("#question-options", Vertical).remove_class("hidden")
        self.focus()

    def _confirm(self) -> None:
        if not self._rows:
            return
        if self._on_custom_row:
            self._begin_custom()
            return
        self.post_message(self.Answered(self._choices[self._index]["display"], self._index))

    # ── keys ───────────────────────────────────────────────────────────────

    def on_key(self, event: events.Key) -> None:
        """Own up/down/enter/escape while the list has focus.

        Every branch stops the event *and* calls ``prevent_default``. The app
        binds escape to ``cancel_turn`` (see ``NovaApp.BINDINGS``), so without
        both, dismissing a question would cancel the whole turn.
        """
        key = event.key

        if self._custom:
            if key == "escape":
                event.stop()
                event.prevent_default()
                self._return_to_list()
            return

        if key in ("up", "down"):
            event.stop()
            event.prevent_default()
            self._move(-1 if key == "up" else 1)
        elif key == "enter":
            event.stop()
            event.prevent_default()
            self._confirm()
        elif key == "escape":
            event.stop()
            event.prevent_default()
            self.post_message(self.Dismissed())
        elif key.isdigit() and key != "0":
            # Direct pick, keeping the affordance QuestionModal had. A digit that
            # lands on the custom row only moves the selection; the next enter
            # opens the field.
            index = int(key) - 1
            if index < len(self._rows):
                self._index = index
                self._sync_selection()
                if not self._on_custom_row:
                    self._confirm()
        # Printable letters are deliberately ignored here: free text is entered
        # after choosing the "Type your own answer" row, so a stray keystroke on
        # the list cannot silently discard the options.

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Answer with the typed text, or fall back to the list if it is empty."""
        text = event.value.strip()
        if not text:
            self._return_to_list()
            return
        self.post_message(self.Answered(text, None))


class TuiInitRenderer:
    """Adapter implementing ``InitRenderer`` for the Textual TUI path.

    The exploration prompt streams through the TUI's native chat.
    """

    def __init__(self, app: NovaApp) -> None:
        self._app = app

    def emit(self, event) -> None:
        """Pipeline progress event — no-op."""
        pass

    def result(self, result) -> None:
        """Log the final pipeline outcome."""
        if not result.ok and result.message:
            self._app._log(Text(result.message, style=themed("warning")))

    async def run_exploration(
        self,
        project_root: Path,
        nova_md_path: Path,
        agent,
        session_state,
        assistant_id: str,
        token_tracker,  # noqa: ARG002
    ) -> None:
        """Stream the exploration prompt through the TUI."""
        from novacode_cli.prompts import render_template

        prompt = render_template(
            "init_exploration.jinja",
            project_root=str(project_root),
            nova_md_path=str(nova_md_path),
        )
        prev = session_state.auto_approve
        session_state.auto_approve = True
        try:
            await self._app._stream_prompt(prompt)
        finally:
            session_state.auto_approve = prev


class ImageReadCard(Static):
    """An image the agent just read: one dim line, click/Enter to inspect."""

    can_focus = True
    BINDINGS: ClassVar = [("enter", "inspect", "View image")]
    DEFAULT_CSS = """
    ImageReadCard {
        height: auto; padding: 0 0 0 2; margin-bottom: 1;
        color: $text-muted; background: transparent;
    }
    ImageReadCard:hover, ImageReadCard:focus { background: $surface; color: $accent; }
    """

    def __init__(self, path: str, media_type: str = "") -> None:
        self.image_path = path
        super().__init__(
            f"Image read: {path} — click to inspect", classes="image-read", markup=False
        )
        self.tooltip = "Inspect the image the agent read"

    def on_click(self, event: events.Click) -> None:
        """Open the preview without triggering transcript click handlers."""
        event.stop()
        self.action_inspect()

    def action_inspect(self) -> None:
        cast("NovaApp", self.app)._open_image_preview(self.image_path)


class SubagentStatus(Static):
    """A compact local dispatch row that opens its live activity preview."""

    can_focus = True
    BINDINGS: ClassVar = [("enter", "preview", "View activity")]
    DEFAULT_CSS = """
    SubagentStatus { height: auto; }
    SubagentStatus:hover, SubagentStatus:focus { background: $surface; }
    """

    def __init__(self, task_id: str) -> None:
        """Bind the status row to one dispatch's preview."""
        super().__init__(classes="subagent-inline", markup=False)
        self.task_id = task_id
        self.tooltip = "View subagent activity · click or Enter"

    def on_click(self, event: events.Click) -> None:
        """Open this dispatch without triggering transcript click handlers."""
        event.stop()
        self.action_preview()

    def action_preview(self) -> None:
        """Open the same activity screen used by remote subagents."""
        cast("NovaApp", self.app)._open_subagent_preview(self.task_id)


class SubagentsDock(Vertical):
    """The dynamic-subagents panel: phases beside their tasks, while they run.

    Owns its own click handling rather than adding branches to the app's global
    click walk: a click on a phase line folds that phase, a click on a task opens
    its preview, a click anywhere else folds the whole panel. Row coordinates are
    the dock's, so the header occupies line 0 and the rendered table starts at
    line 1.
    """

    def on_click(self, event: events.Click) -> None:
        """Delegate the click to the app, which owns the row map."""
        handler = getattr(self.app, "_on_subagents_click", None)
        if handler is not None:
            body = self.query_one("#subagents-body")
            handler(event.screen_y - body.region.y + 1, event.screen_x - body.region.x)
