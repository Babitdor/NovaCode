"""Slack over Socket Mode, against a local stand-in for Slack's Web API and socket."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from aiohttp import web

from novacode_cli.remote import pairing
from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.slack_bridge import SlackBridge, to_mrkdwn

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

OWNER, CHANNEL = "U0OWNER", "C0NOVA"


class FakeSlack:
    """Web API methods plus one Socket Mode connection the test drives."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.updates: list[dict] = []
        self.acks: list[str] = []
        self.socket: web.WebSocketResponse | None = None
        self.connected = asyncio.Event()
        self.url = ""

    async def api(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        body = await request.json() if request.can_read_body else {}
        token = request.headers.get("Authorization", "")
        if method == "auth.test":
            return web.json_response({"ok": True, "user_id": "UBOT", "user": "nova"})
        if method == "apps.connections.open":
            if not token.endswith("xapp-1"):
                return web.json_response({"ok": False, "error": "invalid_auth"})
            return web.json_response({"ok": True, "url": self.url + "/socket"})
        if method == "chat.postMessage":
            self.posts.append(body)
            return web.json_response({"ok": True, "ts": f"9.{len(self.posts)}"})
        if method == "chat.update":
            self.updates.append(body)
            return web.json_response({"ok": True})
        return web.json_response({"ok": True})

    async def ws(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.socket = socket
        await socket.send_str(json.dumps({"type": "hello"}))
        self.connected.set()
        async for frame in socket:
            self.acks.append(json.loads(frame.data)["envelope_id"])
        return socket

    async def send_event(self, event: dict, envelope: str = "e1") -> None:
        assert self.socket is not None
        await self.socket.send_str(
            json.dumps({"type": "events_api", "envelope_id": envelope, "payload": {"event": event}})
        )


@pytest.fixture
async def slack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple]:
    monkeypatch.setattr(pairing, "path", lambda: tmp_path / "pairing.json")
    monkeypatch.setattr(pairing, "_last_offer", {})
    fake = FakeSlack()
    app = web.Application()
    app.router.add_post("/api/{method}", fake.api)
    app.router.add_get("/socket", fake.ws)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    fake.url = f"ws://127.0.0.1:{port}"
    config = BridgeConfig(RemotePlatform.SLACK, "xoxb-1", CHANNEL, allowed_user_ids={OWNER})
    bridge = SlackBridge(
        config, asyncio.Queue(), app_token="xapp-1", api=f"http://127.0.0.1:{port}/api/"
    )
    task = asyncio.create_task(bridge.run())
    assert await bridge.wait_for_ready(5)
    await asyncio.wait_for(fake.connected.wait(), 5)
    try:
        yield bridge, fake
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pairing.enable(False)
        await runner.cleanup()


def message(user: str, text: str, *, channel: str = CHANNEL, ts: str = "1.1", **extra) -> dict:
    return {"type": "message", "user": user, "channel": channel, "text": text, "ts": ts, **extra}


async def test_the_owner_is_answered_and_every_envelope_acknowledged(slack: tuple) -> None:
    bridge, fake = slack
    await fake.send_event(message(OWNER, "<@UBOT> !stop"))
    incoming = await asyncio.wait_for(bridge._queue.get(), 5)

    assert incoming.text == "/stop"  # "!" stands in for Slack-reserved "/"
    assert incoming.platform is RemotePlatform.SLACK
    assert incoming.guest is False
    assert incoming.approval_check(OWNER)
    assert not incoming.approval_check("USTRANGER")

    await incoming.reply_fn("**done**, see [docs](https://x.io)")
    assert fake.posts[-1]["text"] == "*done*, see <https://x.io|docs>"
    assert fake.acks == ["e1"]


async def test_a_thread_is_answered_in_place_and_redeliveries_are_dropped(slack: tuple) -> None:
    bridge, fake = slack
    event = message(OWNER, "status?", ts="2.2", thread_ts="1.0")
    await fake.send_event(event, "e1")
    await fake.send_event(event, "e2")  # Slack redelivers the same message
    incoming = await asyncio.wait_for(bridge._queue.get(), 5)
    await asyncio.sleep(0.1)

    assert bridge._queue.empty()
    assert incoming.thread_id == "1.0"
    await incoming.reply_fn("fine")
    assert fake.posts[-1]["thread_ts"] == "1.0"
    await incoming.edit_fn("streaming", False)
    await incoming.edit_fn("streaming, more", True)
    assert fake.updates[-1]["text"] == "streaming, more"


async def test_strangers_in_the_channel_and_bots_are_ignored(slack: tuple) -> None:
    bridge, fake = slack
    await fake.send_event(message("USTRANGER", "hi"), "e1")
    await fake.send_event({**message(OWNER, "from a bot", ts="3.3"), "bot_id": "B1"}, "e2")
    await fake.send_event(message(OWNER, "elsewhere", channel="C0OTHER", ts="4.4"), "e3")
    await asyncio.sleep(0.2)

    assert bridge._queue.empty()
    assert fake.posts == []


async def test_a_stranger_dm_pairs_and_then_talks_as_a_guest(slack: tuple) -> None:
    bridge, fake = slack
    pairing.enable()
    dm = {"channel": "D0EVE", "channel_type": "im"}
    await fake.send_event(message("U0EVE", "hello", **dm), "e1")
    await asyncio.sleep(0.2)

    assert bridge._queue.empty()
    to_eve, to_owner = fake.posts
    assert to_eve["channel"] == "D0EVE"
    assert to_owner["channel"] == CHANNEL
    assert "!pair approve" in to_owner["text"]
    code = to_owner["text"].rsplit(" ", 1)[1]
    assert code in to_eve["text"]

    pairing.approve(code)
    await fake.send_event(message("U0EVE", "weather?", ts="5.5", **dm), "e2")
    incoming = await asyncio.wait_for(bridge._queue.get(), 5)
    assert incoming.guest is True
    assert not incoming.approval_check("U0EVE")


async def test_a_bad_app_token_fails_start(tmp_path: Path) -> None:  # noqa: ARG001
    fake = FakeSlack()
    app = web.Application()
    app.router.add_post("/api/{method}", fake.api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        bridge = SlackBridge(
            BridgeConfig(RemotePlatform.SLACK, "xoxb-1", CHANNEL),
            asyncio.Queue(),
            app_token="xapp-wrong",
            api=f"http://127.0.0.1:{port}/api/",
        )
        task = asyncio.create_task(bridge.run())
        assert not await bridge.wait_for_ready(5)
        assert "invalid_auth" in (bridge.last_error or "")
        await asyncio.gather(task, return_exceptions=True)
    finally:
        await runner.cleanup()


def test_mrkdwn_leaves_code_alone() -> None:
    text = "# Title\n**a** & `x**y**<z>` ~~gone~~\n```\n**raw**\n```"
    assert to_mrkdwn(text) == "*Title*\n*a* &amp; `x**y**&lt;z&gt;` ~gone~\n```\n**raw**\n```"
