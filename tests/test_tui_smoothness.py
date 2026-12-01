"""The UI stays smooth while an answer streams: each change here removed measured freezes."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# -- live streaming starts at once --------------------------------------------------


def test_a_reply_opening_with_a_blank_line_streams_live():
    """It was held for its whole length: nothing streamed until the end."""
    from novacode_cli.core.streaming import _could_be_session_intent_heading as held

    assert not held("\n\n## Step 1: fix the retry")
    assert not held("\n\nHere is the fix")
    assert held("\n\n## Sess"), "a real internal heading is still held"
    assert held("\n\n## Session intent\n")
    assert held("")
    assert held("\n\n")


# -- the streaming widget -------------------------------------------------------------


def test_blocks_are_cut_at_blank_lines_never_inside_a_code_fence():
    from novacode_cli.tui.widgets import _stable_boundary as cut

    text = "para one\n\n```py\nx = 1\n\ny = 2\n```\n\npara two\n\nopen tail"
    boundary = cut(text, 0)
    assert text[:boundary] == "para one\n\n```py\nx = 1\n\ny = 2\n```\n\npara two\n\n"
    assert text[boundary:] == "open tail"
    assert cut("no blank line yet", 0) == 0
    assert cut("```\nopen fence\n\nstill code", 0) == 0
    assert cut("x\n\ny\n\nz", 3) == 6, "resumes from the last cut"


def _app():
    from textual.app import App, ComposeResult

    from novacode_cli.tui.widgets import StreamingMarkdown

    class Host(App):
        def compose(self) -> ComposeResult:
            yield StreamingMarkdown(lambda tail: __import__(
                "novacode_cli.tui.widgets", fromlist=["CachedMarkdown"]
            ).CachedMarkdown(tail))

    return Host()


async def test_finished_blocks_render_once_and_only_the_tail_repaints(monkeypatch):
    from novacode_cli.tui import widgets
    from novacode_cli.tui.widgets import SelectableStatic, StreamingMarkdown

    renders: dict[str, int] = {}
    original = widgets._UncachedMarkdown.__rich_console__

    def counting(self, console, options):  # noqa: ANN001, ANN202
        key = self._markdown.markup[:12]
        renders[key] = renders.get(key, 0) + 1
        return original(self, console, options)

    monkeypatch.setattr(widgets._UncachedMarkdown, "__rich_console__", counting)
    app = _app()
    async with app.run_test(size=(80, 40)) as pilot:
        stream = app.query_one(StreamingMarkdown)
        text = ""
        for part in ("First paragraph", " continues.\n\n", "- item one\n- item", " two\n\n", "Tail"):
            text += part
            stream.update_text(text)
            await pilot.pause()
        blocks = [w for w in stream.query(SelectableStatic) if "stream-tail" not in w.classes]
        assert len(blocks) == 2, "the paragraph and the list are committed"
        before = dict(renders)
        for part in (" grows", " and grows", " some more"):
            text += part
            stream.update_text(text)
            await pilot.pause()
        assert renders.get("First paragr") == before.get("First paragr"), "never re-rendered"
        assert renders.get("- item one\n-") == before.get("- item one\n-")

        assert stream.finish(text), "the streamed text is the answer: kept as is"
        assert stream.text == text
        assert not StreamingMarkdown(lambda t: t).finish("something else"), "mismatch: fall back"


async def test_text_before_the_widget_is_composed_is_shown_once_it_is():
    from textual.app import App

    from novacode_cli.tui.widgets import SelectableStatic, StreamingMarkdown

    app = App()
    async with app.run_test(size=(80, 20)) as pilot:
        stream = StreamingMarkdown(lambda tail: tail)
        stream.update_text("Early paragraph.\n\nTail")  # before mount: no crash
        await app.screen.mount(stream)
        await pilot.pause()
        assert len(stream.query(SelectableStatic)) == 2


# -- the final render never freezes the screen ---------------------------------------


async def test_a_long_reply_is_rendered_off_the_ui_thread_and_the_paint_hits_the_cache(monkeypatch):
    from textual.app import App

    from novacode_cli.tui import widgets
    from novacode_cli.tui.widgets import CachedMarkdown, SelectableStatic, prerender_markdown

    threads = []
    original = widgets._UncachedMarkdown.__rich_console__

    def spy(self, console, options):  # noqa: ANN001, ANN202
        threads.append(threading.current_thread() is threading.main_thread())
        return original(self, console, options)

    monkeypatch.setattr(widgets._UncachedMarkdown, "__rich_console__", spy)
    text = "\n\n".join(f"## Part {i}\n\n```python\nx = {i}\n```" for i in range(400))
    from textual.containers import VerticalScroll

    app = App()
    async with app.run_test(size=(100, 30)) as pilot:
        # Like the transcript: its scrollbar is already there, so the width is stable.
        scroller = VerticalScroll()
        scroller.styles.overflow_y = "scroll"
        await app.screen.mount(scroller)
        body = SelectableStatic("", classes="body")
        await scroller.mount(body)
        await pilot.pause()
        final = CachedMarkdown(text)
        assert await prerender_markdown(final, body)
        assert threads == [False], "rendered once, in a worker thread"
        body.update(final)
        await pilot.pause()
        assert threads == [False], "measuring and painting hit the cache"
        short = CachedMarkdown("short")
        assert not await prerender_markdown(short, body), "short replies stay on the normal path"


# -- the first turn does not build the store on the UI thread ------------------------


def test_the_durable_store_is_built_once_under_concurrency(monkeypatch):
    from novacode_cli.memory import store

    builds = []

    def slow_build():  # noqa: ANN202
        builds.append(1)
        time.sleep(0.05)
        return object()

    monkeypatch.setattr(store, "_store", None)
    monkeypatch.setattr(store, "_build_store", slow_build)
    results = []
    workers = [
        threading.Thread(target=lambda: results.append(store.get_durable_store())) for _ in range(6)
    ]
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    assert len(builds) == 1
    assert len({id(r) for r in results}) == 1


async def test_the_learning_verifier_is_set_up_off_the_ui_thread(monkeypatch):
    from novacode_cli import agent_stream
    from novacode_cli import ui_events as ev
    from novacode_cli.states.Session import SessionState

    seen = {}

    def verifier():  # noqa: ANN202
        seen["main"] = threading.current_thread() is threading.main_thread()

    async def source(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        yield ev.Done()

    monkeypatch.setattr(agent_stream, "_maybe_verifier", verifier)
    monkeypatch.setattr(agent_stream, "run_with_goal", source)
    events = [e async for e in agent_stream.run_agent_stream("hi", None, None, SessionState())]
    assert isinstance(events[-1], ev.Done)
    assert seen == {"main": False}


# -- the avatar -------------------------------------------------------------------------


def test_the_nul_device_is_not_a_terminal_to_probe():
    """Windows reports NUL as a tty; the graphics probe then hung the UI forever."""
    from novacode_cli.tui.avatar import _real_terminal

    assert _real_terminal(None) is False
    if sys.platform == "win32":
        with open("NUL", "w") as nul:  # noqa: PTH123
            assert nul.isatty(), "the Windows quirk this guards against"
            assert _real_terminal(nul) is False


def test_avatar_frames_are_encoded_once_per_geometry_and_bounded(monkeypatch):
    from PIL import Image
    from textual.geometry import Size

    from novacode_cli.tui import avatar_images as ai

    monkeypatch.setattr(ai, "_rows", type(ai._rows)())
    sizes = type("Cell", (), {"width": 4, "height": 8})()
    geometry = (Size(4, 3), sizes, (0, 0, 0, 255), None, 0, 4)
    image = Image.new("RGBA", (16, 24), (200, 30, 60, 255))
    rows = ai._encode_rows(image, (16, 24), geometry)
    assert len(rows) == 3, "one sixel band per cell row, for any crop"
    assert all(row.startswith("\x1bP") for row in rows)
    ai._store((id(image), geometry), rows)
    assert ai.cached_rows(image, geometry) is rows
    monkeypatch.setattr(ai, "_CACHED_FRAMES", 2)
    for n in range(3):
        ai._store((n, geometry), ["x"])
    assert len(ai._rows) == 2, "bounded"


def test_a_frame_change_swaps_in_place_instead_of_recomposing():
    from novacode_cli.tui import avatar_images as ai

    calls = []

    class Child(ai._AvatarSixelData):
        def __init__(self) -> None:  # bypass the widget machinery
            pass

        def refresh(self, *a, **k):  # noqa: ANN002, ANN003, ANN202
            calls.append("refresh")

    child = Child()
    holder = type("Holder", (), {"refresh": lambda self, *a, **k: calls.append("host")})()
    holder.children = [child]
    holder._renderable = None
    ai.SixelAvatarImage.show(holder, None)
    assert child.image is None
    assert "refresh" in calls, "the child repaints in place"
    assert all(c in {"refresh", "host"} for c in calls), "no recompose: the encoded frames survive"


# -- a real turn streams live into the TUI ------------------------------------------


async def test_a_real_agent_turn_streams_live_and_commits_without_rerendering():
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    from novacode_cli.tui.widgets import ChatMessage, StreamingMarkdown
    from scripts.bench_agent_turn import StreamingModel, _app, run_tests

    app = _app(create_agent(StreamingModel(token_count=400), [run_tests], checkpointer=InMemorySaver()))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.3)
        seen_live = []

        async def watch():  # noqa: ANN202
            while True:
                seen_live.append(bool(app.query(StreamingMarkdown)))
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(watch())
        await app._stream_prompt("Fix the upload retry bug")
        watcher.cancel()
        assert any(seen_live), "the answer streamed live"
        replies = [m for m in app._transcript().children if isinstance(m, ChatMessage)]
        final = replies[-1]
        assert len(final.raw_text) > 2000
        assert final.query(StreamingMarkdown), "the streamed blocks are the final answer"
        assert not getattr(app, "_stream_turn_failed", False)


pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
