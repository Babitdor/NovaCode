"""NovaConnect over the relay: crypto, single-use pairing, sealed RPC, revocation, approvals."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

from novacode_cli.remote import relay_host
from novacode_cli.remote.relay_host import (
    RelayHost,
    Replay,
    b64d,
    b64e,
    http_url,
    load_state,
    pair_material,
    seal,
    session_key,
    unseal,
)

# Fixed inputs whose outputs the app (TypeScript) and NovaDesk (Rust) tests check too.
VECTOR_HOST_KEY = bytes(range(32))
VECTOR_DEVICE_KEY = bytes(range(32, 64))
VECTOR_SECRET = bytes(range(64, 96))
VECTOR_HOST_ID = "AAAAAAAAAAAAAAAAAAAAAA"
VECTOR_DEVICE_ID = "BBBBBBBBBBBBBBBBBBBBBB"


def _raw(private: X25519PrivateKey) -> bytes:
    return private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def test_vectors_match_the_other_implementations() -> None:
    host = X25519PrivateKey.from_private_bytes(VECTOR_HOST_KEY)
    device = X25519PrivateKey.from_private_bytes(VECTOR_DEVICE_KEY)
    shared = host.exchange(X25519PublicKey.from_public_bytes(_raw(device)))
    assert shared == device.exchange(X25519PublicKey.from_public_bytes(_raw(host)))
    pair_key, code = pair_material(shared, VECTOR_SECRET, VECTOR_HOST_ID, VECTOR_DEVICE_ID)
    key = session_key(shared, VECTOR_HOST_ID, VECTOR_DEVICE_ID)
    assert b64e(_raw(host)) == "j0DFrbaPJWJK5bIU6nZ6bslNgp09e14a0bpvPiE4KF8"
    assert b64e(shared) == "lmOqHal-hIqRSkNtBBY9-7iRePEH8bW3ftOFQgM4KFQ"
    assert pair_key.hex() == "14b363af332cda50c8f8e0bf63c77d751ce4792a0cac5491a0852519fc0bf288"
    assert code == "596 843"
    assert key.hex() == "95b94d68b215d65e26ebf6a5fa0e434c62d0452a0acd7d6aeacaa54a7421f08e"
    assert len(code) == 7 and code[3] == " "


def test_sealed_envelopes_open_once_in_one_direction_only() -> None:
    key = os.urandom(32)
    box = seal(key, "d2h", {"rpc": {"id": 1}})
    replay = Replay()
    assert unseal(key, "d2h", box, replay) == {"rpc": {"id": 1}}
    with pytest.raises(ValueError):
        unseal(key, "d2h", box, replay)  # replayed
    with pytest.raises(ValueError):
        unseal(key, "h2d", seal(key, "d2h", {}), Replay())  # reflected back at its sender
    with pytest.raises(ValueError):
        unseal(os.urandom(32), "d2h", seal(key, "d2h", {}), Replay())  # wrong key
    raw = bytearray(b64d(seal(key, "d2h", {"a": 1})))
    raw[-1] ^= 1
    with pytest.raises(ValueError):
        unseal(key, "d2h", b64e(bytes(raw)), Replay())  # tampered


def test_stale_envelopes_are_refused(monkeypatch) -> None:
    key = os.urandom(32)
    real = time.time
    monkeypatch.setattr(relay_host.time, "time", lambda: real() - 600)
    old = seal(key, "d2h", {})
    monkeypatch.setattr(relay_host.time, "time", real)
    with pytest.raises(ValueError):
        unseal(key, "d2h", old, Replay())


def test_relay_addresses_must_be_https() -> None:
    assert http_url("relay.example.com/") == "https://relay.example.com"
    assert http_url("wss://relay.example.com") == "https://relay.example.com"
    assert http_url("http://127.0.0.1:8799") == "http://127.0.0.1:8799"
    for bad in ("http://relay.example.com", "ftp://x", "https://:443"):
        with pytest.raises(ValueError):
            http_url(bad)


def test_identity_is_made_once_and_kept(tmp_path) -> None:
    path = tmp_path / "novaconnect.json"
    first = load_state(path)
    assert load_state(path) == first
    assert len(first["hostId"]) == 22 and len(first["secret"]) == 43
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


# -- the host, driven frame by frame ------------------------------------------------


class Phone:
    """The phone's half of the protocol, as the app implements it."""

    def __init__(self, link: str) -> None:
        query = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
        self.host_id, self.host_key, self.secret = query["h"], b64d(query["k"]), b64d(query["s"])
        self.private = X25519PrivateKey.generate()
        self.id = b64e(os.urandom(16))
        self.token = b64e(os.urandom(32))
        self.shared = self.private.exchange(X25519PublicKey.from_public_bytes(self.host_key))
        self.pair_key, self.code = pair_material(self.shared, self.secret, self.host_id, self.id)
        self.key = session_key(self.shared, self.host_id, self.id)
        self.replay = Replay()

    def pair_frame(self, secret: bytes | None = None) -> dict:
        pair_key = (
            self.pair_key
            if secret is None
            else pair_material(self.shared, secret, self.host_id, self.id)[0]
        )
        body = {"name": "Pixel", "platform": "android", "token": self.token}
        return {
            "t": "pair",
            "from": self.id,
            "key": b64e(_raw(self.private)),
            "box": seal(pair_key, "pair-d2h", body),
        }

    def call(self, method: str, **params) -> dict:
        rpc = {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}
        return {"t": "msg", "from": self.id, "box": seal(self.key, "d2h", {"rpc": rpc})}


async def _host(tmp_path, *, allow=True):
    codes: list[str] = []

    async def confirm(name, platform, code):
        codes.append(code)
        return allow

    host = RelayHost(
        "https://relay.example.com", confirm=confirm, path=tmp_path / "s.json", name="Desk"
    )
    sent: list[dict] = []

    async def send(frame):
        sent.append(frame)

    host._send = send

    async def call(rpc):
        return {"jsonrpc": "2.0", "id": rpc["id"], "result": {"echo": rpc["method"]}}

    host.call = call
    return host, sent, codes


async def _settle(host) -> None:
    while host._tasks:
        await asyncio.gather(*list(host._tasks))


def test_pairing_needs_the_qr_secret_a_yes_and_works_once(tmp_path) -> None:
    async def scenario():
        host, sent, codes = await _host(tmp_path)
        link = host.pairing_link()
        phone = Phone(link)

        # A request made without the QR secret is refused and does not spend the code.
        await host._dispatch(phone.pair_frame(secret=os.urandom(32)))
        await _settle(host)
        assert sent.pop() == {
            "t": "pair-result",
            "to": phone.id,
            "error": "This pairing code is not valid.",
        }
        assert codes == []

        await host._dispatch(phone.pair_frame())
        await _settle(host)
        assert codes == [phone.code], "both screens show the same code"
        allow, result = sent[-2:]
        assert allow == {
            "t": "allow",
            "device": phone.id,
            "hash": hashlib.sha256(phone.token.encode()).hexdigest(),
        }
        body = unseal(phone.pair_key, "pair-h2d", result["box"], phone.replay)
        assert body == {"ok": True, "name": "Desk", "app": "novacode-cli"}
        assert [d["name"] for d in host.devices()] == ["Pixel"]

        # Single use: the same code cannot pair a second phone.
        await host._dispatch(Phone(link).pair_frame())
        await _settle(host)
        assert sent[-1]["error"].startswith("This pairing code has expired")
        assert len(host.devices()) == 1

    asyncio.run(scenario())


def test_a_declined_phone_is_told_and_not_allowed(tmp_path) -> None:
    async def scenario():
        host, sent, _ = await _host(tmp_path, allow=False)
        phone = Phone(host.pairing_link())
        await host._dispatch(phone.pair_frame())
        await _settle(host)
        assert [f["t"] for f in sent] == ["pair-result"]
        assert unseal(phone.pair_key, "pair-h2d", sent[0]["box"], phone.replay)["ok"] is False
        assert host.devices() == []

    asyncio.run(scenario())


def test_an_expired_code_is_refused(tmp_path, monkeypatch) -> None:
    async def scenario():
        host, sent, codes = await _host(tmp_path)
        phone = Phone(host.pairing_link())
        host._offer = (host._offer[0], time.monotonic() - 1)
        await host._dispatch(phone.pair_frame())
        await _settle(host)
        assert "expired" in sent[-1]["error"] and codes == []

    asyncio.run(scenario())


def test_sealed_calls_are_answered_and_replays_dropped(tmp_path) -> None:
    async def scenario():
        host, sent, _ = await _host(tmp_path)
        phone = Phone(host.pairing_link())
        await host._dispatch(phone.pair_frame())
        await _settle(host)
        sent.clear()

        frame = phone.call("tools/call", name="list_tasks")
        await host._dispatch(frame)
        await _settle(host)
        assert sent[-1]["t"] == "msg" and sent[-1]["to"] == phone.id
        reply = unseal(phone.key, "h2d", sent[-1]["box"], phone.replay)
        assert reply == {"rpc": {"jsonrpc": "2.0", "id": 7, "result": {"echo": "tools/call"}}}

        await host._dispatch(frame)  # the relay replays it
        await _settle(host)
        assert len(sent) == 1, "a replayed call runs nothing"

        stranger = Phone(host.pairing_link())
        await host._dispatch(stranger.call("tools/call", name="list_tasks"))
        await _settle(host)
        assert sent[-1] == {"t": "revoke", "device": stranger.id}

    asyncio.run(scenario())


def test_revoking_forgets_the_key_and_tells_the_relay(tmp_path) -> None:
    async def scenario():
        host, sent, _ = await _host(tmp_path)
        phone = Phone(host.pairing_link())
        await host._dispatch(phone.pair_frame())
        await _settle(host)
        assert await host.revoke(phone.id)
        assert sent[-1] == {"t": "revoke", "device": phone.id}
        assert json.loads((tmp_path / "s.json").read_text())["devices"] == {}
        sent.clear()
        await host._dispatch(phone.call("tools/call", name="read_task"))
        await _settle(host)
        assert sent == [{"t": "revoke", "device": phone.id}], "its calls are refused"

        # A phone the relay still lists but this computer forgot is revoked on sight.
        await host._dispatch({"t": "presence", "devices": [{"id": phone.id, "online": True}]})
        assert sent[-1] == {"t": "revoke", "device": phone.id}

    asyncio.run(scenario())


def test_a_phone_registers_for_notifications_and_unpairing_ends_them(tmp_path) -> None:
    async def scenario():
        host, sent, _ = await _host(tmp_path)
        phone = Phone(host.pairing_link())
        await host._dispatch(phone.pair_frame())
        await _settle(host)
        pushed: list[list[dict]] = []

        async def post(messages):
            pushed.append(messages)

        host._post_push = post

        async def register(**args):
            await host._dispatch(phone.call("tools/call", name="push_register", arguments=args))
            await _settle(host)
            return unseal(phone.key, "h2d", sent[-1]["box"], phone.replay)["rpc"]["result"]

        assert (await register(token="https://evil.example", computer="c1"))["isError"]
        token = "ExponentPushToken[abcdefghijklmnop]"
        assert not (await register(token=token, computer="c1"))["isError"]
        host.notify("Approval needed", "Fix login", {"tab": "code", "item": "t1"})
        await _settle(host)
        assert pushed[-1][0]["to"] == token
        assert pushed[-1][0]["data"] == {"tab": "code", "item": "t1", "computer": "c1"}
        # What needs you is loud; an update goes to its own, quieter channel.
        assert pushed[-1][0]["channelId"] == "nova" and pushed[-1][0]["priority"] == "high"
        assert "categoryId" not in pushed[-1][0]
        # A tool approval's id gives the notification Approve and Deny buttons.
        host.notify("Approve: run a command", "Fix login", {"tab": "code", "item": "t1", "approval": "n1"})
        await _settle(host)
        assert pushed[-1][0]["categoryId"] == "approval"
        assert pushed[-1][0]["data"]["approval"] == "n1"
        host.notify("Task finished", "Fix login", {"tab": "code", "item": "t1", "kind": "done"})
        await _settle(host)
        assert pushed[-1][0]["channelId"] == "nova-updates"
        assert pushed[-1][0]["priority"] == "normal"
        assert pushed[-1][0]["data"]["kind"] == "done"

        assert await host.revoke(phone.id)
        host.notify("Nova finished", "Fix login", {"tab": "code", "item": "t1"})
        await _settle(host)
        assert len(pushed) == 3, "an unpaired phone hears nothing"

    asyncio.run(scenario())


def test_a_repeated_send_is_taken_once_and_a_failed_one_can_be_retried() -> None:
    async def scenario():
        from novacode_cli.remote.mobile_bridge import MobileBridge

        bridge = MobileBridge.__new__(MobileBridge)
        bridge._sent = __import__("collections").OrderedDict()
        calls: list[str] = []
        fail = [True]

        async def once(args):
            calls.append(args["text"])
            if fail[0]:
                raise ValueError("busy")
            return {"taskId": "t", "started": True}

        bridge._send_once = once
        first = {"taskId": "t", "text": "hi", "clientId": "a1"}
        with __import__("pytest").raises(ValueError):
            await bridge._send(first)
        fail[0] = False
        assert (await bridge._send(first))["started"], "a send that failed is retried for real"
        assert (await bridge._send(first))["duplicate"], "the same attempt again is dropped"
        assert calls == ["hi", "hi"]
        await bridge._send({"taskId": "t", "text": "hi"})  # no id: always sent
        assert len(calls) == 3

    asyncio.run(scenario())


# -- approvals on the phone ------------------------------------------------------------


def test_the_phone_answers_tool_approvals_instead_of_auto_approve() -> None:
    from novacode_cli.remote.approvals import RemoteApprovalBroker
    from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
    from novacode_cli.remote.mobile_bridge import MobileBridge

    async def scenario():
        queue: asyncio.Queue = asyncio.Queue()
        bridge = MobileBridge(BridgeConfig(RemotePlatform.MOBILE, "t" * 43, "1"), queue, port=1)
        bridge._connected = True
        broker = RemoteApprovalBroker()

        async def tool(name, **args):
            response = await bridge.call(
                {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
            )
            result = response["result"]
            return json.loads(result["content"][0]["text"]), result["isError"]

        await tool("send_message", text="delete the build folder")
        turn = queue.get_nowait()
        payload = {"action_requests": [{"name": "execute", "args": {"command": "rm -rf build"}}]}

        for approve, expected in ((True, {"type": "approve"}), (False, None)):
            pending = asyncio.create_task(broker.request(turn, "tool", payload, label="Session 1"))
            while not bridge._approvals:
                await asyncio.sleep(0.01)
            read, _ = await tool("read_task")
            (card,) = read["approvals"]
            assert "rm -rf build" in card["text"]
            answer, error = await tool("respond_approval", id=card["id"], approve=approve)
            assert not error and answer == {"ok": True}
            assert await broker.handle(queue.get_nowait())
            decision = await asyncio.wait_for(pending, 5)
            if expected:
                assert decision["decisions"] == [expected]
            else:
                assert decision["any_rejected"] is True
            assert (await tool("read_task"))[0]["approvals"] == []

        _, error = await tool("respond_approval", id="nope", approve=True)
        assert error, "an unknown or answered approval cannot be approved"

    asyncio.run(scenario())


# -- the /remote commands ----------------------------------------------------------------


class _Console:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def print(self, *parts, **_kwargs) -> None:
        self.lines.append(" ".join(str(p) for p in parts))


class _Manager:
    """Stands in for RemoteBridgeManager: keeps the relay it was given running."""

    def __init__(self) -> None:
        self._bridges: dict = {}
        self.started: list = []

    async def start_mobile(self, token, port, relay=None):
        from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform

        self.started.append(relay)
        bridge = type("Bridge", (), {"relay": relay})()
        self._bridges["mobile"] = {
            "config": BridgeConfig(RemotePlatform.MOBILE, token, str(port)),
            "bridge": bridge,
        }
        return True, relay.pairing_link() if relay else "http://192.168.1.2:47801/#token=" + token


def test_the_pairing_link_is_printed_unbroken_for_the_dialog_to_read(tmp_path, monkeypatch) -> None:
    """The /remote dialog finds the link in the printed text; a link folded across lines would
    give it a fragment, and a QR code of that does not pair."""
    from rich.console import Console

    from novacode_cli.commands.mobile_remote import handle_mobile_remote
    from novacode_cli.remote import config as remote_config

    async def load():
        return {}

    async def save(update, merge=True):
        return None

    monkeypatch.setattr(remote_config, "async_load_remote_config", load)
    monkeypatch.setattr(remote_config, "async_save_remote_config", save)
    monkeypatch.delenv("NOVACONNECT_RELAY_URL", raising=False)

    async def scenario():
        console = Console(width=40, force_terminal=False)
        manager = _Manager()
        with console.capture() as captured:
            assert await handle_mobile_remote("start mobile --local", object(), manager, console)
        link = next(iter(manager._bridges.values()))["config"].token
        lines = [line.strip() for line in captured.get().splitlines()]
        assert any(line.startswith("http://192.168.1.2:47801/#token=") and link in line for line in lines)

    asyncio.run(scenario())


def test_remote_commands_pair_list_and_revoke_through_the_running_relay(
    tmp_path, monkeypatch
) -> None:
    from novacode_cli.commands.mobile_remote import handle_mobile_remote
    from novacode_cli.remote import config as remote_config

    monkeypatch.setattr(relay_host, "STATE_FILE", tmp_path / "novaconnect.json")
    saved: dict = {}

    async def load():
        return dict(saved)

    async def save(update, merge=True):
        saved.update(update)

    monkeypatch.setattr(remote_config, "async_load_remote_config", load)
    monkeypatch.setattr(remote_config, "async_save_remote_config", save)
    monkeypatch.delenv("NOVACONNECT_RELAY_URL", raising=False)

    async def scenario():
        manager, console, state = _Manager(), _Console(), object()
        assert await handle_mobile_remote("start mobile", state, manager, console)
        assert manager.started == [None], "no relay configured: local network only"
        assert any("local network only" in line for line in console.lines)

        assert await handle_mobile_remote(
            "start mobile --relay https://relay.example.com", state, manager, console
        )
        relay = manager.started[-1]
        assert relay is not None and saved["mobile"]["relay"] == "https://relay.example.com"
        assert any(line.strip().startswith("novaconnect://pair?") for line in console.lines)
        assert not any(":47801" in line for line in console.lines[-6:]), (
            "nothing listens in relay mode"
        )

        relay._state["devices"]["d" * 22] = {
            "name": "Pixel",
            "platform": "android",
            "key": "k",
            "added": 1,
        }
        sent: list = []

        async def capture(frame):
            sent.append(frame)

        relay._send = capture
        console.lines.clear()
        await handle_mobile_remote("devices", state, manager, console)
        assert any("Pixel (android) · offline" in line for line in console.lines)

        # Starting again keeps the running connection, which owns the paired phones.
        await handle_mobile_remote("start mobile --new-code", state, manager, console)
        assert manager.started[-1] is relay
        assert sent == [{"t": "revoke", "device": "d" * 22}] and relay.devices() == []

        relay._state["devices"]["e" * 22] = {
            "name": "iPad",
            "platform": "ios",
            "key": "k",
            "added": 1,
        }
        console.lines.clear()
        await handle_mobile_remote("revoke ipad", state, manager, console)
        assert sent[-1] == {"t": "revoke", "device": "e" * 22}
        assert "Revoked iPad" in console.lines[-1]

        assert await handle_mobile_remote("start mobile --local", state, manager, console)
        assert manager.started[-1] is None

    asyncio.run(scenario())


def test_remote_stop_mobile_stops_the_phone_bridge_and_it_stays_stopped(monkeypatch) -> None:
    """`/remote stop mobile` named a bridge id that never exists (ids are mobile:<port>):
    it printed success and left the phone connected."""
    from novacode_cli.remote.bridge import BridgeConfig, RemoteBridgeManager, RemotePlatform

    class Bridge:
        stopped = False

        async def run(self):
            await asyncio.Event().wait()

        async def stop(self):
            Bridge.stopped = True

    async def scenario():
        manager = RemoteBridgeManager(asyncio.Queue())
        bridge = Bridge()
        task = asyncio.create_task(bridge.run())
        config = BridgeConfig(RemotePlatform.MOBILE, "t" * 43, "47801")
        manager._bridges["mobile:47801"] = {"config": config, "bridge": bridge, "task": task}
        assert manager.resolve_bridge_ids("nope") == []
        assert manager.resolve_bridge_ids("mobile") == ["mobile:47801"]
        assert await manager.stop_bridge("mobile") == ["mobile:47801"]
        assert task.cancelled() and Bridge.stopped and manager._bridges == {}

        # The watchdog never revives a bridge that was stopped on purpose.
        manager._bridges["mobile:47801"] = {"config": config, "bridge": bridge, "task": task}
        monkeypatch.setattr(RemoteBridgeManager, "_WATCHDOG_INTERVAL", 0)
        watchdog = asyncio.create_task(manager._watchdog())
        await asyncio.sleep(0.05)
        watchdog.cancel()
        assert manager._bridges["mobile:47801"]["task"] is task, "not restarted"

    asyncio.run(scenario())
