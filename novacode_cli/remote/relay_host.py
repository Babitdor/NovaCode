"""NovaConnect over the relay: reach this session from any network, no open ports.

This computer keeps one outbound WebSocket to a NovaConnect relay (a Cloudflare
Worker you deploy; see the NovaConnect repository's ``docs/relay.md``). Phones
reach the relay too, and it forwards opaque frames between them. Nothing
listens on this computer.

Security, end to end:

* Identity: this computer has a room id, a relay secret (proves to the relay
  that it owns the room) and an X25519 key pair, in ``~/.nova/novaconnect.json``.
* Pairing: the QR code carries the relay URL, room id, this computer's public
  key and a one-time 256-bit pairing secret (five minutes, single use). The
  phone's request is sealed with a key derived from both X25519 keys *and* the
  secret, so only someone who scanned the code can produce it, and the reply
  proves to the phone that it reached this computer. Both screens show a
  six-digit code, and pairing waits for a yes on this computer.
* Sessions: every frame is ChaCha20-Poly1305 under an HKDF-SHA256 key from the
  X25519 shared secret, bound to the room and device ids and to the direction.
  A timestamp and a random id inside each envelope stop replays.
* Revocation: removing a phone here deletes its key and tells the relay to drop
  its token and socket. A phone the relay still knows but this computer does
  not is revoked on sight.

The relay sees ids, sizes and timing, never content, and stores no messages.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import random
import re
import secrets
import socket
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from novacode_cli.remote.notices import channel_for

logger = logging.getLogger(__name__)

STATE_FILE = Path.home() / ".nova" / "novaconnect.json"
OFFER_TTL = 300.0
CONFIRM_TTL = 120.0
REPLAY_WINDOW_MS = 300_000
PING_EVERY = 25.0
SILENCE = 60.0
MAX_FRAME = 256 * 1024
ID = re.compile(r"[A-Za-z0-9_-]{22}")
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
PUSH_TOKEN = re.compile(r"ExponentPushToken\[[A-Za-z0-9_-]{8,200}\]")
EXPO_PUSH = "https://exp.host/--/api/v2/push/send"

Confirm = Callable[[str, str, str], Awaitable[bool]]
Call = Callable[[dict], Awaitable[dict]]


# -- encoding and crypto (the same construction as the app and NovaDesk) ---------


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hkdf(ikm: bytes, salt: bytes, info: str) -> bytes:
    return HKDF(hashes.SHA256(), 32, salt, info.encode()).derive(ikm)


def session_key(shared: bytes, host_id: str, device_id: str) -> bytes:
    return _hkdf(shared, f"novaconnect/v1|{host_id}|{device_id}".encode(), "session")


def pair_material(shared: bytes, secret: bytes, host_id: str, device_id: str) -> tuple[bytes, str]:
    """The pairing key and the six-digit code both screens show."""
    key = _hkdf(shared, secret, f"novaconnect/v1 pair|{host_id}|{device_id}")
    number = int.from_bytes(
        _hkdf(shared, secret, f"novaconnect/v1 code|{host_id}|{device_id}")[:4], "big"
    )
    code = f"{number % 1_000_000:06d}"
    return key, f"{code[:3]} {code[3:]}"


def seal(key: bytes, direction: str, body: Any) -> str:
    envelope = {"ts": int(time.time() * 1000), "id": secrets.token_hex(8), "body": body}
    nonce = os.urandom(12)
    plaintext = json.dumps(envelope, separators=(",", ":")).encode()
    return b64e(nonce + ChaCha20Poly1305(key).encrypt(nonce, plaintext, direction.encode()))


class Replay:
    """Envelope ids seen inside the freshness window."""

    def __init__(self) -> None:
        self._seen: dict[str, int] = {}

    def accept(self, envelope_id: str, ts: int) -> bool:
        now = int(time.time() * 1000)
        if abs(now - ts) > REPLAY_WINDOW_MS or envelope_id in self._seen:
            return False
        if len(self._seen) > 4096:
            self._seen = {k: v for k, v in self._seen.items() if now - v <= REPLAY_WINDOW_MS}
        self._seen[envelope_id] = ts
        return True


def unseal(key: bytes, direction: str, box: str, replay: Replay) -> Any:
    """The body of a sealed envelope. Raises ValueError for anything forged, stale or replayed."""
    try:
        raw = b64d(box)
        plaintext = ChaCha20Poly1305(key).decrypt(raw[:12], raw[12:], direction.encode())
        envelope = json.loads(plaintext)
    except (InvalidTag, ValueError, TypeError) as exc:
        raise ValueError("not sealed for us") from exc
    ts, envelope_id = envelope.get("ts"), envelope.get("id")
    if (
        not isinstance(ts, int)
        or not isinstance(envelope_id, str)
        or not replay.accept(envelope_id, ts)
    ):
        raise ValueError("stale or replayed")
    return envelope.get("body")


def http_url(relay: str) -> str:
    """The relay's https:// URL (http:// only for a local test relay)."""
    relay = relay.strip().rstrip("/")
    if relay.startswith("wss://"):
        relay = "https://" + relay[6:]
    elif relay.startswith("ws://"):
        relay = "http://" + relay[5:]
    elif "://" not in relay:
        relay = "https://" + relay
    parts = urlsplit(relay)
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parts.hostname or (parts.scheme != "https" and not (parts.scheme == "http" and local)):
        raise ValueError("The relay must be an https:// address.")
    return relay


# -- identity ----------------------------------------------------------------------


def load_state(path: Path | None = None) -> dict:
    """This computer's identity and paired phones, made on first use."""
    path = path or STATE_FILE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if (
            ID.fullmatch(state.get("hostId", ""))
            and SECRET.fullmatch(state.get("secret", ""))
            and len(b64d(state.get("key", ""))) == 32
        ):
            state.setdefault("devices", {})
            return state
    except (OSError, ValueError, AttributeError):
        pass
    private = X25519PrivateKey.generate().private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    state = {
        "hostId": b64e(os.urandom(16)),
        "secret": b64e(os.urandom(32)),
        "key": b64e(private),
        "devices": {},
    }
    save_state(state, path)
    return state


def save_state(state: dict, path: Path | None = None) -> None:
    path = path or STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(state, out, indent=1)
    os.replace(temp, path)


# -- the host ----------------------------------------------------------------------


class RelayHost:
    """One computer's connection to the relay: pairing, sealed RPC and presence."""

    def __init__(
        self,
        relay: str,
        *,
        app: str = "novacode-cli",
        confirm: Confirm | None = None,
        path: Path | None = None,
        name: str | None = None,
    ) -> None:
        self.relay = http_url(relay)
        self.app = app
        self.confirm = confirm
        self.call: Call | None = None
        self.name = name or socket.gethostname() or "This computer"
        self._path = path or STATE_FILE
        self._state = load_state(self._path)
        self._private = X25519PrivateKey.from_private_bytes(b64d(self._state["key"]))
        self._keys: dict[str, bytes] = {}
        self._replay = Replay()
        self._offer: tuple[bytes, float] | None = None
        self._online: dict[str, bool] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self.connected = False
        self.ready = asyncio.Event()  # set on the first hello answered, or a fatal refusal
        self.error: str | None = None

    @property
    def host_id(self) -> str:
        return self._state["hostId"]

    @property
    def public_key(self) -> str:
        return b64e(
            self._private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        )

    def pairing_link(self) -> str:
        """A fresh single-use pairing link; any earlier unused one stops working."""
        secret = os.urandom(32)
        self._offer = (secret, time.monotonic() + OFFER_TTL)
        query = {
            "v": "1",
            "r": self.relay,
            "h": self.host_id,
            "k": self.public_key,
            "s": b64e(secret),
            "n": self.name,
        }
        return "novaconnect://pair?" + urlencode(query)

    def devices(self) -> list[dict]:
        return [
            {
                "id": device_id,
                **{k: v for k, v in info.items() if k != "key"},
                "online": self._online.get(device_id, False),
            }
            for device_id, info in self._state["devices"].items()
        ]

    def refresh_devices(self) -> None:
        """Re-read the saved phones. A follower never writes them, so it looks at what the
        session that holds the relay saved (a phone paired since, its push token)."""
        self._state = load_state(self._path)

    async def revoke(self, device_id: str) -> bool:
        """Forget a phone here and at the relay. True when it was paired."""
        known = self._state["devices"].pop(device_id, None) is not None
        self._keys.pop(device_id, None)
        if known:
            await asyncio.to_thread(save_state, self._state, self._path)
        await self._send({"t": "revoke", "device": device_id})  # if offline, done at the next hello
        return known

    # -- connection -------------------------------------------------------------

    async def run(self) -> None:
        """Stay connected, reconnecting with backoff, until cancelled or refused."""
        url = re.sub(r"^http", "ws", self.relay) + "/v1/connect?host=" + self.host_id
        backoff = 1.0
        async with aiohttp.ClientSession() as http:
            while True:
                started = time.monotonic()
                code = None
                try:
                    async with http.ws_connect(url, max_msg_size=MAX_FRAME, autoping=True) as ws:
                        self._ws = ws
                        await self._send(
                            {"t": "hello", "role": "host", "secret": self._state["secret"]}
                        )
                        pinger = asyncio.create_task(self._ping(ws))
                        try:
                            await self._receive(ws)
                        finally:
                            pinger.cancel()
                        code = ws.close_code
                except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                    self.error = f"Could not reach the relay: {exc}"
                finally:
                    self._ws = None
                    self.connected = False
                    self._online.clear()
                if code == 4001:
                    self.error = "The relay refused this computer's identity. Delete ~/.nova/novaconnect.json to make a new one, then pair again."
                    self.ready.set()
                    return
                if code == 4000:
                    self.error = "Another Nova session on this computer took over NovaConnect."
                    self.ready.set()
                    return
                if time.monotonic() - started > 30:
                    backoff = 1.0
                await asyncio.sleep(backoff * random.uniform(0.75, 1.25))
                backoff = min(backoff * 2, 30.0)

    async def _ping(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        with contextlib.suppress(Exception):
            while not ws.closed:
                await asyncio.sleep(PING_EVERY)
                async with self._send_lock:
                    await ws.send_str("ping")

    async def _receive(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            try:
                message = await ws.receive(timeout=SILENCE)
            except TimeoutError:
                return  # silent too long: reconnect
            if message.type != aiohttp.WSMsgType.TEXT:
                return
            if message.data == "pong":
                continue
            try:
                frame = json.loads(message.data)
            except ValueError:
                continue
            if isinstance(frame, dict):
                await self._dispatch(frame)

    async def _send(self, frame: dict) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            return
        async with self._send_lock:
            with contextlib.suppress(Exception):
                await ws.send_str(json.dumps(frame))

    def _spawn(self, work: Awaitable) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _dispatch(self, frame: dict) -> None:
        kind = frame.get("t")
        if kind == "ready":
            self.connected, self.error = True, None
            self.ready.set()
            await self._presence(frame.get("devices"))
        elif kind == "presence":
            await self._presence(frame.get("devices"))
        elif kind == "pair":
            self._spawn(self._pair(frame))
        elif kind == "msg":
            self._spawn(self._message(frame))
        elif kind == "error":
            logger.debug("NovaConnect relay error: %s", frame)

    async def _presence(self, devices: object) -> None:
        if not isinstance(devices, list):
            return
        self._online = {
            d["id"]: bool(d.get("online"))
            for d in devices
            if isinstance(d, dict) and isinstance(d.get("id"), str)
        }
        for device_id in self._online:
            if device_id not in self._state["devices"]:
                await self._send({"t": "revoke", "device": device_id})  # removed here while offline

    # -- pairing ----------------------------------------------------------------

    async def _pair(self, frame: dict) -> None:
        device_id, key, box = frame.get("from"), frame.get("key"), frame.get("box")
        if not (
            isinstance(device_id, str)
            and ID.fullmatch(device_id)
            and isinstance(key, str)
            and isinstance(box, str)
        ):
            return

        async def refuse(error: str, pair_key: bytes | None = None) -> None:
            reply: dict = {"t": "pair-result", "to": device_id}
            if pair_key is None:
                reply["error"] = error
            else:
                reply["box"] = seal(pair_key, "pair-h2d", {"ok": False, "error": error})
            await self._send(reply)

        offer = self._offer
        if offer is None or time.monotonic() > offer[1]:
            return await refuse("This pairing code has expired. Make a new one on the computer.")
        try:
            shared = self._private.exchange(X25519PublicKey.from_public_bytes(b64d(key)))
            pair_key, code = pair_material(shared, offer[0], self.host_id, device_id)
            body = unseal(pair_key, "pair-d2h", box, self._replay)
        except ValueError:
            # Without the secret nobody can make a valid request, so a bad one does not
            # spend the code.
            return await refuse("This pairing code is not valid.")
        if self._offer is not offer:
            return await refuse("This pairing code was already used.", pair_key)
        self._offer = None  # single use, whatever the answer
        name = body.get("name") if isinstance(body, dict) else None
        platform = body.get("platform") if isinstance(body, dict) else None
        token = body.get("token") if isinstance(body, dict) else None
        if not (
            isinstance(name, str)
            and isinstance(platform, str)
            and isinstance(token, str)
            and SECRET.fullmatch(token)
        ):
            return await refuse("The phone sent an incomplete request.", pair_key)
        name, platform = name.strip()[:64] or "Phone", platform.strip()[:16]
        allowed = False
        if self.confirm is not None:
            with contextlib.suppress(Exception):
                allowed = await asyncio.wait_for(self.confirm(name, platform, code), CONFIRM_TTL)
        if not allowed:
            return await refuse("Pairing was not allowed on the computer.", pair_key)
        self._state["devices"][device_id] = {
            "name": name,
            "platform": platform,
            "key": key,
            "added": int(time.time()),
        }
        self._keys.pop(device_id, None)
        await asyncio.to_thread(save_state, self._state, self._path)
        await self._send(
            {"t": "allow", "device": device_id, "hash": hashlib.sha256(token.encode()).hexdigest()}
        )
        await self._send(
            {
                "t": "pair-result",
                "to": device_id,
                "box": seal(pair_key, "pair-h2d", {"ok": True, "name": self.name, "app": self.app}),
            }
        )

    # -- sessions ---------------------------------------------------------------

    def _key(self, device_id: str) -> bytes | None:
        if device_id not in self._keys:
            device = self._state["devices"].get(device_id)
            if device is None:
                return None
            shared = self._private.exchange(X25519PublicKey.from_public_bytes(b64d(device["key"])))
            self._keys[device_id] = session_key(shared, self.host_id, device_id)
        return self._keys[device_id]

    async def _message(self, frame: dict) -> None:
        device_id, box = frame.get("from"), frame.get("box")
        if not isinstance(device_id, str) or not isinstance(box, str):
            return
        key = self._key(device_id)
        if key is None:
            return await self._send({"t": "revoke", "device": device_id})
        try:
            body = unseal(key, "d2h", box, self._replay)
        except ValueError:
            logger.debug("Dropped a NovaConnect frame that did not open")
            return
        rpc = body.get("rpc") if isinstance(body, dict) else None
        if not isinstance(rpc, dict) or self.call is None:
            return
        try:
            params = rpc.get("params") if isinstance(rpc.get("params"), dict) else {}
            if rpc.get("method") == "tools/call" and params.get("name") == "push_register":
                response = await self._register_push(device_id, rpc)
            else:
                response = await self.call(rpc)
        except Exception as exc:  # noqa: BLE001 - the phone gets an error, the host keeps going
            response = {
                "jsonrpc": "2.0",
                "id": rpc.get("id"),
                "error": {"code": -32603, "message": str(exc)[:200]},
            }
        box = seal(key, "h2d", {"rpc": response})
        if len(box) > MAX_FRAME - 1024:
            # The relay closes a socket that sends an oversized frame; answer with an error.
            too_big = {
                "jsonrpc": "2.0",
                "id": rpc.get("id"),
                "error": {"code": -32603, "message": "That answer is too large to send."},
            }
            box = seal(key, "h2d", {"rpc": too_big})
        await self._send({"t": "msg", "to": device_id, "box": box})

    async def _register_push(self, device_id: str, rpc: dict) -> dict:
        """A phone's push token, kept with its pairing: unpairing ends its notifications.

        An empty token turns them off.
        """
        args = rpc["params"].get("arguments") or {}
        token, computer = args.get("token") or "", args.get("computer") or ""
        ok = not token or (
            isinstance(token, str)
            and PUSH_TOKEN.fullmatch(token) is not None
            and isinstance(computer, str)
            and 0 < len(computer) <= 200
        )
        device = self._state["devices"].get(device_id)
        if ok and device is not None:
            if token:
                device["push"] = {"token": token, "computer": computer}
            else:
                device.pop("push", None)
            await asyncio.to_thread(save_state, self._state, self._path)
        text = json.dumps({"ok": True} if ok else "That is not a push token.")
        return {
            "jsonrpc": "2.0",
            "id": rpc.get("id"),
            "result": {"content": [{"type": "text", "text": text}], "isError": not ok},
        }

    def notify(self, title: str, body: str, data: dict) -> None:
        """Tell the phones that asked, through Expo's push service.

        The type of request, a session name and where to open leave the encrypted link,
        never the request's content (see ``notices``). ``data["kind"]`` picks the channel;
        an approval's id gives the notification Approve and Deny buttons.
        """
        channel = channel_for(str(data.get("kind", "")))
        category = {"categoryId": "approval"} if data.get("approval") else {}
        messages = [
            {
                **category,
                "to": device["push"]["token"],
                "title": title[:120],
                "body": body[:120],
                "sound": "default",
                "priority": "high" if channel == "nova" else "normal",
                "channelId": channel,
                "data": {**data, "computer": device["push"]["computer"]},
            }
            for device in self._state["devices"].values()
            if isinstance(device.get("push"), dict)
        ]
        if messages:
            self._spawn(self._post_push(messages))

    @staticmethod
    async def _post_push(messages: list[dict]) -> None:
        # ponytail: fire and forget; an uninstalled app keeps its token until the phone is unpaired.
        with contextlib.suppress(Exception):
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                await session.post(EXPO_PUSH, json=messages)

    async def broadcast(self, body: dict) -> None:
        """Send an unsolicited, sealed message (such as "changed") to every online phone."""
        for device_id, online in list(self._online.items()):
            key = self._key(device_id) if online else None
            if key is not None:
                await self._send({"t": "msg", "to": device_id, "box": seal(key, "h2d", body)})

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
