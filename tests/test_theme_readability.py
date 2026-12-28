"""Inline code remains readable in restored replies and every shipped palette."""

import pytest
from rich.console import Console
from rich.style import Style
from textual.theme import BUILTIN_THEMES

from novacode_cli.tui.palette import _hex, apply_markdown_theme, markdown_styles, palette_for
from novacode_cli.tui.themes import NOVA_EXTRA_THEMES, NOVA_LIGHT_THEMES
from novacode_cli.tui.widgets import NOVA_MATRIX, NOVA_TOKYO_NIGHT, CachedMarkdown
from tests.test_tui_app import _disable_live_update_checks  # noqa: F401


def _luminance(color):
    values = color.get_truecolor()
    channels = [v / 3294.6 if v <= 10 else ((v / 255 + 0.055) / 1.055) ** 2.4 for v in values]
    return sum(v * weight for v, weight in zip(channels, (0.2126, 0.7152, 0.0722)))


@pytest.mark.parametrize(
    "theme",
    [
        *{**BUILTIN_THEMES, **{theme.name: theme for theme in NOVA_LIGHT_THEMES}}.values(),
        NOVA_TOKYO_NIGHT, NOVA_MATRIX, *NOVA_EXTRA_THEMES,
    ],
    ids=lambda t: t.name,
)
def test_code_is_readable_and_transcript_content_survives(theme):
    console = Console(width=100, color_system="truecolor")
    apply_markdown_theme(console, theme)
    reply = CachedMarkdown(
        "File `src/auth.py` uses `/api/tags`.\n\n| File | Purpose |\n| --- | --- |\n| `config.py` | Setup |"
    )
    segments = list(console.render(reply))
    text = "".join(s.text for s in segments)
    for needle in ("src/auth.py", "/api/tags", "config.py"):
        assert needle in text
        chip = next(s for s in segments if needle in s.text)
        assert chip.style.color and chip.style.bgcolor
        a, b = sorted((_luminance(chip.style.color), _luminance(chip.style.bgcolor)))
        assert (b + 0.05) / (a + 0.05) >= 4.5


def test_css_colors_and_alpha_are_resolved_without_gray_fallback():
    assert _hex("ansi_blue") == "#000080"
    assert _hex("ansi_default", "#ffffff") == "#ffffff"
    assert _hex("rgb(10,20,30)") == "#0a141e"
    assert _hex("rgb(10, 20, 30)") == "#0a141e"
    assert _hex("rgba(255,255,255,0.5)", background="#000000") == "#7f7f7f"
    assert _hex("#ffffff 50%", background="#000000") == "#7f7f7f"


def test_cached_reply_recolors_at_same_width_after_theme_switch():
    console = Console(width=100, color_system="truecolor")
    reply = CachedMarkdown("Use `auth.py`\n\n## Findings")
    apply_markdown_theme(console, NOVA_TOKYO_NIGHT)
    before = list(console.render(reply))
    first_cache = reply._cache_segments
    assert list(console.render(reply)) == before
    assert reply._cache_segments is first_cache
    apply_markdown_theme(console, NOVA_MATRIX)
    after = list(console.render(reply))
    assert before != after
    expected = Style.parse(markdown_styles(palette_for(NOVA_MATRIX))["markdown.code"])
    assert next(s for s in after if "auth.py" in s.text).style.color == expected.color


def test_nova_registers_extra_themes_and_light_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    from novacode_cli.config.nova_config import NovaConfig
    from novacode_cli.tui.app import NovaApp

    monkeypatch.setattr(NovaConfig, "__init__", lambda self: None)
    monkeypatch.setattr(NovaConfig, "get", lambda self, key: None)
    app = NovaApp.__new__(NovaApp)
    app._home_style = "dashboard"
    registered = []
    monkeypatch.setattr(NovaApp, "register_theme", lambda self, theme: registered.append(theme))
    monkeypatch.setattr(NovaApp, "theme", "tokyo-night")
    app._apply_saved_theme()
    assert {"nova-obsidian", "nova-editorial"} <= {theme.name for theme in NOVA_EXTRA_THEMES}
    assert all(theme in registered for theme in (*NOVA_EXTRA_THEMES, *NOVA_LIGHT_THEMES))
    assert len({theme.background for theme in NOVA_EXTRA_THEMES}) == len(NOVA_EXTRA_THEMES)


@pytest.mark.asyncio
async def test_extra_themes_apply_in_the_live_tui_and_persist(tmp_path):
    from novacode_cli.config.nova_config import NovaConfig
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.workspace_approval import WorkspaceApprovalApp
    from novacode_cli.ui.ui_elements import TokenTracker
    from tests.test_tui_app import _SS, _FakeAgent

    NovaConfig().set("theme", "nova-paper")
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(120, 40)) as pilot:
        assert app.theme == "nova-paper"
        for theme in (*NOVA_EXTRA_THEMES, *NOVA_LIGHT_THEMES):
            app.theme = theme.name
            await pilot.pause()
            assert app.screen.styles.background.hex.lower() == theme.background
    approval = WorkspaceApprovalApp(tmp_path)
    assert approval.theme == "nova-paper"


@pytest.mark.parametrize(
    "theme", [*NOVA_EXTRA_THEMES, *NOVA_LIGHT_THEMES], ids=lambda t: t.name
)
def test_every_nova_theme_keeps_text_and_status_words_readable(theme):
    """Body text, secondary text and status colours all clear WCAG's 4.5:1.

    Status colours are read as words ("no sandbox", warnings, mode names); in
    the softened light themes they had fallen to 1.2-2.6:1.
    """
    from novacode_cli.tui.themes import READABLE, contrast

    colors = {
        "foreground": theme.foreground,
        "muted": theme.variables["text-muted"],
        **{key: getattr(theme, key) for key in ("primary", "accent", "success", "warning", "error")},
    }
    low = {
        key: round(contrast(value, theme.background), 2)
        for key, value in colors.items()
        if contrast(value, theme.background) < READABLE
    }
    assert not low, f"{theme.name} below {READABLE}:1 on its background: {low}"


def test_code_blocks_sit_on_the_theme_surface_with_matching_tokens():
    """Not Monokai's olive-black box on every theme, and dark tokens on light themes."""
    paper = next(theme for theme in NOVA_EXTRA_THEMES if theme.name == "nova-paper")
    for theme, dark in ((NOVA_TOKYO_NIGHT, True), (paper, False)):
        console = Console(width=80, color_system="truecolor")
        apply_markdown_theme(console, theme)
        segments = list(console.render(CachedMarkdown("```python\nreturn value\n```")))
        surface = Style.parse(markdown_styles(palette_for(theme))["markdown.code_block"]).bgcolor
        token = next(s for s in segments if s.text.strip() == "return")
        assert token.style.bgcolor == surface
        assert (_luminance(token.style.color) > 0.3) is dark


def test_headings_are_not_underlined_like_links():
    styles = markdown_styles(palette_for(NOVA_TOKYO_NIGHT))
    assert "underline" not in styles["markdown.h1"] + styles["markdown.h2"]


def test_tui_text_styles_use_tone_words_not_fixed_colours():
    """A literal ``"red"`` or ``"#f7768e"`` in a Rich style ignores ``/theme``.

    Write ``themed("bold error")`` instead (tones: error, warning, success,
    primary, accent, muted, text, faint). Brand colours (Discord, Telegram, the
    macOS window dots) are fixed on purpose and are not flagged.
    """
    import ast
    from pathlib import Path

    fixed = {
        "red", "green", "yellow", "blue", "cyan", "magenta",
        "bright_red", "bright_green", "bright_yellow", "bright_blue", "bright_cyan",
        "bright_magenta", "#f7768e", "#e0af68", "#9ece6a", "#73daca", "#7aa2f7", "#bb9af7",
    }

    def literals(expr):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            yield expr
        elif isinstance(expr, ast.IfExp):
            yield from literals(expr.body)
            yield from literals(expr.orelse)

    root = Path(__file__).resolve().parents[1] / "novacode_cli" / "tui"
    found = []
    for path in sorted(root.rglob("*.py")):
        if path.name in {"palette.py", "themes.py"}:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            slots = [kw.value for kw in node.keywords if kw.arg == "style"]
            index = {"Text": 1, "append": 1, "stylize": 0}.get(name)
            if index is not None and len(node.args) > index:
                slots.append(node.args[index])
            if name == "assemble":
                slots += [a.elts[1] for a in node.args if isinstance(a, ast.Tuple) and len(a.elts) == 2]
            for slot in slots:
                for literal in literals(slot):
                    if fixed & {word.lower() for word in literal.value.split()}:
                        found.append(f"{path.name}:{literal.lineno} {literal.value!r}")
    assert not found, "fixed colours in TUI text styles:\n" + "\n".join(found)


def test_themed_follows_the_active_theme():
    from novacode_cli.tui.palette import themed

    assert themed("bold error") == "bold #f7768e"  # outside an app: tokyo-night
    assert themed("dim italic") == "dim italic"


@pytest.mark.asyncio
async def test_themed_uses_the_running_apps_theme():
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.palette import themed
    from novacode_cli.ui.ui_elements import TokenTracker
    from tests.test_tui_app import _SS, _FakeAgent

    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(), backend=None,
        token_tracker=TokenTracker(), image_tracker=None, model_name="m",
    )
    paper = next(theme for theme in NOVA_EXTRA_THEMES if theme.name == "nova-paper")
    async with app.run_test(size=(100, 30)) as pilot:
        app.theme = "nova-paper"
        await pilot.pause()
        assert themed("bold error") == f"bold {paper.error.lower()}"


@pytest.mark.asyncio
async def test_theme_picker_previews_on_highlight_and_escape_restores():
    from textual.widgets import OptionList

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.screens import ThemeScreen
    from novacode_cli.ui.ui_elements import TokenTracker
    from tests.test_tui_app import _SS, _FakeAgent

    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(), backend=None,
        token_tracker=TokenTracker(), image_tracker=None, model_name="m",
    )
    async with app.run_test(size=(110, 50)) as pilot:
        start = app.theme
        screen = ThemeScreen()
        app.push_screen(screen)
        await pilot.pause()
        names = screen._theme_names
        assert names[0].startswith("nova-") or names[0] in {"tokyo-night", "matrix"}
        assert not app.available_themes[names[-1]].dark  # light themes come last
        target = next(name for name in names if name != start)
        screen.query_one("#theme-list", OptionList).highlighted = names.index(target)
        await pilot.pause(0.3)
        assert app.theme == target  # previewed, not yet kept
        await pilot.press("escape")
        await pilot.pause()
        assert app.theme == start


def test_user_theme_files_load_and_bad_ones_are_skipped(tmp_path):
    from novacode_cli.tui.themes import user_themes

    (tmp_path / "midnight.toml").write_text(
        'name = "midnight"\ndark = true\nprimary = "#7aa2f7"\nbackground = "#10111a"\n'
        'unknown = 1\n\n[variables]\ntext-muted = "#8089b0"\n',
        encoding="utf-8",
    )
    (tmp_path / "broken.toml").write_text("name = ", encoding="utf-8")
    (tmp_path / "nameless.toml").write_text('primary = "#ffffff"\n', encoding="utf-8")
    themes = user_themes(tmp_path)
    assert [theme.name for theme in themes] == ["midnight"]
    assert themes[0].variables["text-muted"] == "#8089b0"
    assert user_themes(tmp_path / "missing") == []
