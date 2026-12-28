"""Two NovaCode sessions, one phone connection: a leader holds the relay and lists both."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys

import pytest

from novacode_cli.remote import peers
from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.mobile_bridge import MobileBridge


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setattr("novacode_cli.config.config.HOME_DIR", tmp_path)


@pytest.fixture
def other():
    """A second, real process: the registry only believes in processes that are alive."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])  # noqa: S603
    yield process
    process.kill()
    process.wait()


def as_process(monkeypatch, pid: int) -> None:
    monkeypatch.setattr(os, "getpid", lambda: pid)


def test_the_first_session_leads_and_a_later_one_follows(monkeypatch, other):
    assert peers.claim("app") == peers.LEADER
    mine = os.getpid()
    as_process(monkeypatch, other.pid)
    assert peers.claim("lib") == peers.FOLLOWER
    assert not peers.followers()  # a follower has not registered yet
    peers.register(peers.me("lib", peers.FOLLOWER, port=1234, token="t"))
    as_process(monkeypatch, mine)
    assert [(p.pid, p.name, p.port) for p in peers.followers()] == [(other.pid, "lib", 1234)]


def test_a_session_that_ended_no_longer_leads():
    dead = subprocess.Popen([sys.executable, "-c", "pass"])  # noqa: S603
    dead.wait()
    peers.register(peers.Peer(dead.pid, 0.0, peers.LEADER, "gone"))
    assert peers.claim("app") == peers.LEADER
    assert not (peers.folder() / f"p{dead.pid}.json").exists()


def test_a_follower_knows_when_the_leader_is_gone(monkeypatch, other):
    mine = os.getpid()
    as_process(monkeypatch, other.pid)
    peers.claim("app")  # "the leader" is the other process
    as_process(monkeypatch, mine)
    assert peers.leader_alive()
    other.kill()
    other.wait()
    assert not peers.leader_alive()


def test_ids_say_which_session_they_belong_to():
    assert peers.prefixed(42, "cli") == "42:cli"
    assert peers.split("42:cli") == (42, "cli")
    assert peers.split("cli") == (None, "cli")
    assert peers.split("42:a:b") == (42, "a:b")
    assert peers.split(None) == (None, "")
    assert peers.label("app", ["app"]) == "app (2)"
    assert peers.label("app", ["app", "app (2)"]) == "app (3)"
    assert peers.label("lib", ["app"]) == "lib"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class FakeRelay:
    """Enough of a relay host: it hears notifications and can be told to re-read phones."""

    relay = "https://relay.example"

    def __init__(self):
        self.heard, self.refreshed = [], 0

    def notify(self, title, body, data):
        self.heard.append((title, body, data))

    def refresh_devices(self):
        self.refreshed += 1


async def rpc(bridge: MobileBridge, name: str, args: dict):
    reply = await bridge.call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    result = reply["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


async def test_a_leader_lists_and_reaches_a_followers_sessions(monkeypatch):
    # The follower: an ordinary bridge answering on a port, as a real follower does on loopback.
    port, token = free_port(), "peer-token-" + "x" * 32
    follower_queue: asyncio.Queue = asyncio.Queue()
    follower = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "pairing-" + "y" * 40, str(port)),
        follower_queue,
        port=port,
    )
    follower._peer_token = token
    serving = asyncio.create_task(follower.run())
    assert await follower.wait_for_ready()
    feed = follower._feeds["root"]
    feed.add("image", image="img1", width=1, height=1, caption="shot")
    follower._images["img1"] = b"PIXELS"
    follower._approvals["n1"] = (feed.task_id, "Run it?", "Approval needed", "approval")

    leader_queue: asyncio.Queue = asyncio.Queue()
    leader = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "z" * 43, "0"), leader_queue, port=0, relay=FakeRelay()
    )
    gone = peers.Peer(4242, 0.0, peers.FOLLOWER, leader._group)  # the same folder name: told apart
    here = peers.Peer(4343, 0.0, peers.FOLLOWER, "lib", port=port, token=token)
    gone.port, gone.token = free_port(), "nobody-" + "q" * 40
    monkeypatch.setattr(peers, "followers", lambda: [here])
    try:
        listing, _ = await rpc(leader, "list_tasks", {})
        assert [t["id"] for t in listing["tasks"]] == ["cli", "4343:cli"]
        assert [t["group"] for t in listing["tasks"]] == [leader._group, "lib"]
        assert listing["tasks"][1]["items"] == 1, "the follower's own count of items is kept"

        read, error = await rpc(leader, "read_task", {"taskId": "4343:cli", "since": 0})
        assert not error and read["taskId"] == "4343:cli"
        assert read["approvals"][0]["id"] == "4343:n1"
        assert any(i.get("image") == "4343:img1" for i in read["items"])

        image, _ = await rpc(leader, "read_image", {"id": "4343:img1"})
        assert base64.b64decode(image["data"]) == b"PIXELS"

        sent, error = await rpc(
            leader, "send_message", {"taskId": "4343:cli", "text": "from the phone"}
        )
        assert not error and sent["taskId"] == "4343:cli"
        assert follower_queue.get_nowait().text == "from the phone"
        assert leader_queue.empty()

        _, error = await rpc(leader, "respond_approval", {"id": "4343:n1", "approve": True})
        assert not error and follower_queue.get_nowait().text == "approve n1"

        # The modes of a follower's session are the follower's, not the leader's.
        from novacode_cli.tui import phone_modes

        monkeypatch.setattr(phone_modes, "listing", lambda app, sid: [{"id": app, "sid": sid}])
        leader.app, follower.app = "mine", "theirs"
        modes, error = await rpc(leader, "read_modes", {"taskId": "4343:cli"})
        assert not error and modes["modes"] == [{"id": "theirs", "sid": "root"}]

        # A session of the leader's own is still the leader's.
        await rpc(leader, "send_message", {"taskId": "cli", "text": "mine"})
        assert leader_queue.get_nowait().text == "mine"

        # A follower that has gone is an error, not a hang or someone else's session.
        message, error = await rpc(leader, "read_task", {"taskId": "9999:cli"})
        assert error and message == "That session has ended."

        # An attachment uploaded to the leader is passed on to the follower it is sent to.
        up, _ = await rpc(leader, "upload", {"data": base64.b64encode(b"a photo").decode()})
        moved = await leader._attach(here, {"images": [up["id"]]})
        assert follower._uploads[moved["images"][0]]["data"] == b"a photo"
    finally:
        await leader.stop()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def test_the_leader_tells_the_phone_when_a_followers_session_changes(monkeypatch):
    from novacode_cli.remote import mobile_bridge

    monkeypatch.setattr(mobile_bridge, "PEER_WATCH", 0.05)
    port, token = free_port(), "peer-token-" + "x" * 32
    follower = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "pairing-" + "y" * 40, str(port)),
        asyncio.Queue(),
        port=port,
    )
    follower._peer_token = token
    serving = asyncio.create_task(follower.run())
    assert await follower.wait_for_ready()
    leader = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "z" * 43, "0"),
        asyncio.Queue(),
        port=0,
        relay=FakeRelay(),
    )
    told = []
    leader._changed = lambda: told.append(1)
    monkeypatch.setattr(
        peers,
        "followers",
        lambda: [peers.Peer(4343, 0.0, peers.FOLLOWER, "lib", port=port, token=token)],
    )
    watching = asyncio.create_task(leader._watch_followers())
    try:
        await asyncio.sleep(0.3)
        assert told == [1], "the first look at a new follower is a change; a quiet one then is not"
        follower._feeds["root"].add("user", text="typed in the terminal")
        for _ in range(40):
            await asyncio.sleep(0.05)
            if len(told) > 1:
                break
        assert len(told) == 2
    finally:
        for task in (watching, serving):
            task.cancel()
        await asyncio.gather(watching, serving, return_exceptions=True)
        await leader.stop()


async def test_two_sessions_in_one_folder_are_told_apart(monkeypatch):
    leader = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "z" * 43, "0"),
        asyncio.Queue(),
        port=0,
        relay=FakeRelay(),
    )
    # No follower answers, so only the leader's own session is listed, but the label logic is shared.
    monkeypatch.setattr(
        peers,
        "followers",
        lambda: [peers.Peer(1, 0.0, peers.FOLLOWER, leader._group, port=free_port(), token="t")],
    )
    listing, _ = await rpc(leader, "list_tasks", {})
    assert [t["group"] for t in listing["tasks"]] == [leader._group]
    assert peers.label(leader._group, [leader._group]) == f"{leader._group} (2)"


async def test_a_follower_answers_only_its_leader():
    import aiohttp

    port = free_port()
    follower = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "pairing-" + "y" * 40, str(port)),
        asyncio.Queue(),
        port=port,
    )
    follower._peer_token = "the-leaders-token-" + "k" * 24
    serving = asyncio.create_task(follower.run())
    assert await follower.wait_for_ready()
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "list_tasks", "arguments": {}},
    }
    try:
        async with aiohttp.ClientSession() as session:
            for supplied, status in (
                ("the-leaders-token-" + "k" * 24, 200),
                ("pairing-" + "y" * 40, 401),
                ("", 401),
            ):
                async with session.post(
                    f"http://127.0.0.1:{port}/mcp",
                    json=body,
                    headers={"Authorization": "Bearer " + supplied},
                ) as response:
                    assert response.status == status
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


def test_notifications_say_which_session_when_there_are_several(monkeypatch):
    relay = FakeRelay()
    bridge = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "z" * 43, "0"), asyncio.Queue(), port=0, relay=relay
    )
    feed = bridge._feeds["root"]
    monkeypatch.setattr(peers, "followers", lambda: [])
    bridge._notify("Task finished", "done", feed)
    assert relay.heard[-1][1].endswith("· NovaCode")
    assert relay.heard[-1][2]["item"] == "cli"

    monkeypatch.setattr(peers, "followers", lambda: [peers.Peer(1, 0.0, peers.FOLLOWER, "lib")])
    bridge._notify("Task finished", "done", feed)
    assert relay.heard[-1][1].endswith(f"· {bridge._group}")

    bridge.role = peers.FOLLOWER
    bridge._notify("Task finished", "done", feed)
    assert relay.heard[-1][2]["item"] == f"{os.getpid()}:cli"
    assert relay.refreshed == 1, "a follower re-reads the phones its leader saved"
    assert bridge.pairing_link() == "", "phones are paired from the leader"
