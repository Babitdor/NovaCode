"""NovaConnect v2: typed transcripts from UI events, sessions, images, uploads and push."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from types import SimpleNamespace

from novacode_cli import ui_events as ev
from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.mobile_bridge import MobileBridge
from novacode_cli.remote.mobile_feed import OUTPUT, PAGE_BYTES, Feed, parse_question
from novacode_cli.remote.status import RemoteStatusLine, feed


def _bridge(relay=None) -> tuple[MobileBridge, asyncio.Queue]:
    queue: asyncio.Queue = asyncio.Queue()
    bridge = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "t" * 43, "47801"), queue, port=1, relay=relay
    )
    bridge._connected = True
    return bridge, queue


async def _tool(bridge: MobileBridge, name: str, **args):
    response = await bridge.call(
        {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    )
    result = response["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


def _png(size=(32, 20)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGBA", size, (200, 30, 60, 255)).save(out, "PNG")
    return out.getvalue()


def test_a_turn_folds_into_typed_items_in_order() -> None:
    f = Feed("root", "cli", "NovaCode")
    f.begin_turn()
    f.event(ev.ReasoningDelta("Let me look"))
    f.event(ev.TextDelta("Checking the "))
    f.event(ev.TextDelta("tests."))
    f.event(ev.AssistantMessage("Checking the tests.", "Nova", "#fff"))
    f.event(
        ev.ToolCall(
            "execute", "execute(pytest -q)", "⚙", args={"command": "pytest -q"}, call_id="c1"
        )
    )
    f.event(ev.ToolCall("read_file", "subagent read", "⚙", is_main_agent=False, call_id="sub"))
    f.event(ev.ToolResult("2 failed", is_error=True, full_output="x" * (OUTPUT + 10), call_id="c1"))
    record = SimpleNamespace(
        diff="-a\n+b",
        display_path="app.py",
        metrics=SimpleNamespace(lines_added=1, lines_removed=1),
    )
    f.event(ev.ToolCall("edit_file", "edit_file(app.py)", "✎", call_id="c2"))
    f.event(ev.FileOp(record, full_output="ok", call_id="c2"))
    f.event(ev.TodoUpdate([{"content": "Fix", "status": "in_progress"}]))
    f.event(ev.TodoUpdate([{"content": "Fix", "status": "completed"}]))
    f.event(ev.SubagentTask("t1", subagent_type="Serena", label="trace calls"))
    f.event(ev.SubagentPreview("t1", "tool", "grep handler"))
    f.event(
        ev.SubagentTask(
            "t1", status="done", subagent_type="Serena", label="trace calls", duration_ms=2500
        )
    )
    f.event(ev.TeamNote("nova", "serena", "take app.py"))
    f.event(ev.TextDelta("Done"))
    f.end_turn()

    kinds = [(i["kind"], i.get("deleted")) for i in f.items]
    assert kinds == [
        ("thinking", None),
        ("assistant", None),
        ("tool", None),
        ("tool", None),
        ("todos", None),
        ("subagent", None),
        ("team", None),
        ("assistant", None),
    ]
    thinking, said, run, edit, todos, sub, team, tail = f.items
    assert thinking["text"] == "Let me look" and thinking["active"] is False
    assert said["text"] == "Checking the tests." and said["streaming"] is False
    assert run["ok"] is False and run["running"] is False and run["truncated"] is True
    assert len(run["output"]) == OUTPUT and len(f.full[run["id"]]) == OUTPUT + 10
    assert run["input"] == '{"command": "pytest -q"}'
    assert edit["diff"] == "-a\n+b" and edit["added"] == 1 and edit["ok"] is True
    assert todos["todos"] == [{"content": "Fix", "status": "completed"}], "one card, updated"
    assert sub["status"] == "done" and sub["preview"] == "grep handler" and sub["duration"] == 2.5
    assert team == {**team, "sender": "nova", "to": "serena", "report": False}
    assert tail["streaming"] is False and f.running is False


def test_a_discarded_preview_disappears_and_changes_page_by_rev() -> None:
    f = Feed("root", "cli", "NovaCode")
    f.event(ev.TextDelta("internal"))
    rev = f.rev
    f.event(ev.TextDiscard())
    items, last, more = f.page(rev)
    assert items == [{"id": "1", "kind": "assistant", "rev": last, "deleted": True}] and not more

    big = Feed("root", "cli", "NovaCode")
    for n in range(60):
        big.add("assistant", text=str(n) * 3000)
    first, rev1, more = big.page(0)
    assert more and len(json.dumps(first)) < PAGE_BYTES + 10_000
    rest, _, more2 = big.page(rev1)
    assert first[-1]["id"] != rest[0]["id"]


def test_questions_parse_their_options() -> None:
    text = (
        "❓ **Question:** Which?\n\n**Options:**\n1. Ship it\n2. Wait\n\n_Reply with the number._"
    )
    assert parse_question(text) == ("❓ **Question:** Which?", ["Ship it", "Wait"])
    assert parse_question("plain") == ("plain", [])


def test_status_lines_hand_the_phone_raw_events() -> None:
    async def scenario():
        bridge, _ = _bridge()
        target = await bridge.stream_target()
        status = RemoteStatusLine(target.edit_fn)
        feed(status, ev.ToolCall("ls", "ls(.)", "⚙", call_id="a"))
        feed(status, ev.ToolResult("3 files", call_id="a", full_output="a\nb\nc"))
        items, _ = await _tool(bridge, "read_task", taskId="cli", since=0)
        tool = next(i for i in items["items"] if i["kind"] == "tool")
        assert tool["output"] == "a\nb\nc" and tool["ok"] is True

        # The answer stream and the diff posts are skipped once events arrive.
        await target.answer_edit_fn("Done.", True)
        await target.reply_fn("✏️ `a.py` · +1\n```diff\n+x\n```")
        kinds = [i["kind"] for i in bridge._feeds["root"].items]
        assert kinds == ["tool"]

    asyncio.run(scenario())


def test_sessions_are_tasks_and_messages_reach_their_session() -> None:
    async def scenario():
        bridge, queue = _bridge()
        root_tid = await bridge.ensure_session_topic("root", "s0", "main")
        tid = await bridge.ensure_session_topic("pane-2", "s1", "Refactor")
        assert tid != root_tid
        await bridge.post("Session **Refactor** connected.", thread_id=tid, sid="pane-2")
        listing, _ = await _tool(bridge, "list_tasks")
        assert [(t["id"], t["title"], t["main"]) for t in listing["tasks"]] == [
            ("cli", "NovaCode", True),
            ("pane-2", "Refactor", False),
        ]
        sent, error = await _tool(bridge, "send_message", taskId="pane-2", text="rename it")
        assert not error and sent["started"]
        message = queue.get_nowait()
        assert message.thread_id == tid and message.route == {"sid": "pane-2", "thread": tid}
        assert message.chat_id == bridge._config.chat_id
        page, _ = await _tool(bridge, "read_task", taskId="pane-2", since=0)
        assert [i["kind"] for i in page["items"]] == ["notice", "user"] and page[
            "state"
        ] == "running"
        assert page["startedAt"] > 0, "the phone times the turn from when it began"

        # While it runs, another message is a steer, not a new turn.
        steer, _ = await _tool(bridge, "send_message", taskId="pane-2", text="also tests")
        assert steer["steered"] and not steer["started"]

        await bridge.close_topic(tid)
        _, error = await _tool(bridge, "read_task", taskId="pane-2", since=0)
        assert error, "a closed session is gone"

    asyncio.run(scenario())


def test_images_from_nova_and_from_the_phone(tmp_path) -> None:
    async def scenario():
        bridge, queue = _bridge()
        (tmp_path / "chart.png").write_bytes(_png((2400, 1200)))
        target = await bridge.stream_target()
        await target.image_preview_fn("Here: ![chart](chart.png)", str(tmp_path))
        await target.read_image_fn("/chart.png", str(tmp_path))
        await target.image_preview_fn("![outside](../../etc/x.png)", str(tmp_path))
        page, _ = await _tool(bridge, "read_task", since=0)
        images = [i for i in page["items"] if i["kind"] == "image"]
        assert len(images) == 2 and images[0]["width"] == 1280 and images[0]["height"] == 640

        data, offset = "", 0
        while offset is not None:
            chunk, _ = await _tool(bridge, "read_image", id=images[0]["image"], offset=offset)
            data += chunk["data"]
            offset = chunk["next"]
        assert base64.b64decode(data)[:2] == b"\xff\xd8", "a JPEG"

        # The phone sends a photo in pieces, then a message that uses it.
        encoded = base64.b64encode(_png()).decode()
        up, _ = await _tool(bridge, "upload", data=encoded[:100])
        up, _ = await _tool(bridge, "upload", id=up["id"], data=encoded[100:])
        sent, error = await _tool(bridge, "send_message", text="what is this?", images=[up["id"]])
        assert not error
        message = queue.get_nowait()
        assert len(message.images) == 1 and message.text == "what is this?"
        _, error = await _tool(bridge, "send_message", text="again", images=[up["id"]])
        assert error, "an upload is used once"
        _, error = await _tool(bridge, "upload", data="x" * 200_000)
        assert error, "pieces stay within one relay frame"

    asyncio.run(scenario())


def test_questions_and_terminal_prompts() -> None:
    async def scenario():
        bridge, _ = _bridge()
        target = await bridge.stream_target()
        await target.reply_fn("**You · terminal**\n\nfix the build")
        retract = await target.ask_fn("❓ **Question:** Which?\n\n**Options:**\n1. A\n2. B")
        page, _ = await _tool(bridge, "read_task", since=0)
        user, question = page["items"]
        assert (
            user["text"] == "fix the build"
            and user["via"] == "terminal"
            and page["state"] == "running"
        )
        assert question["options"] == ["A", "B"] and question["open"] is True
        await retract()
        assert bridge._feeds["root"].items[-1]["open"] is False

    asyncio.run(scenario())


def test_changes_are_pushed_once_per_burst() -> None:
    sent: list = []

    class Relay:
        call = None

        async def broadcast(self, body):
            sent.append(body)

    async def scenario():
        bridge, _ = _bridge(relay=Relay())
        target = await bridge.stream_target()
        for n in range(5):
            target.edit_fn.events(ev.TextDelta(str(n)))
        await asyncio.sleep(0.4)
        assert len(sent) == 1 and sent[0]["event"]["changed"]["cli"] > 0

    asyncio.run(scenario())


def test_the_command_menu_is_offered_to_the_phone() -> None:
    async def scenario():
        bridge, _ = _bridge()
        await bridge.sync_command_menu(
            [{"command": "goal", "description": "Set a goal"}, {"bad": 1}]
        )
        menu, _ = await _tool(bridge, "list_commands")
        assert menu == {"commands": [{"command": "goal", "description": "Set a goal"}]}

    asyncio.run(scenario())


def test_clear_from_the_phone_starts_its_chat_over() -> None:
    async def run() -> None:
        bridge, queue = _bridge()
        await _tool(bridge, "send_message", text="hello")
        queue.get_nowait()
        bridge._feed_of(None).end_turn()
        before, _ = await _tool(bridge, "read_task", since=0)
        assert [i["kind"] for i in before["items"]] == ["user"]

        await _tool(bridge, "send_message", text="/clear")
        assert queue.get_nowait().text == "/clear"  # the computer still runs it
        after, _ = await _tool(bridge, "read_task", since=before["rev"])
        assert after["cleared"] > before["rev"]  # so the phone drops what it has
        assert after["items"] == []

        # Mid-turn, /clear is steered text like any other: nothing is dropped.
        await _tool(bridge, "send_message", text="go")
        await _tool(bridge, "send_message", text="/clear")
        now, _ = await _tool(bridge, "read_task", since=0)
        assert [i["text"] for i in now["items"]] == ["go", "/clear"]
        assert now["cleared"] == after["cleared"]

    asyncio.run(run())


def test_a_plan_reaches_the_phone_as_its_markdown_on_one_card() -> None:
    from novacode_cli.remote.approvals import RemoteApprovalBroker

    async def run() -> None:
        bridge, _ = _bridge()
        broker = RemoteApprovalBroker()
        plan = "# Rebrand\n\n## Goal\nEvery name reads `NovaDive`.\n\n1. Rename the UI\n2. Keep it"
        msg = bridge._target(bridge._feed_of(None))
        request = broker.request(msg, "plan", {"plan": plan}, label="main")
        decision = asyncio.create_task(request)
        for _ in range(100):
            await asyncio.sleep(0.01)
            page, _ = await _tool(bridge, "read_task", since=0)
            if page["approvals"]:
                break
        [card] = page["approvals"]
        assert card["text"] == plan
        assert (card["title"], card["kind"]) == ("Plan ready for review", "plan")
        assert not [i for i in page["items"] if i["kind"] == "question"]  # no JSON pages

        await _tool(bridge, "respond_approval", taskId="cli", id=card["id"], approve=True)
        await broker.handle(bridge._queue.get_nowait())
        assert (await decision)["response"]["approved"] is True

    asyncio.run(run())


def test_a_voice_note_can_ride_in_the_send(monkeypatch) -> None:
    """`audioData` carries a short note inline, saving the upload's round trip."""
    from novacode_cli.remote import voice_notes

    heard: list[bytes] = []

    async def transcribe(data: bytes, **_kwargs) -> str:
        heard.append(data)
        return "open the settings"

    monkeypatch.setattr(voice_notes, "transcribe_voice_note", transcribe)

    async def scenario():
        bridge, queue = _bridge()
        hello = await bridge.call({"id": 1, "method": "initialize"})
        assert hello["result"]["capabilities"]["inlineAudio"]
        note = base64.b64encode(b"m4a bytes").decode()
        sent, error = await _tool(bridge, "send_message", audioData=note)
        assert not error and sent["text"] == "open the settings"
        assert heard == [b"m4a bytes"]
        assert queue.get_nowait().text == "open the settings"
        page, _ = await _tool(bridge, "read_task", since=0)
        assert page["items"][-1]["voice"] is True
        _, error = await _tool(bridge, "send_message", audioData="not base64!")
        assert error

    asyncio.run(scenario())


def test_each_session_shows_its_own_context_window(monkeypatch) -> None:
    """The usage ring reads the open session's context, not the pane in front."""
    from novacode_cli.commands import provider_usage

    monkeypatch.setattr(provider_usage, "all_usage", list)

    def tracker(used: int) -> SimpleNamespace:
        return SimpleNamespace(current_context=used, context_window_size=200_000)

    async def scenario():
        bridge, _ = _bridge()
        await bridge.ensure_session_topic("root", "s0", "main")
        await bridge.ensure_session_topic("pane-2", "s1", "Refactor")
        root = SimpleNamespace(sid="root", state={})
        pane = SimpleNamespace(sid="pane-2", state={"token_tracker": tracker(50_000)})
        # The root pane is in front, so the app holds its counter.
        bridge.app = SimpleNamespace(
            _panes=[root, pane], _active_pane=root, token_tracker=tracker(9_000)
        )
        main, _ = await _tool(bridge, "read_usage")
        other, _ = await _tool(bridge, "read_usage", taskId="pane-2")
        assert main["context"]["used"] == 9_000 and main["context"]["title"] == "NovaCode"
        assert other["context"] == {"title": "Refactor", "used": 50_000, "window": 200_000}
        # Switched: the app now holds pane-2's counter, and the root's is saved on its pane.
        root.state["token_tracker"] = bridge.app.token_tracker
        bridge.app._active_pane, bridge.app.token_tracker = pane, tracker(51_000)
        main, _ = await _tool(bridge, "read_usage", taskId="cli")
        other, _ = await _tool(bridge, "read_usage", taskId="pane-2")
        assert (main["context"]["used"], other["context"]["used"]) == (9_000, 51_000)
        closed, error = await _tool(bridge, "read_usage", taskId="gone")
        assert not error and closed == {"plans": []}

    asyncio.run(scenario())
