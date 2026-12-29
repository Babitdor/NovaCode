"""A theme change must not leave the next new widget re-parsing every CSS source."""

from __future__ import annotations

from typing import Any

import pytest
import textual.css.stylesheet
from textual.widgets import Static

from novacode_cli.tui.app import NovaApp
from novacode_cli.ui.ui_elements import TokenTracker
from tests.test_tui_app import _SS, _disable_live_update_checks, _FakeAgent  # noqa: F401


class _NewWidget(Static):
    DEFAULT_CSS = "_NewWidget { height: 1; }"


@pytest.mark.asyncio
async def test_new_widget_after_theme_change_parses_only_its_own_css(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="test-model",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        app.theme = "textual-light"
        await pilot.pause()
        assert app.stylesheet.rules

        parsed: list[object] = []
        original = textual.css.stylesheet.parse

        def counting(*args: Any, **kwargs: Any) -> Any:
            parsed.append(args[2])
            return original(*args, **kwargs)

        monkeypatch.setattr(textual.css.stylesheet, "parse", counting)
        await app.mount(_NewWidget())
        await pilot.pause()

        assert len(parsed) == 1, parsed
