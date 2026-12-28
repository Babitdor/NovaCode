"""Long turns must not grow display memory or copy full streams for each frame."""

from types import SimpleNamespace

import pytest
from tests.test_tui_app import _disable_live_update_checks  # noqa: F401
from rich.text import Text
from textual.app import App
from textual.containers import VerticalScroll

from novacode_cli import ui_events as ev
from novacode_cli.tui import app as app_module
from novacode_cli.tui.app import NovaApp
from novacode_cli.tui.widgets import ChatMessage, OutputLog


async def test_transcript_byte_budget_preserves_active_content(monkeypatch):
    monkeypatch.setattr(app_module, "_MAX_TRANSCRIPT_CHARS", 10_000)
    monkeypatch.setattr(app_module, "_TRANSCRIPT_CHARS_LOW_WATER", 6_000)

    class TranscriptApp(App):
        def compose(self):
            yield VerticalScroll(id="transcript")

    app = TranscriptApp()
    async with app.run_test() as pilot:
        tr = app.query_one("#transcript")
        active = ChatMessage(Text("Live"), "nova")
        active.update_body(Text("p" * 2000))
        await tr.mount(active)
        history = []
        for index in range(8):
            output = OutputLog()
            output.write(f"{index}:" + "x" * 1800)
            history.append(output)
            await tr.mount(output)
        await pilot.pause()
        state = SimpleNamespace(
            _transcript=lambda: tr,
            _stream_msg=active,
            _reason_msg=None,
            _tool_group=None,
            _tool_components={},
            _subagent_widgets={},
            _last_tool=None,
        )
        NovaApp._prune_transcript(state)
        await pilot.pause()
        assert active in tr.children
        assert history[-1] in tr.children
        assert len(tr.children) < 8  # count limit alone would retain all of them
        retained = len(active.raw_text) + sum(log._output_chars for log in history)
        assert retained <= app_module._TRANSCRIPT_CHARS_LOW_WATER


def test_live_preview_reads_only_the_tail_without_flattening_stream():
    # A runaway answer (past _STREAM_BLOCKS_MAX_CHARS) falls back to a bounded tail.
    parts = ["old" * (app_module._STREAM_BLOCKS_MAX_CHARS // 3 + 1), "latest", " text"]
    assert NovaApp._rope_tail(parts, 11) == "latest text"
    assert len(parts) == 3
    state = SimpleNamespace(
        _stream_msg=SimpleNamespace(update_body=lambda body: painted.append(body)),
        _reason_msg=None,
        _live_buf_parts=parts,
        _scroll_end=lambda **kwargs: None,
        _rope_tail=NovaApp._rope_tail,
        _rope_join=NovaApp._rope_join,
        _stream_renderable=NovaApp._stream_renderable,
    )
    painted = []
    NovaApp._paint_stream(state)
    # Newest text is painted as Markdown; the old head stays plain text.
    assert painted[0].renderables[-1].markup.endswith("latest text")
    assert len(painted[0].renderables[-1].markup) <= app_module._LIVE_MARKDOWN_CHARS
    assert parts[1:] == ["latest", " text"]


@pytest.mark.parametrize("speech", [False, True])
async def test_long_turn_only_keeps_bounded_speech_when_enabled(speech):
    class Body:
        def update_header(self, header):
            pass

        def update_body(self, body):
            pass

        def query_one(self, _selector):
            from textual.css.query import NoMatches

            raise NoMatches  # never mounted, like a message that was pruned

    async def noop():
        pass

    state = SimpleNamespace(
        _stream_msg=Body(),
        _live_buf_parts=[],
        _remove_reasoning=noop,
        _scroll_end=lambda: None,
        _agent_label=lambda *args: Text("Nova"),
        _voice_pipeline=object() if speech else None,
        _voice_speak_responses=speech,
        _accumulated_reply="",
        _schedule_prune=lambda: None,
    )
    for _ in range(20):
        state._stream_msg = Body()
        await NovaApp._render(
            state, ev.AssistantMessage(text="x" * 20_000, agent_name="Nova", agent_color=None)
        )
    assert len(state._accumulated_reply) == (16_000 if speech else 0)


async def test_removed_chat_message_releases_markdown_and_copy_buffer():
    class TranscriptApp(App):
        def compose(self):
            yield VerticalScroll(id="transcript")

    app = TranscriptApp()
    async with app.run_test() as pilot:
        message = ChatMessage(Text("Nova"), "nova")
        message.update_body(app_module.Markdown("large answer " * 200))
        await app.query_one("#transcript").mount(message)
        await pilot.pause()
        body = message.query_one(".body")
        await message.remove()
        await pilot.pause()
        assert message.raw_text == ""
        assert str(body.content) == ""
        assert not body._styles_cache._cache
        message.update_body(Text("late stream callback"))
        assert message.raw_text == ""


def test_stream_renders_markdown_while_streaming_and_bounds_the_parsed_window():
    from rich.console import Group
    from rich.markdown import Markdown

    render = NovaApp._stream_renderable
    short = "## Title\n\nsome **bold** text"
    assert isinstance(render(short), Markdown) and render(short).markup == short

    # Long answers: only the recent end is parsed per flush, cut at a paragraph.
    paragraphs = "\n\n".join(f"paragraph {i} " + "word " * 40 for i in range(80))
    assert len(paragraphs) > app_module._LIVE_MARKDOWN_CHARS
    long = render(paragraphs)
    assert isinstance(long, Group)
    head, tail = long.renderables
    assert len(tail.markup) <= app_module._LIVE_MARKDOWN_CHARS
    assert head.plain + tail.markup == paragraphs and head.plain.endswith("\n\n")

    # A window that starts inside a code fence re-opens it, so code stays code.
    fenced = "```python\n" + "x = 1\n" * 1500
    assert render(fenced).renderables[-1].markup.startswith("```\n")


@pytest.mark.usefixtures("_disable_live_update_checks")
async def test_streamed_text_is_markdown_before_the_answer_commits():
    from rich.markdown import Markdown
    from tests.test_tui_app import _FakeAgent, _SS

    from novacode_cli import ui_events as ev
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(), backend=None,
        token_tracker=TokenTracker(), image_tracker=None, model_name="m", session_manager=None,
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await app._render(ev.TextDelta("## Heading\n\nsome **bold** words"))
        app._paint_stream()
        await pilot.pause()
        from novacode_cli.tui.widgets import SelectableStatic, StreamingMarkdown

        stream = app._stream_msg.query_one(StreamingMarkdown)
        bodies = [w.content for w in stream.query(SelectableStatic)]
        # The finished heading is its own block; the open paragraph is the tail.
        assert all(isinstance(body, Markdown) for body in bodies), "streamed prose is Markdown"
        assert [body.markup for body in bodies] == ["## Heading", "some **bold** words"]


async def test_tool_heavy_transcript_is_capped_by_widgets_not_rows() -> None:
    """Layout cost follows mounted widgets, so many-widget cards prune earlier."""
    from textual.containers import Vertical
    from textual.widgets import Static

    from novacode_cli.tui import app as app_module

    class Harness(App):
        def compose(self):
            yield VerticalScroll()

    harness = Harness()
    async with harness.run_test() as pilot:
        transcript = harness.query_one(VerticalScroll)
        cards = [Vertical(*(Static("x") for _ in range(19))) for _ in range(100)]
        await transcript.mount_all(cards)
        state = SimpleNamespace(
            _transcript=lambda: transcript,
            _stream_msg=None,
            _reason_msg=None,
            _tool_group=None,
            _tool_components={},
            _subagent_widgets={},
            _last_tool=None,
        )

        NovaApp._prune_transcript(state)
        await pilot.pause()

        kept = len(transcript.children)
        assert kept == app_module._TRANSCRIPT_NODES_LOW_WATER // 20
        assert transcript.children[-1] is cards[-1]
