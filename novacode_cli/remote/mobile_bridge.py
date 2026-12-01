"""NovaConnect: the phone app talks to this CLI session over the LAN.

The phone loads ``mobile/index.html`` from ``GET /`` and calls ``POST /mcp``
with the same JSON-RPC subset NovaDesk serves (``list_tasks``, ``read_task``,
``send_message``), so one client works against both hosts. This session is
the single task ``cli``.

Security: binds the LAN on purpose (that is the feature), so every API call
must carry the pairing token as a bearer header, compared in constant time.
The token travels in the pairing link's fragment, never in a query string.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import socket
from pathlib import Path

from aiohttp import web

from novacode_cli.remote.bridge import BridgeConfig, RemoteMessage, RemotePlatform
from novacode_cli.remote.streaming import PagedEditor, connected_editor

PAGE = 40  # matches NovaDesk's read_task page
MAX_ITEMS = 500
MAX_TEXT = 16_000
TASK_ID = "cli"
APP_FILE = Path(__file__).with_name("mobile") / "index.html"


def lan_address() -> str:
    """The interface address other devices on the LAN can reach."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))  # UDP connect sends nothing
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


class MobileBridge:
    def __init__(self, config: BridgeConfig, message_queue: asyncio.Queue, *, port: int, on_status=None):
        self._config, self._queue, self._port, self._on_status = config, message_queue, port, on_status
        self._items: list[dict] = []  # {"id", "role", "text"}; text "" means deleted
        self._next_id = 0
        self._running = False
        self._runner: web.AppRunner | None = None
        self._ready = asyncio.Event()
        self._connected = False
        self._last_error: str | None = None

    is_connected = property(lambda self: self._connected)
    last_error = property(lambda self: self._last_error)
    bot_user = property(lambda self: "NovaConnect")

    @property
    def pairing_url(self) -> str:
        return f"http://{lan_address()}:{self._port}/#token={self._config.token}"

    async def wait_for_ready(self, timeout: float = 10) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            return False
        return self._connected

    # -- transcript -------------------------------------------------------

    def _add(self, role: str, text: str) -> int:
        self._next_id += 1
        self._items.append({"id": self._next_id, "role": role, "text": text[:MAX_TEXT]})
        del self._items[:-MAX_ITEMS]
        return self._next_id

    def _set(self, item_id: int, text: str) -> None:
        for item in self._items:
            if item["id"] == item_id:
                item["text"] = text[:MAX_TEXT]

    def _messages(self) -> list[dict]:
        return [{"role": i["role"], "text": i["text"]} for i in self._items if i["text"]]

    def _target(self, route: dict) -> RemoteMessage:
        def editor(role: str):
            async def send(text):
                return self._add(role, text)

            async def edit(item_id, text):
                self._set(item_id, text)

            async def delete(item_id):
                self._set(item_id, "")

            paged = PagedEditor(lambda text: [text], send, edit, delete)

            async def edit_fn(text, final=False):
                await paged(text, final)
                if final and role == "assistant":
                    self._running = False

            return connected_editor(self, edit_fn)

        async def reply(text):
            self._add("assistant", text)
            self._running = False

        async def ask(text):
            item_id = self._add("assistant", text)

            async def remove():
                self._set(item_id, "")

            return remove

        return RemoteMessage(
            RemotePlatform.MOBILE,
            TASK_ID,
            "Nova",
            "",
            reply,
            edit_fn=editor("notice"),
            answer_edit_fn=editor("assistant"),
            ask_fn=ask,
            route=route,
        )

    async def stream_target(self, *, sid="root") -> RemoteMessage | None:
        return self._target({"sid": sid}) if self._connected else None

    # -- tools ------------------------------------------------------------

    async def _tool(self, name: str, args: dict) -> dict:
        state = "running" if self._running else "idle"
        if name == "list_tasks":
            task = {"id": TASK_ID, "title": "NovaCode CLI", "state": state, "items": len(self._messages())}
            return {"tasks": [task], "activeId": TASK_ID, "liveTaskId": TASK_ID if self._running else None}
        if name == "read_task":
            messages = self._messages()
            offset = args.get("offset", 0)
            offset = max(0, min(offset if isinstance(offset, int) else 0, len(messages)))
            page = messages[offset : offset + PAGE]
            end = offset + len(page)
            return {
                "taskId": TASK_ID,
                "title": "NovaCode CLI",
                "state": state,
                "nextOffset": end if end < len(messages) else None,
                "messages": page,
            }
        if name == "send_message":
            text = args.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("text is required")
            text = text.strip()[:MAX_TEXT]
            self._add("user", text)
            self._running = True
            message = self._target({})
            message.text = text
            message.user_name = "Phone"
            message.sender_id = "novaconnect"
            try:
                self._queue.put_nowait(message)
            except asyncio.QueueFull:
                self._running = False
                raise ValueError("Nova's queue is full; try again shortly") from None
            return {"taskId": TASK_ID, "started": True}
        raise ValueError(f"{name} is not available from the CLI")

    async def _rpc(self, request: web.Request) -> web.Response:
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(supplied.encode(), self._config.token.encode()):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            call = await request.json()
            if not isinstance(call, dict):
                raise ValueError
        except ValueError:
            return web.json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}}, status=400)
        cid = call.get("id")
        if call.get("method") == "initialize":
            result = {"serverInfo": {"name": "novacode-cli"}, "capabilities": {"tools": {}}}
            return web.json_response({"jsonrpc": "2.0", "id": cid, "result": result})
        if call.get("method") != "tools/call" or not isinstance(call.get("params"), dict):
            return web.json_response({"jsonrpc": "2.0", "id": cid, "error": {"code": -32601, "message": "unknown method"}})
        params = call["params"]
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            value, error = await self._tool(str(params.get("name", "")), args), False
        except ValueError as exc:
            value, error = str(exc), True
        content = [{"type": "text", "text": json.dumps(value)}]
        return web.json_response({"jsonrpc": "2.0", "id": cid, "result": {"content": content, "isError": error}})

    async def _page(self, _request: web.Request) -> web.Response:
        return web.FileResponse(APP_FILE, headers={"Cache-Control": "no-store"})

    # -- lifecycle --------------------------------------------------------

    async def run(self) -> None:
        try:
            app = web.Application(client_max_size=64_000)
            app.router.add_get("/", self._page)
            app.router.add_post("/mcp", self._rpc)
            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            await web.TCPSite(self._runner, "0.0.0.0", self._port).start()
            self._connected = True
            self._ready.set()
            await asyncio.Event().wait()
        except OSError as exc:
            self._last_error = f"Could not listen on port {self._port}: {exc.strerror or exc}"
        finally:
            self._ready.set()
            await self.stop()

    async def stop(self) -> None:
        self._connected = False
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
