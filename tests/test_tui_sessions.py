"""Session panes: per-session transcripts, buffering while hidden, state swap.

``NovaApp`` keeps the *current* conversation on itself (streaming message, open
tool cards, trackers). With several sessions those belong to whichever pane is on
screen, so switching swaps the bundle. That is only safe because a hidden pane
never renders — it buffers instead. These tests pin both halves:

* the active pane renders and ``_transcript()`` follows it;
* a hidden pane buffers, drops transient deltas, and replays on switch;
* switching saves the outgoing pane's state and restores the incoming one's.

No child process is involved: a second pane is mounted directly, which is exactly
what the spawn path will do once the tab bar lands.

Runnable directly (``python tests/test_tui_sessions.py``) or via pytest.
"""

from __future__ import annotations

import asyncio

import pytest

try:
    import textual  # noqa: F401

    _HAS_TEXTUAL = True
except ImportError:  # pragma: no cover
    _HAS_TEXTUAL = False

pytestmark = pytest.mark.skipif(not _HAS_TEXTUAL, reason="textual not installed")


@pytest.fixture(autouse=True)
def isolated_session_config(monkeypatch, tmp_path):
    """Keep pane tests independent of live preferences and background warmups."""
    import novacode_cli.config.config as config_module
    from novacode_cli.config.nova_config import NovaConfig
    from novacode_cli.tui.app import NovaApp

    monkeypatch.setattr(config_module, "HOME_DIR", tmp_path / ".nova")
    monkeypatch.setenv("NOVA_DISABLE_UPDATE_CHECK", "1")

    def initialize(config):
        config.config_dir = tmp_path / ".nova"
        config.config_path = config.config_dir / "Nova.config.json"
        config._config = {}
        config._loaded = {}

    async def no_voice_warmup():
        pass

    monkeypatch.setattr(NovaConfig, "__init__", initialize)
    monkeypatch.setattr(NovaApp, "_eager_voice_warmup", lambda self: no_voice_warmup())


class _SS:
    """Minimal session state (mirrors tests/test_tui_app.py)."""

    thread_id = "t1"
    session_id = "s-abcdef12"
    auto_approve = True
    plan_mode_enabled = False
    todos: list = []
    steering_instructions: list = []


class _FakeAgent:
    async def aget_state(self, config):
        class _V:
            values: dict = {"messages": []}

        return _V()

    async def astream(self, inp, **kw):
        return
        yield  # pragma: no cover

    async def aupdate_state(self, **kw):
        pass


def _app():
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    return NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )


async def _add_pane(app, sid="child-1", title="child"):
    """Mount a second pane the way the spawn path will."""
    from textual.widgets import ContentSwitcher

    from novacode_cli.tui.session_pane import SessionPane
    from novacode_cli.tui.widgets import TranscriptScroll

    scroll = TranscriptScroll(id=f"pane-{sid}")
    await app.query_one("#panes", ContentSwitcher).mount(scroll)
    pane = SessionPane(sid=sid, title=title, scroll=scroll, kind="child")
    app._panes.append(pane)
    return pane


# ── root pane ────────────────────────────────────────────────────────────────


async def _drive_root_pane():
    app = _app()
    async with app.run_test():
        assert app._root_pane is app._active_pane
        assert app._root_pane.kind == "root"
        # The root pane wraps the original widget, so nothing changes for a
        # single-session run.
        assert app._transcript() is app.query_one("#transcript")
        assert app._panes == [app._root_pane]


def test_root_pane_wraps_the_existing_transcript():
    asyncio.run(_drive_root_pane())


async def _drive_transcript_follows_active():
    app = _app()
    async with app.run_test():
        other = await _add_pane(app)
        assert app._transcript() is app._root_pane.scroll
        await app._switch_to(other)
        assert app._transcript() is other.scroll
        assert app._transcript() is not app._root_pane.scroll


def test_transcript_follows_the_active_pane():
    asyncio.run(_drive_transcript_follows_active())


# ── delivery ─────────────────────────────────────────────────────────────────


async def _drive_active_renders():
    import novacode_cli.ui_events as ev

    app = _app()
    async with app.run_test() as pilot:
        before = len(app._root_pane.scroll.children)
        await app._deliver(
            app._root_pane,
            ev.AssistantMessage(text="hello", agent_name="nova", agent_color="cyan"),
        )
        await pilot.pause()
        assert len(app._root_pane.scroll.children) > before
        assert not app._root_pane.buffer  # rendered, not buffered
        assert app._root_pane.unread == 0


def test_active_pane_renders_immediately():
    asyncio.run(_drive_active_renders())


async def _drive_hidden_buffers():
    import novacode_cli.ui_events as ev

    app = _app()
    async with app.run_test() as pilot:
        hidden = await _add_pane(app)  # created but never switched to
        before = len(app._root_pane.scroll.children)

        await app._deliver(
            hidden, ev.AssistantMessage(text="bg work", agent_name="nova", agent_color="cyan")
        )
        await pilot.pause()

        # Nothing drew, least of all into the visible pane.
        assert len(app._root_pane.scroll.children) == before
        assert len(hidden.buffer) == 1
        assert hidden.unread == 1


def test_hidden_pane_buffers_instead_of_rendering():
    asyncio.run(_drive_hidden_buffers())


async def _drive_hidden_drops_deltas():
    import novacode_cli.ui_events as ev

    app = _app()
    async with app.run_test():
        hidden = await _add_pane(app)
        for _ in range(50):
            await app._deliver(hidden, ev.TextDelta(text="x"))
            await app._deliver(hidden, ev.ReasoningDelta(text="y"))
            await app._deliver(hidden, ev.StatusUpdate(message="thinking"))
        # Transient fragments are dropped; the committed message is what counts.
        assert len(hidden.buffer) == 0
        await app._deliver(
            hidden, ev.AssistantMessage(text="final", agent_name="n", agent_color="c")
        )
        assert len(hidden.buffer) == 1


def test_hidden_pane_drops_transient_deltas():
    asyncio.run(_drive_hidden_drops_deltas())


async def _drive_status_tracking():
    import novacode_cli.ui_events as ev

    app = _app()
    async with app.run_test():
        hidden = await _add_pane(app)
        await app._deliver(hidden, ev.ToolCall(name="shell", display_str="ls", icon="⚡"))
        assert hidden.status == "running"
        await app._deliver(hidden, ev.Done(had_response=True))
        assert hidden.status == "idle"


def test_delivery_tracks_pane_status():
    asyncio.run(_drive_status_tracking())


@pytest.mark.asyncio
async def test_tab_activity_animates_without_new_events(monkeypatch):
    from types import SimpleNamespace

    from textual.widgets import Tabs

    import novacode_cli.tui.app as app_module
    import novacode_cli.ui_events as ev

    app = _app()
    async with app.run_test() as pilot:
        child = await _add_pane(app)
        await app._deliver(child, ev.TextDelta(text="working"))
        await pilot.pause()
        tabs = app.query_one("#session-tabs", Tabs)
        active = tabs.active
        with monkeypatch.context() as clock:
            clock.setattr(app_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
            app._refresh_tabs()
            first = tabs.get_tab(child.sid).label.plain
            app_module.time.monotonic = lambda: 100.25
            app._refresh_tabs()
            assert tabs.get_tab(child.sid).label.plain != first
        app._refresh_tabs()
        frames = {tabs.get_tab(child.sid).label.plain}
        for _ in range(4):
            await pilot.pause(0.15)
            frames.add(tabs.get_tab(child.sid).label.plain)
        assert len(frames) > 1
        assert tabs.active == active
        app._turn_active = True
        app._refresh_tabs()
        assert "running" in tabs.get_tab(app._root_pane.sid).tooltip
        app._turn_active = False
        assert child.state["_turn_active"] is True
        await app._switch_to(child)
        assert app._turn_active is True
        await app._deliver(child, ev.Done(had_response=True))
        app._refresh_tabs()
        assert app._turn_active is False
        assert "●" in tabs.get_tab(child.sid).label.plain


@pytest.mark.asyncio
async def test_tabs_show_only_live_routed_remote_connections(monkeypatch):
    from types import SimpleNamespace

    from textual.widgets import Tabs

    app = _app()
    async with app.run_test() as pilot:
        child = await _add_pane(app)
        bridge = SimpleNamespace(is_connected=True, _config=SimpleNamespace(chat_id=7))
        bound = {child.sid: 88}
        monkeypatch.setattr(app, "_remote_telegram_bridges", lambda: [bridge])
        app._remote_router = SimpleNamespace(topic_of=lambda chat, sid: bound.get(sid))
        app._refresh_tabs()
        await pilot.pause()
        tabs = app.query_one("#session-tabs", Tabs)
        tab = tabs.get_tab(child.sid)
        assert "[TG]" in tab.label.plain
        assert "Telegram connected" in tab.tooltip
        bound.clear()
        app._refresh_tabs()
        assert "[TG]" not in tab.label.plain
        bound[child.sid] = 88
        bridge.is_connected = False
        app._refresh_tabs()
        assert "[TG]" not in tab.label.plain
        bridge.is_connected = True
        child.status = "exited"
        app._refresh_tabs()
        assert "[TG]" not in tab.label.plain


@pytest.mark.asyncio
@pytest.mark.parametrize("height", [40, 24])
async def test_child_jump_button_and_per_tab_scroll_intent(height):
    from textual.widgets import Button, Static

    app = _app()
    async with app.run_test(size=(100, height)) as pilot:
        child = await _add_pane(app)
        await app._switch_to(child)
        await child.scroll.mount(Static("\n".join(f"line {i}" for i in range(150))))
        await pilot.pause()
        app.action_jump_latest()
        await pilot.pause()
        child.scroll.scroll_to(y=20, animate=False)
        await pilot.pause()
        assert not app._follow_tail
        assert app.query_one("#jump-latest-row").has_class("active")
        button = app.query_one("#jump-latest", Button)
        assert "lines below" in button.label.plain
        assert button.content_region.width >= len(button.label.plain)
        row = button.parent.region
        assert abs((2 * button.region.x + button.region.width) - (2 * row.x + row.width)) <= 1
        position = child.scroll.scroll_y
        await app._switch_to(app._root_pane)
        await pilot.pause()
        assert app._follow_tail
        assert not app.query_one("#jump-latest-row").has_class("active")
        await app._switch_to(child)
        await pilot.pause()
        assert not app._follow_tail
        assert child.scroll.scroll_y == position
        assert app.query_one("#jump-latest-row").has_class("active")
        await pilot.click("#jump-latest")
        await pilot.pause()
        assert app._follow_tail
        assert child.scroll.is_vertical_scroll_end
        assert not app.query_one("#jump-latest-row").has_class("active")


@pytest.mark.asyncio
async def test_remote_image_busy_queue_reaches_root_model_input(monkeypatch):
    from unittest.mock import AsyncMock

    from novacode_cli.core.input_preparation import prepare_input_content
    from novacode_cli.image_utils import ImageData
    from novacode_cli.remote.bridge import RemoteMessage, RemotePlatform

    app = _app()
    captured = []
    accepted = asyncio.Event()
    monkeypatch.setattr("novacode_cli.core.input_preparation._main_model_can_see_images", lambda: True)

    async def stream(text):
        captured.append(await prepare_input_content(text, app.image_tracker, skip_file_mentions=True))
        accepted.set()

    monkeypatch.setattr(app, "_stream_prompt", stream)
    async with app.run_test() as pilot:
        queue = asyncio.Queue()
        app.session_state._remote_message_queue = queue
        app.session_state._remote_message_lock = asyncio.Lock()
        app._turn_active = True
        reply = AsyncMock()
        image = ImageData("aGVsbG8=", "png", "[image]")
        msg = RemoteMessage(RemotePlatform.TELEGRAM, 7, "user", "/tabs close", reply, images=[image])
        worker = app._remote_consumer()
        await queue.put(msg)
        await pilot.pause(0.15)
        assert not captured and app.image_tracker is None
        assert reply.await_count == 1 and "queued" in reply.await_args.args[0]
        assert not app._live_steers
        app._turn_active = False
        await asyncio.wait_for(accepted.wait(), 5)
        await asyncio.wait_for(queue.join(), 5)
        worker.cancel()
        assert captured[0][0]["text"] == "/tabs close", "caption must be a prompt, not a tab command"
        assert captured[0][1] == image.to_message_content()
        assert app.image_tracker.count == 1


@pytest.mark.asyncio
async def test_remote_photo_routes_to_child_topic_without_root_attachment():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from novacode_cli.image_utils import ImageData
    from novacode_cli.remote.bridge import RemoteMessage, RemotePlatform
    from novacode_cli.remote.routing import RemoteRouter

    app = _app()
    async with app.run_test():
        child = await _add_pane(app)
        child.child = object()
        send = AsyncMock(return_value="p1")
        app._session_supervisor = SimpleNamespace(send_prompt=send)
        app._remote_router = RemoteRouter(topics={(7, child.sid): 88})
        image = ImageData("aGVsbG8=", "png", "[image]")
        msg = RemoteMessage(RemotePlatform.TELEGRAM, 7, "user", "inspect", AsyncMock(), thread_id=88, images=[image])
        assert await app._remote_route(msg)
        pid = child.remote_turns[0].prompt_id
        assert pid.startswith("remote-")
        send.assert_awaited_once_with(child.sid, "inspect", images=[image], auto_approve=False, prompt_id=pid)
        assert app.image_tracker is None
        assert msg.route["sid"] == child.sid


# ── switching ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_child_notification_click_selects_tab_without_approving(monkeypatch):
    from dataclasses import asdict
    from unittest.mock import Mock

    from novacode_cli.states.Session import SessionState, Notification
    from novacode_cli.tui.app import DesktopNotificationClicked
    from novacode_cli.tui.session_pane import fresh_state

    app = _app()
    async with app.run_test() as pilot:
        child = await _add_pane(app)
        state = SessionState(auto_approve=False)
        child.state = fresh_state(session_state=state)
        app._desktop_notifier = Mock()
        note = Notification("note-1", "approval", "Approve tool", "shell action", "tools")
        await app._on_child_message(child.sid, {"t": "notification", "notification": asdict(note)})
        app._desktop_notifier.show.assert_called_once()
        assert app._desktop_notifier.show.call_args.args[:2] == (child.sid, "note-1")
        assert app._active_pane is app._root_pane
        child.pending_interrupt = {"t": "interrupt", "id": "i1", "kind": "tool", "payload": {}}
        handler = Mock()
        monkeypatch.setattr(app, "_handle_child_interrupt", handler)
        await app.on_desktop_notification_clicked(DesktopNotificationClicked(child.sid, "note-1"))
        await pilot.pause()
        assert app._active_pane is child
        handler.assert_called_once_with(child)
        assert child.pending_interrupt is not None
        assert state.auto_approve is False
        await app.on_desktop_notification_clicked(DesktopNotificationClicked("closed-tab", "old"))
        assert app._active_pane is child


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [None, "unknown"])
async def test_manual_tool_approval_fails_closed_on_missing_choice(monkeypatch, choice):
    from unittest.mock import AsyncMock

    from novacode_cli import ui_events as ev

    app = _app()
    app.session_state.auto_approve = False
    app.session_state.plan_mode_enabled = False
    monkeypatch.setattr(app, "push_screen_wait", AsyncMock(return_value=choice))
    future = asyncio.get_running_loop().create_future()
    await app._handle_interrupt(ev.InterruptRequest(
        kind="tool", payload={"action_requests": [{"name": "shell", "args": {"command": "danger"}}]},
        future=future,
    ))
    assert future.result()["any_rejected"] is True
    assert future.result()["decisions"][0]["type"] == "reject"
    assert app.session_state.auto_approve is False


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
async def test_child_tab_inherits_mode_and_sends_it_on_remote_and_local_turns(monkeypatch, tmp_path, auto):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from novacode_cli.remote.bridge import RemoteMessage, RemotePlatform
    from novacode_cli.sessions import worktree

    monkeypatch.setattr(worktree, "create_worktree", lambda *args, **kwargs: SimpleNamespace(path=tmp_path, branch=None, warnings=[]))
    app = _app()
    app.session_state.auto_approve = auto
    async with app.run_test() as pilot:
        send = AsyncMock(return_value="p1")
        app._session_supervisor = SimpleNamespace(
            at_capacity=lambda: False, spawn=AsyncMock(return_value=object()), send_prompt=send,
        )
        child = await app.spawn_session("child")
        assert child.state["session_state"].auto_approve is auto
        await app._dispatch_to_child(child, "local")
        send.assert_awaited_with(child.sid, "local", auto_approve=auto)
        msg = RemoteMessage(RemotePlatform.TELEGRAM, 7, "user", "remote", AsyncMock())
        await app._remote_child_turn(child, msg)
        send.assert_awaited_with(
            child.sid, "remote", auto_approve=auto, steer=True,
            prompt_id=child.remote_turns[-1].prompt_id,
        )
        assert child.state["session_state"].auto_approve is auto


async def _drive_switch_replays():
    import novacode_cli.ui_events as ev

    app = _app()
    async with app.run_test() as pilot:
        hidden = await _add_pane(app)
        for i in range(3):
            await app._deliver(
                hidden,
                ev.AssistantMessage(text=f"msg{i}", agent_name="nova", agent_color="cyan"),
            )
        assert len(hidden.buffer) == 3

        await app._switch_to(hidden)
        await app.workers.wait_for_complete(list(app._pane_replay_workers.values()))
        await pilot.pause()

        assert not hidden.buffer, "buffer should drain on switch"
        assert hidden.unread == 0
        assert len(hidden.scroll.children) >= 3


def test_switching_replays_buffered_events():
    asyncio.run(_drive_switch_replays())


async def _drive_switch_swaps_state():
    app = _app()
    async with app.run_test():
        other = await _add_pane(app)

        # Mark the root conversation, then give the incoming pane its own values.
        app._turn_active = True
        app._ctx_warned = True
        root_tracker = app.token_tracker
        other.state = {"_turn_active": False, "_ctx_warned": False, "token_tracker": None}

        await app._switch_to(other)
        assert app._turn_active is False
        assert app._ctx_warned is False
        assert app.token_tracker is None

        # Switching back restores exactly what the root pane had.
        await app._switch_to(app._root_pane)
        assert app._turn_active is True
        assert app._ctx_warned is True
        assert app.token_tracker is root_tracker


def test_switching_swaps_conversation_state():
    asyncio.run(_drive_switch_swaps_state())


async def _drive_switch_is_idempotent():
    app = _app()
    async with app.run_test():
        root = app._root_pane
        app._turn_active = True
        await app._switch_to(root)  # already active — must be a no-op
        assert app._active_pane is root
        assert app._turn_active is True


def test_switching_to_the_active_pane_is_a_noop():
    asyncio.run(_drive_switch_is_idempotent())


# ── pane state object ────────────────────────────────────────────────────────


def test_save_and_load_round_trip():
    from novacode_cli.tui.session_pane import STATEFUL_ATTRS, SessionPane

    class _App:
        pass

    src = _App()
    for name in STATEFUL_ATTRS:
        setattr(src, name, f"value-{name}")

    pane = SessionPane(sid="p", title="p", scroll=None)
    pane.save_from(src)
    assert pane.has_state

    dst = _App()
    pane.load_into(dst)
    for name in STATEFUL_ATTRS:
        assert getattr(dst, name) == f"value-{name}"


def test_missing_attributes_are_not_invented():
    """Several attrs are created lazily; absent ones must not appear as None."""
    from novacode_cli.tui.session_pane import SessionPane

    class _Empty:
        pass

    src = _Empty()
    pane = SessionPane(sid="p", title="p", scroll=None)
    pane.save_from(src)

    dst = _Empty()
    pane.load_into(dst)
    assert not hasattr(dst, "_turn_active")


def test_stateful_attrs_has_no_duplicates():
    from novacode_cli.tui.session_pane import STATEFUL_ATTRS

    assert len(STATEFUL_ATTRS) == len(set(STATEFUL_ATTRS))


# ── layout: the pane wrapper must not shrink the transcript ──────────────────


async def _drive_banner_fits_its_container(
    term_width: int = 120, *, style: str = "dashboard", _height: int = 50
):
    """The Matrix-rain banner must span the home header's real content width.

    Regression: wrapping the transcript in a ContentSwitcher for session panes
    left it unstyled, so the transcript stopped filling the screen and its
    content width shrank. The banner sizes itself from the TERMINAL width, so it
    no longer fit — every row wrapped, pushing the logo down a row and letting it
    spring back as the rain shifted ("the rain pushes the logo down, then up").

    This asserts **equality**, not ``<=``. The banner had the opposite defect
    too: a 200-column ceiling in ``MatrixRain._configure`` meant that on a
    terminal wider than ~204 columns the grid pinned itself to 200 and left a
    blank band down the right-hand side of the backdrop. A ``<=`` assertion
    passes happily through that — it only ever checked that the grid was not too
    *wide*. The rain must fill the content width exactly.

    Driven at both ends of the old clamp: 260 columns (past the 200 ceiling) and
    50 (below the 60 floor). 120 would pass under either old defect. Each home
    style has its own width chain (classic's header border costs 2 columns, the
    default padding 4), so all three are driven here through an isolated config
    — a developer's own ``home_style`` must not decide what this test sees.
    """
    from rich.cells import cell_len

    app = _app()
    async with app.run_test(size=(term_width, _height)) as pilot:
        # The banner is mounted during startup; don't mount a second one (the
        # widget has a fixed id, so a duplicate raises and _show_home_banner
        # swallows it, leaving _home_banner=None).
        await pilot.pause()
        rain = app._home_banner
        assert rain is not None, "home banner should be mounted at startup"
        # Stop the 15fps repaint or pilot.pause() never settles.
        rain.pause()
        slot = app.query_one("#home-banner-slot")
        # Layout converges over several refreshes (borders, breakpoint-hidden
        # rows); assert the settled state, not a transient mid-convergence one.
        avail = 0
        for _ in range(40):
            await pilot.pause()
            avail = slot.content_size.width
            if avail and rain._col_count == max(avail, rain._art_w):
                break

        assert rain._col_count == max(avail, rain._art_w), (
            f"rain grid {rain._col_count} against header content {avail} at "
            f"{term_width} columns in the {app._home_style} home — a narrower grid "
            "leaves a blank band, a wider one wraps every row"
        )
        for line in rain._build_frame().plain.split("\n"):
            assert cell_len(line) <= avail


@pytest.mark.parametrize("term_width", [260, 120, 50])
@pytest.mark.parametrize("home_style", ["dashboard", "classic", "signal"])
def test_home_banner_fits_the_header_width(
    home_style: str, term_width: int, monkeypatch, tmp_path
):
    import novacode_cli.config.config as config_module
    from novacode_cli.config.nova_config import NovaConfig
    from novacode_cli.tui.app import NovaApp

    monkeypatch.setattr(config_module, "HOME_DIR", tmp_path / ".nova")
    monkeypatch.setenv("NOVA_DISABLE_UPDATE_CHECK", "1")

    def initialize(config):
        config.config_dir = tmp_path / ".nova"
        config.config_path = config.config_dir / "Nova.config.json"
        config._config = {"home_style": home_style}
        config._loaded = {}

    async def no_voice_warmup():
        pass

    monkeypatch.setattr(NovaConfig, "__init__", initialize)
    monkeypatch.setattr(NovaApp, "_eager_voice_warmup", lambda self: no_voice_warmup())
    asyncio.run(_drive_banner_fits_its_container(term_width, style=home_style))


# ── modal lists must actually show their options ─────────────────────────────


async def test_sessions_picker_shows_its_options():
    """Regression: `max-height: 40%` resolved against the auto-height modal and
    collapsed the picker's OptionList to zero content rows — /sessions opened a
    bordered empty strip with Select/Cancel and no options at all."""
    from textual.widgets import OptionList

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        app.run_worker(app._run_session_import("/sessions"), exclusive=False)
        screen = None
        for _ in range(60):
            await pilot.pause()
            screen = app.screen
            if type(screen).__name__ == "PickScreen" and screen.is_mounted:
                break
        assert type(screen).__name__ == "PickScreen"
        ol = screen.query_one("#pick-list", OptionList)
        for _ in range(20):
            await pilot.pause()
        assert ol.option_count == 2
        # Every option row must have screen space, not just exist in the model.
        assert ol.size.height >= ol.option_count, (
            f"picker list is {ol.size.height} rows for {ol.option_count} options — "
            "the options are in the model but get no screen space"
        )


async def test_saved_sessions_screen_shows_its_options(tmp_path):
    from textual.widgets import OptionList

    from novacode_cli.session.session_persistence import SessionManager
    from novacode_cli.tui.screens import SessionsScreen

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        sm = SessionManager(tmp_path / "sessions")
        from langchain_core.messages import HumanMessage

        sm.save_session(
            session_id="picker-test1",
            thread_id="picker-thread",
            messages=[HumanMessage(content="hello")],
            assistant_id="nova-agent",
            current_task="picker regression",
        )
        await pilot.pause()
        screen = SessionsScreen(sm, None)
        app.push_screen(screen)
        for _ in range(30):
            await pilot.pause()
            if screen.is_mounted:
                break
        ol = screen.query_one("#sessions", OptionList)
        for _ in range(20):
            await pilot.pause()
        assert ol.option_count >= 1, "a saved session exists but the list is empty"
        assert ol.size.height >= min(ol.option_count, 16)


async def _drive_transcript_fills_screen():
    """The pane wrapper must be layout-transparent."""
    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._set_home_visible(visible=False)
        await pilot.pause()
        transcript = app._transcript()
        panes = app.query_one("#panes")
        # The switcher must span the full screen and pass that width through,
        # losing only the scroll gutter — NOT collapse to auto-size.
        assert panes.size.width == 120
        assert transcript.content_size.width >= 120 - 6, (
            f"transcript content {transcript.content_size.width} is too narrow; "
            "the banner is sized from the terminal width and will wrap"
        )


def test_pane_switcher_does_not_shrink_the_transcript():
    asyncio.run(_drive_transcript_fills_screen())


async def _drive_tab_bar_does_not_eat_the_panes():
    """The visible tab bar must not steal the panes' vertical space.

    Regression: ``Tabs`` wraps its content in a ``tabs-scroll`` that is
    ``height: 1fr``. With ``#session-tabs { height: auto }`` that 1fr child had
    no bound, so the tab bar expanded to ~the whole screen and crushed #panes to
    a single row. Every session pane — the root transcript included — then
    rendered in a 1-row sliver, so nothing showed once a second session existed.
    Only rendered HEIGHT catches it; display flags and child counts stay correct.
    """
    from textual.widgets import Tabs

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._set_home_visible(visible=False)
        await pilot.pause()
        pane = await _add_pane(app)
        app._refresh_tabs()  # tab bar becomes visible (2 sessions)
        await pilot.pause()

        tabs = app.query_one("#session-tabs", Tabs)
        panes = app.query_one("#panes")
        assert tabs.display is True
        # The bar is a few rows; it must not swallow the screen.
        assert tabs.size.height <= 5, f"tab bar is {tabs.size.height} rows tall"
        # The panes keep the bulk of the height so content is actually visible.
        assert panes.size.height >= 20, (
            f"#panes collapsed to {panes.size.height} rows — the tab bar ate it"
        )

        # And a switched-to child pane has real height to render into.
        await app._switch_to(pane)
        await pilot.pause()
        assert pane.scroll.size.height >= 20, (
            f"child pane is {pane.scroll.size.height} rows — nothing will render"
        )


def test_tab_bar_does_not_collapse_the_panes():
    asyncio.run(_drive_tab_bar_does_not_eat_the_panes())


async def _drive_tabs_hidden_at_startup():
    """A single-session run keeps the new-session action available."""
    from textual.widgets import Tabs

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        tabs = app.query_one("#session-tabs", Tabs)
        assert tabs.display is True
        assert app.query_one("#new-session").display


def test_tab_bar_is_available_before_any_spawn():
    asyncio.run(_drive_tabs_hidden_at_startup())


async def _drive_exactly_one_pane_visible():
    """Only the active pane may be displayed.

    ContentSwitcher hides non-current children at COMPOSE time only; a pane
    mounted later stays visible and renders on top of the active one. The new
    (empty) pane then covered the running session's transcript, so the whole
    screen looked blank — messages were being mounted, just hidden underneath.
    """
    from textual.widgets import ContentSwitcher

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        switcher = app.query_one("#panes", ContentSwitcher)

        pane = await _add_pane(app)
        pane.scroll.display = False  # what spawn_session does
        await pilot.pause()

        def visible():
            return [c.id for c in switcher.children if c.display]

        assert visible() == ["transcript"], visible()

        await app._switch_to(pane)
        await pilot.pause()
        assert visible() == [pane.scroll.id], visible()

        await app._switch_to(app._root_pane)
        await pilot.pause()
        assert visible() == ["transcript"], visible()


def test_only_the_active_pane_is_visible():
    asyncio.run(_drive_exactly_one_pane_visible())


async def _drive_spawn_activates_the_new_session():
    """Spawning must make the new session ACTIVE, not merely create its tab.

    Previously the tab appeared but the root pane stayed active, so everything
    typed next went to the root agent and rendered in the root transcript while
    the spawned session sat idle, never receiving a prompt. It looked exactly
    like "the summoned session does nothing".
    """
    from textual.widgets import Tabs

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        stub = _StubSupervisor()
        app._session_supervisor = stub

        async def fake_spawn(**kw):
            class _C:
                status = "idle"

            return _C()

        stub.spawn = fake_spawn

        await app.spawn_session("answer", "")
        await pilot.pause()

        child = app._panes[-1]
        assert app._active_pane is child, "spawn should switch to the new session"
        assert app._active_pane.kind == "child"

        # The tab highlight must agree with the active pane, or the user is told
        # they are somewhere they are not.
        tabs = app.query_one("#session-tabs", Tabs)
        assert tabs.active == child.sid

        # And typing now reaches the child, not the root agent.
        await app._dispatch_to_child(child, "hey")
        assert stub.prompts == [(child.sid, "hey")]


def test_spawning_switches_to_the_new_session(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from novacode_cli.sessions import worktree

    # This is a pane-switching test, not a git integration test. Never depend
    # on existing branches or create a real worktree in the user's repository.
    monkeypatch.setattr(
        worktree, "create_worktree",
        lambda *_args, **_kwargs: SimpleNamespace(
            path=tmp_path, branch="test-session", warnings=[],
        ),
    )
    asyncio.run(_drive_spawn_activates_the_new_session())


async def _drive_tab_highlight_follows_switch():
    from textual.widgets import Tabs

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        pane = await _add_pane(app)
        pane.scroll.display = False
        app._refresh_tabs()
        await pilot.pause()

        tabs = app.query_one("#session-tabs", Tabs)
        await app._switch_to(pane)
        await pilot.pause()
        assert tabs.active == pane.sid

        await app._switch_to(app._root_pane)
        await pilot.pause()
        assert tabs.active == app._root_pane.sid


def test_tab_highlight_follows_the_active_pane():
    asyncio.run(_drive_tab_highlight_follows_switch())


async def _drive_child_reply_lands_in_its_own_pane():
    """A child's reply must render in the CHILD pane, not the root's widgets.

    `_render` reuses `self._stream_msg` when it is not None. A new pane with no
    saved state inherited the root pane's live widget references on switch, so
    the child's streamed reply was appended to the ROOT's (hidden) message widget
    — the agent answered and the tab stayed black.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.session_pane import fresh_state

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()

        # Give the root a live streaming widget, exactly as a prior turn would.
        await app._render(ev.TextDelta(text="root turn in progress"))
        await pilot.pause()
        root_widget = app._stream_msg
        assert root_widget is not None
        root_children = len(app._root_pane.scroll.children)

        pane = await _add_pane(app)
        pane.scroll.display = False
        pane.state = fresh_state(session_state=_SS(), assistant_id="nova-agent")
        await app._switch_to(pane)
        await pilot.pause()

        # Switching to a fresh pane must clear the inherited widget refs.
        assert app._stream_msg is None, "child pane inherited the root's stream widget"

        await app._render(ev.TextDelta(text="child reply"))
        await app._render(
            ev.AssistantMessage(text="child reply", agent_name="nova", agent_color="cyan")
        )
        await pilot.pause()

        # The reply is visible in the child's own scroll…
        assert len(pane.scroll.children) >= 1
        # …and the root's transcript was not touched.
        assert len(app._root_pane.scroll.children) == root_children
        assert app._stream_msg is not root_widget


def test_child_reply_renders_in_the_child_pane():
    asyncio.run(_drive_child_reply_lands_in_its_own_pane())


def test_fresh_state_clears_every_widget_reference():
    """Anything holding a widget must start empty in a new pane."""
    from novacode_cli.tui.session_pane import STATEFUL_ATTRS, fresh_state

    state = fresh_state()
    for name in (
        "_stream_msg",
        "_reason_msg",
        "_tool_group",
        "_tool_group_body",
        "_last_tool",
    ):
        assert state[name] is None, f"{name} must not carry over"
    assert "_home_banner" not in STATEFUL_ATTRS, "the banner is shared app chrome"
    assert state["_tool_components"] == {}
    # Todos are docked chrome now: the DATA is per-pane, not a widget ref.
    assert state["_todos"] == []
    assert state["_todos_agent"] is None
    assert state["_subagent_widgets"] == {}
    assert state["_seen"] == set()
    assert state["_turn_active"] is False

    # Every attribute the swap restores must have a defined starting value,
    # or the pane silently inherits the previous one.
    missing = [n for n in STATEFUL_ATTRS if n not in state]
    assert not missing, f"fresh_state is missing: {missing}"


def test_question_modal_answer_is_read_as_a_dict():
    """QuestionResponse is a TypedDict, so the answer is a KEY, not an attribute.

    Reading it with getattr() returned None and the fallback stringified the
    whole dict, so a new session was literally named "{'answer'".
    """
    from novacode_cli.ui.question_prompt import QuestionResponse

    response: QuestionResponse = {"answer": "parser: add retry", "selected_index": None}
    assert not hasattr(response, "answer")  # the trap
    assert response.get("answer") == "parser: add retry"

    # The parse the spawn flow performs on it.
    raw = str(response.get("answer") or "")
    name, _, task = raw.partition(":")
    assert name.strip() == "parser"
    assert task.strip() == "add retry"


# ── child wiring (stub supervisor: no subprocess) ────────────────────────────


class _StubSupervisor:
    """Records what the app asks of the supervisor."""

    def __init__(self) -> None:
        self.prompts: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.replies: list[tuple[str, str, object]] = []
        self.closed: list[str] = []
        self.capacity = False

    def at_capacity(self):
        return self.capacity

    async def send_prompt(self, sid, text, **kwargs):
        self.prompts.append((sid, text))
        return "p1"

    async def cancel(self, sid):
        self.cancelled.append(sid)

    async def reply_interrupt(self, sid, iid, result):
        self.replies.append((sid, iid, result))

    async def close(self, sid, **kw):
        self.closed.append(sid)
        return None


async def _drive_child_input_forwarded():
    app = _app()
    async with app.run_test():
        stub = _StubSupervisor()
        app._session_supervisor = stub
        pane = await _add_pane(app)
        await app._switch_to(pane)

        await app._dispatch_to_child(pane, "refactor the parser")
        assert stub.prompts == [(pane.sid, "refactor the parser")]
        assert pane.status == "running"


def test_input_in_a_child_tab_goes_to_that_process():
    asyncio.run(_drive_child_input_forwarded())


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/close", "/tabs close child-1", "continue working"])
async def test_child_input_never_cancels_a_running_root(command: str):
    from novacode_cli import ui_events as ev
    from novacode_cli.tui.session_pane import fresh_state

    app = _app()
    started = asyncio.Event()
    finish = asyncio.Event()
    cancelled = asyncio.Event()
    async with app.run_test() as pilot:
        stub = _StubSupervisor()
        app._session_supervisor = stub
        root = app._root_pane

        async def root_turn() -> None:
            app._turn_active = True
            await app._deliver(root, ev.StatusUpdate(message="working"))
            started.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            await app._deliver(
                root,
                ev.AssistantMessage(text="root completed", agent_name="nova", agent_color="cyan"),
            )

        root_worker = app.run_worker(root_turn(), group="turn")
        await asyncio.wait_for(started.wait(), timeout=5)
        child = await _add_pane(app)
        child.state = fresh_state(session_state=_SS())
        await app._switch_to(child)
        await pilot.pause()

        try:
            child_worker = app._dispatch(command)
            await child_worker.wait()
            await pilot.pause()
            assert not cancelled.is_set(), "Child input cancelled another session's turn worker"
            assert not root_worker.is_finished
            if command.startswith("/"):
                assert stub.closed == [child.sid]
                assert child not in app._panes
            else:
                assert stub.prompts == [(child.sid, command)]
                assert child.status == "running"
        finally:
            finish.set()
        await root_worker.wait()


@pytest.mark.asyncio
async def test_child_close_keeps_its_target_when_the_visible_tab_changes():
    from novacode_cli.tui.session_pane import fresh_state

    app = _app()
    async with app.run_test():
        stub = _StubSupervisor()
        app._session_supervisor = stub
        child = await _add_pane(app)
        child.state = fresh_state(session_state=_SS())
        await app._switch_to(child)

        worker = app._dispatch("/close")
        # Change the viewport before the worker gets its first event-loop turn.
        app._select_pane(app._root_pane)
        await worker.wait()

        assert stub.closed == [child.sid]
        assert app._active_pane is app._root_pane
        assert child not in app._panes


@pytest.mark.asyncio
async def test_root_input_keeps_its_owner_when_the_visible_tab_changes(
    monkeypatch: pytest.MonkeyPatch,
):
    from novacode_cli.tui.session_pane import fresh_state

    app = _app()
    async with app.run_test():
        stub = _StubSupervisor()
        app._session_supervisor = stub
        child = await _add_pane(app)
        child.state = fresh_state(session_state=_SS())
        received = []

        async def stream(text: str) -> None:
            received.append((app._active_pane.sid, text, app.agent))

        monkeypatch.setattr(app, "_stream_prompt", stream)
        root_agent = app.agent
        worker = app._dispatch("root task")
        app._select_pane(child)
        await worker.wait()

        assert received == [(app._root_pane.sid, "root task", root_agent)]
        assert not stub.prompts


@pytest.mark.asyncio
async def test_telegram_tab_close_preserves_another_running_session():
    import time
    from unittest.mock import AsyncMock

    from novacode_cli.remote.bridge import RemoteMessage, RemotePlatform

    app = _app()
    async with app.run_test():
        stub = _StubSupervisor()
        app._session_supervisor = stub
        running = await _add_pane(app, sid="running", title="running")
        running.status = "running"
        closing = await _add_pane(app, sid="closing", title="closing")
        message = RemoteMessage(
            RemotePlatform.TELEGRAM,
            7,
            "user",
            "2. closing",
            AsyncMock(),
            sender_id="42",
            thread_id=88,
        )
        app._remote_tab_closers = {
            app._telegram_picker_key(message): {
                "choices": {message.text: closing.sid},
                "expires": time.monotonic() + 300,
            }
        }

        assert await app._remote_route(message)

        assert stub.closed == [closing.sid]
        assert running in app._panes
        assert running.status == "running"
        assert not stub.cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["terminal", "telegram"])
async def test_busy_child_followup_is_sent_to_its_worker_as_live_input(
    monkeypatch: pytest.MonkeyPatch, origin: str
):
    from unittest.mock import AsyncMock

    from novacode_cli.remote.bridge import RemoteMessage, RemotePlatform
    from novacode_cli.remote.routing import RemoteRouter
    from novacode_cli.tui.session_pane import fresh_state

    app = _app()
    async with app.run_test():
        stub = _StubSupervisor()
        app._session_supervisor = stub
        send = AsyncMock(return_value="p-live")
        monkeypatch.setattr(stub, "send_prompt", send)
        child = await _add_pane(app)
        child.state = fresh_state(session_state=_SS())
        await app._switch_to(child)
        child.status = "running"
        child.child = object()
        app._sync_child_activity(child)

        if origin == "terminal":
            app._add_live_steer("Use the corrected filename")
            workers = [
                worker for worker in app.workers if worker.group == f"session-input-{child.sid}"
            ]
            await app.workers.wait_for_complete(workers)
        else:
            app._remote_router = RemoteRouter(topics={(7, child.sid): 88})
            message = RemoteMessage(
                RemotePlatform.TELEGRAM, 7, "user", "Use the corrected filename", AsyncMock(),
                thread_id=88,
            )
            assert await app._remote_route(message)

        assert send.await_count == 1
        assert send.await_args.args == (child.sid, "Use the corrected filename")
        assert send.await_args.kwargs["steer"] is True
        assert not app._live_steers
        assert not child.state["session_state"].steering_instructions


async def _drive_child_rejects_other_slash():
    app = _app()
    async with app.run_test():
        stub = _StubSupervisor()
        app._session_supervisor = stub
        pane = await _add_pane(app)
        await app._switch_to(pane)

        await app._dispatch_to_child(pane, "/model")
        assert stub.prompts == []  # not forwarded as a prompt


def test_unsupported_slash_in_child_tab_is_not_forwarded():
    asyncio.run(_drive_child_rejects_other_slash())


async def _drive_cancel_is_per_session():
    app = _app()
    async with app.run_test():
        stub = _StubSupervisor()
        app._session_supervisor = stub
        pane = await _add_pane(app)
        await app._switch_to(pane)

        killed = []
        app.workers.cancel_all = lambda: killed.append("all")  # type: ignore[assignment]
        app.action_cancel_turn()
        await asyncio.sleep(0.05)

        assert stub.cancelled == [pane.sid]
        # cancel_all() would also kill the supervisor's child readers and the
        # remote consumer, detaching every other session.
        assert killed == []


def test_escape_cancels_only_the_active_session():
    asyncio.run(_drive_cancel_is_per_session())


async def _drive_hidden_interrupt_does_not_steal_screen():
    app = _app()
    async with app.run_test() as pilot:
        app._session_supervisor = _StubSupervisor()
        hidden = await _add_pane(app)  # not switched to

        await app._on_child_message(
            hidden.sid, {"t": "interrupt", "id": "i1", "kind": "tool", "payload": {}}
        )
        await pilot.pause()

        assert hidden.status == "needs-approval"
        assert hidden.pending_interrupt is not None  # held for later
        # No modal was pushed over the visible session.
        assert app.screen is app.screen_stack[0]


def test_background_approval_flags_the_tab_without_stealing_focus():
    asyncio.run(_drive_hidden_interrupt_does_not_steal_screen())


async def _drive_child_events_reach_the_pane():
    app = _app()
    async with app.run_test():
        app._session_supervisor = _StubSupervisor()
        hidden = await _add_pane(app)

        await app._on_child_message(
            hidden.sid,
            {
                "t": "ev",
                "c": "AssistantMessage",
                "d": {
                    "text": "from the child",
                    "agent_name": "nova",
                    "agent_color": "cyan",
                    "is_subagent": False,
                },
            },
        )
        assert len(hidden.buffer) == 1
        assert hidden.buffer[0].text == "from the child"

        await app._on_child_message(hidden.sid, {"t": "turn_done", "id": "p1", "ok": True})
        assert hidden.status == "idle"


def test_child_events_are_decoded_into_the_pane():
    asyncio.run(_drive_child_events_reach_the_pane())


async def _drive_exit_marks_crashed():
    app = _app()
    async with app.run_test():
        app._session_supervisor = _StubSupervisor()
        pane = await _add_pane(app)
        await app._on_child_message(pane.sid, {"t": "exited", "code": 3, "crashed": True})
        assert pane.status == "crashed"


def test_child_crash_shows_on_the_tab():
    asyncio.run(_drive_exit_marks_crashed())


# ── tab bar ──────────────────────────────────────────────────────────────────


async def _drive_tabs_visibility():
    from textual.widgets import Tabs

    app = _app()
    async with app.run_test() as pilot:
        tabs = app.query_one("#session-tabs", Tabs)
        app._refresh_tabs()
        await pilot.pause()
        assert tabs.display is True, "single sessions expose the new-session action"

        await _add_pane(app)
        app._refresh_tabs()
        await pilot.pause()
        assert tabs.display is True


def test_tab_bar_is_available_with_one_or_more_sessions():
    asyncio.run(_drive_tabs_visibility())


async def _drive_goto_session():
    app = _app()
    async with app.run_test() as pilot:
        other = await _add_pane(app)
        app.action_goto_session(2)
        await pilot.pause()
        await asyncio.sleep(0.05)
        assert app._active_pane is other

        app.action_goto_session(1)
        await pilot.pause()
        await asyncio.sleep(0.05)
        assert app._active_pane is app._root_pane

        app.action_goto_session(99)  # out of range -> no change
        await pilot.pause()
        assert app._active_pane is app._root_pane


def test_alt_number_jumps_between_sessions():
    asyncio.run(_drive_goto_session())


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v", "--assert=plain"]))


async def test_saved_sessions_screen_deletes_ticked_sessions_at_once(tmp_path):
    from langchain_core.messages import HumanMessage
    from textual.widgets import Button, SelectionList

    from novacode_cli.session.session_persistence import SessionManager
    from novacode_cli.tui.screens import ConfirmModal, SessionsScreen

    app = _app()
    async with app.run_test(size=(120, 40)) as pilot:
        sm = SessionManager(tmp_path / "sessions")
        for n in ("a", "b", "c"):
            sm.save_session(
                session_id=f"bulk-{n}",
                thread_id=f"t-{n}",
                messages=[HumanMessage(content="hi")],
                assistant_id="nova-agent",
                current_task="bulk",
            )
        screen = SessionsScreen(sm, None)
        app.push_screen(screen)
        for _ in range(30):
            await pilot.pause()
        sl = screen.query_one("#sessions", SelectionList)
        assert sl.option_count == 3
        sl.select("bulk-a")
        sl.select("bulk-c")
        screen.query_one("#delete", Button).press()
        for _ in range(30):
            await pilot.pause()
            if isinstance(app.screen, ConfirmModal):
                break
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("y")
        for _ in range(200):  # deletion runs in a thread (it may call Docker)
            await pilot.pause(0.05)
            if screen.query_one("#sessions", SelectionList).option_count == 1:
                break
        assert [m.session_id for m in sm.list_sessions(limit=20)] == ["bulk-b"]
