"""Nova's additional palettes, available through /themes."""

from dataclasses import replace
from pathlib import Path

from textual.color import Color
from textual.theme import BUILTIN_THEMES, Theme

#: WCAG's bar for body text. Status words (warnings, "no sandbox", mode names)
#: are read as text, so they meet it too.
READABLE = 4.5


def contrast(foreground: str, background: str) -> float:
    """WCAG contrast ratio between two ``#rrggbb`` colours (1 to 21)."""

    def luminance(color: str) -> float:
        rgb = Color.parse(color).rgb
        # sRGB to linear light, per WCAG 2.
        linear = [c / 3294.6 if c <= 10 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb]  # noqa: PLR2004
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    a, b = sorted((luminance(foreground), luminance(background)))
    return (b + 0.05) / (a + 0.05)


def readable(color: str, background: str, ratio: float = READABLE) -> str:
    """*color*, darkened toward black only as far as it takes to read on *background*."""
    if contrast(color, background) >= ratio:
        return color
    base, black = Color.parse(color), Color(0, 0, 0)
    for step in range(1, 101):
        darker = base.blend(black, step / 100).hex
        if contrast(darker, background) >= ratio:
            return darker
    return black.hex


def _soften(name: str, canvas: str, surface: str, panel: str, muted: str) -> Theme:
    """A built-in light theme on Nova's softer surfaces, its colours kept readable.

    The built-ins pair bright accents with near-white canvases. On these darker
    canvases the same yellow and green fell to 1.2-2.6:1, so each colour is
    darkened just enough to read on the panel, the darkest surface.
    """
    theme = BUILTIN_THEMES[name]
    fix = {
        key: readable(value, panel)
        for key in ("primary", "accent", "success", "warning", "error")
        if (value := getattr(theme, key))
    }
    return replace(
        theme,
        background=canvas,
        surface=surface,
        panel=panel,
        foreground=readable(theme.foreground or "#302b27", panel),
        variables={**theme.variables, "text-muted": muted},
        **fix,
    )


# Keep the saved theme names and their accents, with softer workspace surfaces.
NOVA_LIGHT_THEMES = tuple(
    _soften(name, canvas, surface, panel, muted)
    for name, canvas, surface, panel, muted in (
        ("textual-light", "#dcd7cf", "#d3ccc2", "#c9c0b5", "#5e564e"),
        ("catppuccin-latte", "#dde1ea", "#d3d9e5", "#c8cfdf", "#525d76"),
        ("solarized-light", "#f0e7d2", "#e8dec6", "#e4d7bc", "#536369"),
        ("rose-pine-dawn", "#f1e8e0", "#eaded6", "#e2d4cc", "#665c72"),
        ("atom-one-light", "#e9e5dd", "#ded9cf", "#d4cec3", "#5c5851"),
    )
    if name in BUILTIN_THEMES
)

NOVA_EXTRA_THEMES = (
    Theme(
        name="nova-signal",
        primary="#f4723f",
        secondary="#c4bbb5",
        accent="#f4723f",
        success="#f4723f",
        warning="#f4723f",
        error="#f4723f",
        background="#141414",
        foreground="#f2eeeb",
        surface="#1c1c1c",
        panel="#222222",
        boost="#292929",
        dark=True,
        variables={"text-muted": "#afa6a0", "border": "#514b47"},
    ),
    Theme(
        name="nova-classic",
        primary="#35eee4",
        secondary="#219c98",
        accent="#35eee4",
        success="#63d9b1",
        warning="#ecc77c",
        error="#ff8282",
        background="#030b0c",
        foreground="#d8eeeb",
        surface="#071718",
        panel="#09282b",
        boost="#0c3437",
        dark=True,
        variables={"text-muted": "#7dacab", "border": "#176264"},
    ),
    Theme(
        name="nova-synthwave",
        primary="#ff79d7",
        secondary="#a18bff",
        accent="#54f5ef",
        success="#75f6b5",
        warning="#ffd580",
        error="#ff607f",
        background="#130d24",
        foreground="#f4eaff",
        surface="#201431",
        panel="#2b1d42",
        boost="#35244f",
        dark=True,
        variables={"text-muted": "#b7a4cc", "border": "#7751a8"},
    ),
    Theme(
        name="nova-aurora",
        primary="#80eed7",
        secondary="#83aaff",
        accent="#c6a0ff",
        success="#a9e998",
        warning="#f5d390",
        error="#ff869f",
        background="#09191c",
        foreground="#def5ef",
        surface="#10272c",
        panel="#16353a",
        boost="#1d3e42",
        dark=True,
        variables={"text-muted": "#8db9b1", "border": "#397d79"},
    ),
    Theme(
        name="nova-ember",
        primary="#ffbc75",
        secondary="#e89b83",
        accent="#f5de9e",
        success="#b8d89b",
        warning="#ffce66",
        error="#ff7f7f",
        background="#1c110f",
        foreground="#fae8d8",
        surface="#2b1c18",
        panel="#38251f",
        boost="#452e25",
        dark=True,
        variables={"text-muted": "#c6a18e", "border": "#9c6243"},
    ),
    Theme(
        name="nova-abyss",
        primary="#81bcff",
        secondary="#91a2ff",
        accent="#ffe09a",
        success="#84e3c7",
        warning="#ffcb80",
        error="#ff8299",
        background="#070f1d",
        foreground="#e0eaff",
        surface="#111f33",
        panel="#192b43",
        boost="#223651",
        dark=True,
        variables={"text-muted": "#94accb", "border": "#43628b"},
    ),
    Theme(
        name="nova-paper",
        primary="#784633",
        secondary="#506556",
        accent="#4e577f",
        success="#346146",
        warning="#805519",
        error="#a13737",
        background="#f6f0e4",
        foreground="#302b27",
        surface="#eee4d3",
        panel="#e7dbc7",
        boost="#dfd0b8",
        dark=False,
        variables={"text-muted": "#706355", "border": "#ab9478"},
    ),
    Theme(
        name="nova-obsidian",
        primary="#e3b489",
        secondary="#6e7781",
        accent="#e3b489",
        success="#a9ba9b",
        warning="#e3b489",
        error="#e39292",
        background="#0e1112",
        foreground="#e8dfd5",
        surface="#171a1b",
        panel="#1d2022",
        boost="#25292b",
        dark=True,
        variables={"text-muted": "#7d8791", "border": "#e3b489"},
    ),
    Theme(
        name="nova-editorial",
        primary="#8c3b3b",
        secondary="#5e5473",
        accent="#8c3b3b",
        success="#5e5473",
        warning="#805019",
        error="#9a3737",
        background="#fdf6e9",
        foreground="#2b2927",
        surface="#efe0c5",
        panel="#efe0c5",
        boost="#e7d6b8",
        dark=False,
        variables={"text-muted": "#6f685f", "border": "#8c3b3b", "nova-activity": "#5e5473"},
    ),
)


#: Keys a theme file may set; anything else is ignored.
_THEME_KEYS = (
    "name", "dark", "primary", "secondary", "accent", "success", "warning", "error",
    "background", "foreground", "surface", "panel", "boost", "variables",
)


def user_themes(directory: Path | None = None) -> list[Theme]:
    """Themes from ``~/.nova/themes/*.toml``, one per file, listed in ``/theme``.

    A file holds the same fields as Nova's own themes::

        name = "midnight"
        dark = true
        primary = "#7aa2f7"
        background = "#10111a"
        foreground = "#d0d6f0"

        [variables]
        text-muted = "#8089b0"

    A file that does not parse, or lacks a name or a primary colour, is skipped.
    """
    import logging
    import tomllib

    if directory is None:
        from novacode_cli.config.config import settings

        directory = Path(settings.user_deepagents_dir) / "themes"
    if not directory.is_dir():
        return []
    themes = []
    for path in sorted(directory.glob("*.toml")):
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            themes.append(Theme(**{key: data[key] for key in _THEME_KEYS if key in data}))
        except (OSError, ValueError, TypeError, tomllib.TOMLDecodeError) as exc:
            logging.getLogger(__name__).warning("Skipping theme %s: %s", path.name, exc)
    return themes
