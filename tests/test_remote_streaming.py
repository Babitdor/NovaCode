"""Live responses preserve platform formatting, routing, and UI responsiveness."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from novacode_cli import ui_events as ev
from novacode_cli.remote.bridge import BridgeConfig, RemoteBridgeManager, RemotePlatform
from novacode_cli.remote.discord_format import render as discord_render
from novacode_cli.remote.streaming import PagedEditor, RemoteAnswerStream
from novacode_cli.remote.telegram_bridge import TelegramBridge
from tests.test_tui_sessions import _add_pane, _app, isolated_session_config  # noqa: F401


async def test_pages_grow_shrink_and_retry_without_losing_middle_pages():
    sent, edited, deleted = [], [], []

    async def send(body):
        sent.append(body)
        return len(sent)

    async def edit(mid, body):
        edited.append((mid, body))

    async def delete(mid):
        deleted.append(mid)

    editor = PagedEditor(
        lambda text: [text[i : i + 5] for i in range(0, len(text), 5)], send, edit, delete
    )
    await editor("abcdefghijklmno")
    assert sent == ["abcde", "fghij", "klmno"]
    await editor("NEW", True)
    assert edited == [(1, "NEW")]
    assert deleted == [3, 2]
    assert len(editor.pages) == 1


def test_discord_pages_keep_code_fences_and_all_output():
    text = (
        "# Result\n\n```python\n"
        + "\n".join(f"print('line {i}')" for i in range(1000))
        + "\n```\n\nDone."
    )
    pages = discord_render(text)
    assert len(pages) > 1
    assert all(len(page) <= 2000 and page.count("```") % 2 == 0 for page in pages)
    assert sum(page.count("line 999") for page in pages) == 1
    assert "Done." in pages[-1]


async def test_answer_stream_coalesces_and_never_duplicates_final_text():
    edits = []
    live = asyncio.Event()

    async def edit(text, final=False):
        edits.append((text, final))
        if not final:
            live.set()

    stream = RemoteAnswerStream(edit, interval=0.02)
    stream.start()
    for text in ("Hello", " **world", "**"):
        stream.feed(ev.TextDelta(text))
    await asyncio.wait_for(live.wait(), timeout=5)
    stream.feed(ev.AssistantMessage(text="Hello **world**", agent_name="Nova", agent_color="cyan"))
    assert await stream.finalize("Hello **world**")
    assert edits == [("Hello **world**", False), ("Hello **world**", True)]
    assert stream.task is None


async def test_answer_retry_and_error_are_visible():
    calls = []
    retried = asyncio.Event()

    async def edit(text, final=False):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("rate limited")
        retried.set()

    stream = RemoteAnswerStream(edit, interval=0.01)
    stream.start()
    stream.feed(ev.TextDelta("Live answer"))
    await asyncio.wait_for(retried.wait(), timeout=5)
    assert len(calls) >= 2
    stream.feed(ev.Error(message="Upstream unavailable"))
    assert await stream.finalize()
    assert "Task failed" in calls[-1] and "Upstream unavailable" in calls[-1]


async def test_telegram_editors_are_independent_topic_aware_and_keep_every_page():
    bridge = TelegramBridge(BridgeConfig(RemotePlatform.TELEGRAM, "token", 123), asyncio.Queue())
    calls = []

    async def api(method, params, **kwargs):
        calls.append((method, params))
        return {"ok": True, "result": {"message_id": len(calls)}}

    bridge._api_call = api
    route = {"sid": "session-a", "thread": 42}
    status, answer = bridge._editor(123, route), bridge._editor(123, route)
    await status("**Working**\n\n> ✓ `read_file(a.py)`")
    await answer("```python\n" + "\n".join(f"line {i} <x>" for i in range(1000)) + "\n```", True)
    sends = [payload for method, payload in calls if method == "sendMessage"]
    assert len(sends) > 2
    assert all(
        payload["message_thread_id"] == 42 and payload["parse_mode"] == "HTML" for payload in sends
    )
    assert sum("line 999" in payload["text"] for payload in sends) == 1
    assert all(
        payload["text"].count("<pre>") == payload["text"].count("</pre>") for payload in sends
    )
    assert set(bridge._owner.values()) == {"session-a"}


async def test_manager_uses_only_connected_configured_bridges():
    manager = RemoteBridgeManager(asyncio.Queue())
    live = SimpleNamespace(is_connected=True, stream_target=AsyncMock(return_value="live"))
    offline = SimpleNamespace(is_connected=False, stream_target=AsyncMock())
    manager.bridges = lambda: [live, offline]
    assert await manager.stream_targets(sid="root") == ["live"]
    live.stream_target.assert_awaited_once_with(sid="root")
    offline.stream_target.assert_not_called()


async def test_enabling_remote_after_launch_starts_one_consumer():
    app = _app()
    async with app.run_test():
        app.session_state._remote_message_queue = asyncio.Queue()
        app._ensure_remote_consumer()
        worker = app._remote_consumer_worker
        app._ensure_remote_consumer()
        assert app._remote_consumer_worker is worker and not worker.is_finished
        worker.cancel()


async def test_new_topic_joins_current_local_response_and_keeps_streaming(monkeypatch):
    app = _app()
    updates = []
    painted = asyncio.Event()

    async def edit(text, final=False):
        updates.append((text, final))
        painted.set()

    target = SimpleNamespace(
        chat_id=123,
        route={"thread": 42},
        edit_fn=AsyncMock(),
        answer_edit_fn=edit,
        reply_fn=AsyncMock(),
    )
    bridge = SimpleNamespace(
        _config=SimpleNamespace(chat_id=123),
        ensure_session_topic=AsyncMock(return_value=42),
        post=AsyncMock(),
        stream_target=AsyncMock(return_value=target),
    )

    # A bridge instance is the connection identity (normally a hashable object).
    class Connection:
        pass

    connection = Connection()
    connection.__dict__.update(bridge.__dict__)
    monkeypatch.setattr(app, "_remote_telegram_bridges", lambda: [connection])
    async with app.run_test():
        pane = app._root_pane
        pane.status = "running"
        pane.remote_prompt = "Original terminal prompt"
        app._feed_remote(pane, ev.TextDelta("Already running"))
        await asyncio.gather(app._open_remote_topics(pane), app._open_remote_topics(pane))
        await asyncio.wait_for(painted.wait(), 5)
        assert updates == [("Already running", False)]
        connection.stream_target.assert_awaited_once_with(sid="root")
        app.session_state._remote_bridge_manager = SimpleNamespace(
            stream_targets=AsyncMock(return_value=[target]),
            bridges=lambda *_args: [],
        )
        assert await app._create_local_remote_streams("Original prompt") == []
        app._feed_remote(pane, ev.TextDelta(" — more output"))
        app._feed_remote(
            pane,
            ev.AssistantMessage(
                text="Already running — more output",
                agent_name="Nova",
                agent_color="cyan",
            ),
        )
        pane.status = "idle"
        await app._finish_remote_mirrors(pane)
        assert updates[-1] == ("Already running — more output", True)
        assert sum(final for _text, final in updates) == 1
        assert not pane.remote_mirrors
        assert pane.remote_snapshot is None
        target.reply_fn.assert_awaited_once_with("**You · terminal**\n\nOriginal terminal prompt")


async def test_hidden_child_topic_streams_its_own_response_and_cancellation():
    app = _app()
    edit = AsyncMock()
    target = SimpleNamespace(
        chat_id=123,
        route={"thread": 43},
        edit_fn=AsyncMock(),
        answer_edit_fn=edit,
        reply_fn=AsyncMock(),
    )

    class Connection:
        _config = SimpleNamespace(chat_id=123)
        stream_target = AsyncMock(return_value=target)

    async with app.run_test():
        pane = await _add_pane(app, sid="hidden", title="reviewer")
        pane.status = "running"
        app._feed_remote(app._root_pane, ev.TextDelta("Main session"))
        app._feed_remote(pane, ev.TextDelta("Child session"))
        await app._attach_running_remote_topic(pane, Connection(), 43)
        app._feed_remote(pane, ev.Cancelled())
        await app._finish_remote_turn(pane)
        assert "Child session" in edit.call_args.args[0]
        assert "Task stopped" in edit.call_args.args[0]
        assert "Main session" not in edit.call_args.args[0]
        assert not pane.remote_mirrors
        assert pane.remote_snapshot is None


async def test_topic_attachment_discards_a_turn_that_finished_during_setup():
    app = _app()
    entered, release = asyncio.Event(), asyncio.Event()
    target = SimpleNamespace(edit_fn=AsyncMock(), answer_edit_fn=AsyncMock())

    class Connection:
        _config = SimpleNamespace(chat_id=123)

        async def stream_target(self, **_kwargs):
            entered.set()
            await release.wait()
            return target

    async with app.run_test():
        pane = app._root_pane
        pane.status = "running"
        app._feed_remote(pane, ev.TextDelta("Finishing"))
        attaching = asyncio.create_task(app._attach_running_remote_topic(pane, Connection(), 42))
        await asyncio.wait_for(entered.wait(), 5)
        await app._finish_remote_mirrors(pane)
        release.set()
        await attaching
        assert not pane.remote_mirrors
        target.answer_edit_fn.assert_not_awaited()


async def test_gateway_attachment_during_local_prompt_does_not_duplicate_stream(monkeypatch):
    app = _app()
    entered, release = asyncio.Event(), asyncio.Event()

    async def reply(text):
        entered.set()
        await release.wait()

    target = SimpleNamespace(
        chat_id=123, route={"thread": 42}, reply_fn=AsyncMock(side_effect=reply),
        edit_fn=AsyncMock(), answer_edit_fn=AsyncMock(),
    )

    class Connection:
        _config = SimpleNamespace(chat_id=123)
        stream_target = AsyncMock(return_value=target)

    monkeypatch.setattr(app, "_sync_remote_topics", AsyncMock())
    async with app.run_test():
        app.session_state._remote_bridge_manager = SimpleNamespace(
            stream_targets=AsyncMock(return_value=[target]),
        )
        pane = app._root_pane
        pane.status = "running"
        pane.remote_prompt = "Local prompt"
        app._feed_remote(pane, ev.TextDelta("Live answer"))
        starting = asyncio.create_task(app._start_local_remote_stream("Local prompt"))
        await asyncio.wait_for(entered.wait(), 5)
        attaching = asyncio.create_task(app._attach_running_remote_topic(pane, Connection(), 42))
        release.set()
        try:
            await asyncio.wait_for(asyncio.gather(starting, attaching), 5)
            assert not pane.remote_mirrors
            assert len(app._local_remote_streams) == 1
            target.reply_fn.assert_awaited_once()
            app._feed_remote(pane, ev.TextDelta("More output"))
        finally:
            await app._finish_remote_mirrors(pane)
            await app._finish_local_remote_stream()
        assert sum(call.args[1] for call in target.answer_edit_fn.await_args_list) == 1


@pytest.mark.parametrize("prompt_delivery_fails", [False, True])
async def test_local_tui_turn_streams_answer_and_tools_to_both_platforms(
    monkeypatch, prompt_delivery_fails
):
    app = _app()
    outputs = {"discord": [], "telegram": []}
    live = {key: asyncio.Event() for key in outputs}
    targets = []
    for platform in outputs:

        async def edit_status(text, final=False, key=platform):
            outputs[key].append(("status", text, final))

        async def edit_answer(text, final=False, key=platform):
            outputs[key].append(("answer", text, final))
            if not final:
                live[key].set()

        targets.append(
            SimpleNamespace(
                edit_fn=edit_status, answer_edit_fn=edit_answer,
                reply_fn=AsyncMock(
                    side_effect=RuntimeError("Discord unavailable") if prompt_delivery_fails else None
                ),
            )
        )

    async def fake_stream(text, assistant_id=None):
        for _target, status, answer in app._local_remote_streams:
            answer.interval = 0.01
            status._interval = 0.01
        app._feed_remote(
            None, ev.ToolCall(name="read_file", display_str="read_file(a.py)", icon="", call_id="t")
        )
        app._feed_remote(
            None, ev.ToolResult(call_id="t", preview="OK", full_output="OK", is_error=False)
        )
        app._feed_remote(None, ev.TextDelta("**Answer**\n\nWorking result"))
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in live.values())), timeout=5
        )
        for records in outputs.values():
            assert any(kind == "answer" and not final for kind, _text, final in records)
        app._feed_remote(
            None,
            ev.AssistantMessage(
                text="**Answer**\n\nWorking result", agent_name="Nova", agent_color="cyan"
            ),
        )

    monkeypatch.setattr(app, "_do_stream", fake_stream)
    for name in (
        "_save_session",
        "_update_context_breakdown",
        "_check_context",
        "_drain_deferred_commands",
        "_drain_deferred_prompts",
    ):
        monkeypatch.setattr(app, name, AsyncMock())
    async with app.run_test():
        app.session_state._remote_bridge_manager = SimpleNamespace(
            stream_targets=AsyncMock(return_value=targets),
            bridges=lambda *_args: [],
        )
        prompt = "Inspect a.py\n\n" + "Keep every detail. " * 150
        await app._stream_prompt(prompt)
        for target in targets:
            target.reply_fn.assert_awaited_once_with(f"**You · terminal**\n\n{prompt}")
        for records in outputs.values():
            assert any(
                kind == "status" and "read_file(a.py)" in text for kind, text, _final in records
            )
            assert sum(kind == "answer" and final for kind, _text, final in records) == 1
            assert any(
                kind == "answer" and final and text == "**Answer**\n\nWorking result"
                for kind, text, final in records
            )
        assert app._local_remote_streams == []


async def test_local_child_prompt_attaches_its_thread_without_reconnect():
    app = _app()
    target = SimpleNamespace(
        chat_id=123, route={"thread": 43}, edit_fn=AsyncMock(),
        answer_edit_fn=AsyncMock(), reply_fn=AsyncMock(),
    )

    class Connection:
        _config = SimpleNamespace(chat_id=123, platform=RemotePlatform.DISCORD)
        ensure_session_topic = AsyncMock(return_value=43)
        post = AsyncMock()
        stream_target = AsyncMock(return_value=target)

    connection = Connection()
    async with app.run_test():
        app.session_state._remote_bridge_manager = SimpleNamespace(
            bridges=lambda platform=None: [connection] if platform == RemotePlatform.DISCORD else [],
        )
        pane = await _add_pane(app, sid="review", title="Reviewer")
        pane.child = object()
        app._session_supervisor = SimpleNamespace(send_prompt=AsyncMock(return_value="p1"))
        await app._dispatch_to_child(pane, "Review my changes")
        try:
            connection.stream_target.assert_awaited_once_with(sid="review")
            target.reply_fn.assert_awaited_once_with("**You · terminal**\n\nReview my changes")
            app._feed_remote(pane, ev.TextDelta("Child answer"))
        finally:
            await app._finish_remote_mirrors(pane)
        assert target.answer_edit_fn.await_args.args[0] == "Child answer"


async def test_discord_status_and_answer_have_independent_pages_and_no_mentions():
    discord = pytest.importorskip("discord")
    from novacode_cli.remote.discord_bridge import DiscordBridge

    messages, sends = [], []

    async def send(body, **kwargs):
        assert isinstance(kwargs["allowed_mentions"], discord.AllowedMentions)
        assert not kwargs["allowed_mentions"].everyone
        assert not kwargs["allowed_mentions"].users
        sends.append(body)
        message = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        messages.append(message)
        return message

    bridge = DiscordBridge(BridgeConfig(RemotePlatform.DISCORD, "token", "123"), asyncio.Queue())
    channel = SimpleNamespace(send=send)
    status, answer = bridge._editor(channel), bridge._editor(channel)
    await status("**Working**\n\n> ✓ `read_file(a.py)`")
    await answer("```python\n" + "x = 1\n" * 700 + "```", True)
    assert len(messages) >= 4
    await answer("**Finished**", True)
    messages[1].edit.assert_awaited_once()
    assert all(message.delete.await_count == 1 for message in messages[2:])
    messages[0].edit.assert_not_called()


async def test_stopping_remote_blocks_captured_editors():
    from novacode_cli.remote.streaming import connected_editor

    bridge = SimpleNamespace(is_connected=True)
    underlying = AsyncMock()
    edit = connected_editor(bridge, underlying)
    await edit("Live")
    bridge.is_connected = False
    with pytest.raises(RuntimeError, match="stopped"):
        await edit("More output")
    assert underlying.await_count == 1


async def test_child_remote_turn_streams_without_duplicate_reply():
    app = _app()
    answer_edit, reply = AsyncMock(), AsyncMock()
    msg = SimpleNamespace(
        text="Review",
        user_name="me",
        edit_fn=AsyncMock(),
        answer_edit_fn=answer_edit,
        reply_fn=reply,
        react_fn=None,
    )
    async with app.run_test():
        pane = await _add_pane(app, sid="child-remote", title="reviewer")
        pane.child = object()
        app._session_supervisor = SimpleNamespace(send_prompt=AsyncMock(return_value="p1"))
        await app._remote_child_turn(pane, msg)
        app._feed_remote(pane, ev.TextDelta("Review result"))
        app._feed_remote(
            pane, ev.AssistantMessage(text="Review result", agent_name="Nova", agent_color="cyan")
        )
        await app._finish_remote_turn(pane)
        assert answer_edit.call_args.args == ("**[reviewer]** Review result", True)
        reply.assert_not_awaited()
        assert not pane.remote_turns


async def test_telegram_flood_control_delays_next_request_without_plain_fallback(monkeypatch):
    bridge = TelegramBridge(BridgeConfig(RemotePlatform.TELEGRAM, "token", 123), asyncio.Queue())
    responses = [
        {
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": 120},
        },
        {"ok": True, "result": {"message_id": 1}},
    ]
    requests = []

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return responses.pop(0)

    def post(url, **kwargs):
        requests.append(kwargs["json"])
        return Response()

    monkeypatch.setattr(bridge, "_ensure_session", lambda: SimpleNamespace(post=post))
    sleep = AsyncMock()
    monkeypatch.setattr("novacode_cli.remote.telegram_bridge.asyncio.sleep", sleep)
    # The refused send is resent after the named pause, not dropped (that lost
    # whole responses), and never as a plain-text fallback.
    assert await bridge._send_html("sendMessage", {"chat_id": 123}, "<b>Hi</b>")
    assert sleep.await_args.args[0] > 119
    assert len(requests) == 2 and all(params["parse_mode"] == "HTML" for params in requests)


async def test_stream_buffer_stays_bounded_and_reports_truncation():
    edit = AsyncMock()
    stream = RemoteAnswerStream(edit)
    stream.feed(ev.TextDelta("x" * 300_000))
    assert len(stream.text) == 256_000
    assert await stream.finalize()
    assert "exceeded" in edit.await_args.args[0]


async def test_ctrl_b_agent_stream_is_isolated_from_foreground_and_finishes(monkeypatch):
    app = _app()
    answer_edit, status_edit = AsyncMock(), AsyncMock()
    target = SimpleNamespace(edit_fn=status_edit, answer_edit_fn=answer_edit, reply_fn=AsyncMock())

    async def fake_stream(*args, **kwargs):
        yield ev.ToolCall(name="read_file", display_str="read_file(bg.py)", icon="", call_id="bg")
        yield ev.ToolResult(call_id="bg", preview="OK", full_output="OK", is_error=False)
        yield ev.TextDelta("Background result")
        yield ev.AssistantMessage(text="Background result", agent_name="Nova", agent_color="cyan")
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.agent_stream.run_agent_stream", fake_stream)
    async with app.run_test():
        app.session_state._remote_bridge_manager = SimpleNamespace(
            stream_targets=AsyncMock(return_value=[target])
        )
        await app._bg_agent_worker("Inspect bg.py", 1).wait()
        assert answer_edit.await_args.args == ("Background result", True)
        assert "bg[1]" in status_edit.await_args.args[0]
        assert "read_file(bg.py)" in status_edit.await_args.args[0]
        target.reply_fn.assert_not_awaited()
        assert app._local_remote_streams == []


async def test_live_edits_give_way_while_rate_limited_but_the_final_one_waits():
    from novacode_cli.remote.streaming import connected_editor

    bridge = SimpleNamespace(is_connected=True, cooling_down=True)
    editor = AsyncMock()
    edit = connected_editor(bridge, editor)

    with pytest.raises(RuntimeError, match="rate-limiting"):
        await edit("partial answer", False)
    await edit("final answer", True)
    editor.assert_awaited_once_with("final answer", True)


async def test_the_final_answer_outlasts_a_long_rate_limit_pause():
    """At 15 s, a "retry after 25" cut the final edit off and the answer was lost."""
    from novacode_cli.remote import streaming

    assert streaming.FINAL_DELIVERY_TIMEOUT >= 60
    edit = AsyncMock()
    stream = RemoteAnswerStream(edit)
    stream.feed(ev.TextDelta("the answer"))
    assert await stream.finalize()
    assert edit.await_args.args == ("the answer", True)


async def test_narration_is_taken_back_so_the_answer_comes_after_the_diffs():
    """A turn's chat reads: status, diff previews, then the answer -- last."""
    import asyncio

    from novacode_cli import ui_events as ev
    from novacode_cli.remote.streaming import RemoteAnswerStream

    calls: list[str] = []

    async def edit(text, final=False):
        calls.append(text)

    answer = RemoteAnswerStream(edit, interval=0.02)
    answer.start()
    answer.feed(ev.TextDelta("Let me look at the parser."))
    await asyncio.sleep(0.1)
    assert calls == ["Let me look at the parser."], "narration streams live at first"
    answer.feed(ev.ToolCall(name="edit_file", display_str="edit_file(a.py)", icon="", call_id="c1"))
    await asyncio.sleep(0.1)
    assert calls[-1] == "", "then it is deleted once a tool call shows it was narration"
    answer.feed(ev.TextDelta("Fixed it."))
    assert await answer.finalize()
    assert calls[-1] == "Fixed it."


async def test_an_empty_edit_deletes_every_page():
    from novacode_cli.remote.streaming import PagedEditor

    sent, deleted = [], []

    async def send(body):
        sent.append(body)
        return len(sent)

    async def noop(*a):
        return None

    async def delete(message):
        deleted.append(message)

    editor = PagedEditor(lambda text: [text[:5], text[5:]], send, noop, delete)
    await editor("hello world")
    await editor("")
    assert deleted == [2, 1] and editor.pages == []


async def test_an_image_the_agent_read_reaches_each_remote_once():
    from novacode_cli.file_ops import FileOperationRecord

    def read(path):
        return FileOperationRecord("read_file", path, None, None)

    app = _app()
    phone = SimpleNamespace(read_image_fn=AsyncMock())
    chat = SimpleNamespace(read_image_fn=AsyncMock())
    image = read("shot.png")
    image.read_image = "shot.png"
    async with app.run_test():
        app._remote_msg = phone
        app._local_remote_streams = [(phone, None, None), (chat, None, None)]
        app._feed_remote(app._root_pane, ev.FileOp(record=image))
        app._feed_remote(app._root_pane, ev.FileOp(record=read("a.py")))
        await asyncio.sleep(0)
        app._remote_msg = None
        app._local_remote_streams = []
    phone.read_image_fn.assert_awaited_once()
    chat.read_image_fn.assert_awaited_once()
    assert phone.read_image_fn.call_args.args[0] == "shot.png"
