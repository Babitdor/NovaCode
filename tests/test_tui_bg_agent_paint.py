"""Ctrl+B agent cards must stay cheap while tokens stream."""

from rich.text import Text
from textual.geometry import Size

from novacode_cli.tui.app import _split_reasoning
from novacode_cli.tui.output_body import OutputBody


def test_reasoning_tokens_are_held_and_cut_between_words():
    assert _split_reasoning("short tokens") == ("", "short tokens")
    ready, rest = _split_reasoning("word " * 200 + "tail")
    assert ready.endswith("word")
    assert rest == "tail"
    assert _split_reasoning("x" * 700) == ("x" * 700, "")


def test_height_probe_at_another_width_keeps_prepared_rows():
    body = OutputBody(wrap=True, highlighter=None)
    body.replace_lines([Text("word " * 30), Text("short")])
    size = Size(40, 10)
    rows = body.get_content_height(size, size, 40)
    prepared = body._rows

    assert body.get_content_height(size, size, 20) > rows
    assert body._rows is prepared
    assert body._row_width == 40
