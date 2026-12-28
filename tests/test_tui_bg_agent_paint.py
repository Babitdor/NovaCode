"""Ctrl+B agent cards must stay cheap while tokens stream."""

from novacode_cli.tui.app import _split_reasoning


def test_reasoning_tokens_are_held_and_cut_between_words():
    assert _split_reasoning("short tokens") == ("", "short tokens")
    ready, rest = _split_reasoning("word " * 200 + "tail")
    assert ready.endswith("word")
    assert rest == "tail"
    assert _split_reasoning("x" * 700) == ("x" * 700, "")

