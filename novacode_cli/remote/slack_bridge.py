"""Slack over Socket Mode: no public URL, just an app token and a bot token.

Socket Mode opens an outbound WebSocket (``apps.connections.open``), so a
gateway on a laptop or home server works without exposing a port. Each event
envelope is acknowledged at once; Slack redelivers unacknowledged ones.

Who is answered:

* the users in ``allowed_user_ids`` (``--user-id``), in the configured channel
  and in direct messages; they are the owner side and may approve actions;
* in the gateway, anyone else who sends a direct message gets a pairing code
  (``remote/pairing.py``) and, once approved, is answered as a guest.

Slack keeps ``/`` for its own slash commands, so a leading ``!`` stands in for
Nova's: ``!stop``, ``!approve …``, ``!pair approve CODE``. A message in a
thread is answered in that thread, which is a conversation of its own.

Slack app setup: enable Socket Mode (app token with ``connections:write``),
bot scopes ``chat:write``, ``channels:history``, ``groups:history``,
``im:history``, and the bot events ``message.channels``, ``message.groups``,
``message.im``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections import OrderedDict
from typing import Any

import aiohttp

from novacode_cli.remote import pairing
from novacode_cli.remote.bridge import BridgeConfig, RemoteMessage, RemotePlatform, chunk_message
from novacode_cli.remote.streaming import PagedEditor, connected_editor

logger = logging.getLogger(__name__)

API = "https://slack.com/api/"
_RECONNECT_MAX = 60


def to_mrkdwn(text: str) -> str:
    """Markdown as Slack's mrkdwn: bold, links, headings; code is left alone."""
    parts = re.split(r"(```.*?```|`[^`\n]*`)", text, flags=re.DOTALL)
    out = []
    for index, part in enumerate(parts):
        if index % 2:  # code: only Slack's three control characters are escaped
            out.append(part.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
            continue
        part = part.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        part = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", part)
        part = re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", part, flags=re.MULTILINE)
        part = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: f"*{m[1] or m[2]}*", part)
        part = re.sub(r"~~(.+?)~~", r"~\1~", part)
        out.append(part)
    return "".join(out)


class SlackBridge:
    """One Slack workspace: the configured channel plus direct messages."""

    def __init__(
        self,
        config: BridgeConfig,
        message_queue: asyncio.Queue,
        *,
        app_token: str,
        on_status=None,  # noqa: ANN001
        api: str = API,
    ) -> None:
        self._config, self._queue, self._on_status = config, message_queue, on_status
        self._app_token = app_token
        self._api = api
        self._session: aiohttp.ClientSession | None = None
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._ready = asyncio.Event()
        self._connected = False
        self._last_error: str | None = None
        self._bot_id = ""
        self._bot_name = ""
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._owners: OrderedDict[str, str] = OrderedDict()

    # -- what the manager reads ---------------------------------------------------

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def bot_user(self) -> str:
        return self._bot_name

    async def wait_for_ready(self, timeout: float = 30) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout)
        return self._connected

    async def stream_target(self, *, sid: str = "root") -> RemoteMessage | None:
        if not self._connected:
            return None
        return self._target(str(self._config.chat_id), None, {"sid": sid})

    # -- Web API --------------------------------------------------------------------

    async def _call(self, method: str, token: str | None = None, **fields: Any) -> dict:
        assert self._session is not None
        headers = {"Authorization": f"Bearer {token or self._config.token}"}
        async with self._session.post(
            self._api + method,
            json=fields,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            if response.status == 429:  # noqa: PLR2004
                await asyncio.sleep(float(response.headers.get("Retry-After", "1")))
                return await self._call(method, token, **fields)
            data = await response.json(content_type=None)
        if not data.get("ok"):
            raise RuntimeError(f"Slack {method}: {data.get('error', 'failed')}")
        return data

    async def _status(self, text: str) -> None:
        if self._on_status:
            await self._on_status(text)

    # -- outgoing -------------------------------------------------------------------

    def _target(self, channel: str, thread: str | None, route: dict) -> RemoteMessage:
        async def send(text: str) -> str:
            fields = {"channel": channel, "text": to_mrkdwn(text), "unfurl_links": False}
            if thread:
                fields["thread_ts"] = thread
            ts = (await self._call("chat.postMessage", **fields))["ts"]
            self._owners[ts] = str(route.get("sid", "root"))
            if len(self._owners) > 2000:  # noqa: PLR2004
                self._owners.popitem(last=False)
            return ts

        async def edit(ts: str, text: str) -> None:
            await self._call("chat.update", channel=channel, ts=ts, text=to_mrkdwn(text))

        async def delete(ts: str) -> None:
            await self._call("chat.delete", channel=channel, ts=ts)

        def pages(text: str) -> list[str]:
            return chunk_message(text, RemotePlatform.SLACK)

        def editor():  # noqa: ANN202
            return connected_editor(self, PagedEditor(pages, send, edit, delete))

        async def reply(text: str) -> None:
            for page in pages(text):
                await send(page)

        async def ask(text: str):  # noqa: ANN202
            sent = [await send(page) for page in pages(text)]

            async def remove() -> None:
                for ts in sent:
                    with contextlib.suppress(Exception):
                        await delete(ts)

            return remove

        return RemoteMessage(
            RemotePlatform.SLACK,
            channel,
            "Nova",
            "",
            reply,
            edit_fn=editor(),
            answer_edit_fn=editor(),
            ask_fn=ask,
            thread_id=thread,
            route=route,
        )

    # -- incoming -------------------------------------------------------------------

    def _owner_side(self, user: str) -> bool:
        return user in {str(u) for u in self._config.allowed_user_ids}

    async def _incoming(self, event: dict) -> None:
        if event.get("type") != "message" or event.get("subtype") or event.get("bot_id"):
            return
        user, channel = str(event.get("user", "")), str(event.get("channel", ""))
        text = str(event.get("text") or "").strip()
        ts = str(event.get("ts", ""))
        if not user or not channel or not ts or user == self._bot_id:
            return
        key = f"{channel}:{ts}"
        if key in self._seen:  # Slack redelivers on a slow ack
            return
        self._seen[key] = None
        if len(self._seen) > 2000:  # noqa: PLR2004
            self._seen.popitem(last=False)

        direct = event.get("channel_type") == "im"
        guest = False
        if self._owner_side(user):
            if channel != str(self._config.chat_id) and not direct:
                return  # other channels are not Nova's
        elif direct and pairing.enabled():
            if not pairing.is_paired("slack", user):
                await self._offer_pairing(channel, user)
                return
            guest = True
        else:
            if channel == str(self._config.chat_id):
                await self._status(
                    f"Slack blocked sender {user}. In Nova: /remote allow-user slack {user}"
                )
            return

        if self._bot_id:
            text = text.replace(f"<@{self._bot_id}>", "").strip()
        if text.startswith("!"):
            text = "/" + text[1:]  # Slack keeps "/" for its own commands
        if not text:
            return
        thread = event.get("thread_ts")
        message = self._target(channel, str(thread) if thread else None, {})
        message.user_name = user
        message.sender_id = user
        message.text = text
        message.guest = guest
        message.reply_to_owner = self._owners.get(str(thread)) if thread else None
        message.approval_check = lambda sender: not guest and self._owner_side(str(sender))
        await self._queue.put(message)

    async def _offer_pairing(self, channel: str, user: str) -> None:
        offered = pairing.offer("slack", user, user)
        if offered is None:
            return
        reply, code = offered
        with contextlib.suppress(Exception):
            await self._call("chat.postMessage", channel=channel, text=reply)
        if code:
            notice = pairing.owner_notice("slack", user, f"<@{user}>", code).replace(
                "/pair", "!pair"
            )
            with contextlib.suppress(Exception):
                await self._call("chat.postMessage", channel=str(self._config.chat_id), text=notice)

    async def _envelope(self, data: dict) -> bool:
        """Handle one Socket Mode frame; False asks for a reconnect."""
        if data.get("envelope_id") and self._socket is not None:
            await self._socket.send_str(json.dumps({"envelope_id": data["envelope_id"]}))
        kind = data.get("type")
        if kind == "disconnect":
            return False
        if kind == "events_api":
            event = (data.get("payload") or {}).get("event") or {}
            try:
                await self._incoming(event)
            except Exception:  # one bad event must not drop the connection
                logger.exception("Slack event failed")
        return True

    # -- lifecycle ------------------------------------------------------------------

    async def _session_once(self) -> None:
        opened = await self._call("apps.connections.open", token=self._app_token)
        assert self._session is not None
        async with self._session.ws_connect(opened["url"], heartbeat=30) as socket:
            self._socket = socket
            self._connected = True
            self._ready.set()
            async for frame in socket:
                if frame.type != aiohttp.WSMsgType.TEXT:
                    break
                if not await self._envelope(json.loads(frame.data)):
                    break
        self._socket = None

    async def run(self) -> None:
        delay = 1
        self._session = aiohttp.ClientSession()
        try:
            identity = await self._call("auth.test")
            self._bot_id = str(identity.get("user_id", ""))
            self._bot_name = str(identity.get("user", "Nova"))
            while True:
                try:
                    await self._session_once()
                    delay = 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - reconnect with backoff
                    self._last_error = str(exc)
                    logger.warning("Slack connection lost: %s", exc)
                    if not self._ready.is_set():
                        raise
                self._connected = False
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RECONNECT_MAX)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
        finally:
            self._connected = False
            self._ready.set()
            await self.stop()

    async def stop(self) -> None:
        self._connected = False
        if self._socket is not None:
            with contextlib.suppress(Exception):
                await self._socket.close()
            self._socket = None
        if self._session is not None:
            await self._session.close()
            self._session = None
