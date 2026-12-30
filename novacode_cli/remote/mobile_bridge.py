"""NovaConnect: the phone app talks to this CLI session.

Both transports carry the same JSON-RPC calls NovaDesk serves, so one client
works against both hosts:

* Relay (default): no port is opened; ``relay_host.RelayHost`` keeps an
  outbound, end-to-end encrypted connection to a NovaConnect relay, so the
  phone works from any network. The host tells online phones when something
  changed, so they need not poll.
* Local: binds the LAN on purpose, so every call must carry the pairing token
  as a bearer header, compared in constant time.

Each Nova session (the main one and every ``/session new`` tab) is a task, like
a Telegram topic: the TUI binds sessions through ``ensure_session_topic``. A
task's transcript is typed (``mobile_feed.Feed``): replies, thinking, tool
calls with their output and diffs, todos, subagents, team notes, images and
questions, folded from the same UI events the chat bridges' status lines get.

Everything the chat bridges do in the TUI works from the phone too, because
it is the same ``RemoteMessage`` path: slash commands and their panels, skills,
questions, ``/stop``, ``/steer``, ``/redirect``, ``/goal``, ``/btw``, images
and voice notes. Tool approvals for the phone's turns go to the phone
(``respond_approval``) through the single-use broker.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import io
import json
import os
import re
import secrets
import socket
import time
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import web

from novacode_cli.remote import peers
from novacode_cli.remote.bridge import BridgeConfig, RemoteMessage, RemotePlatform
from novacode_cli.remote.mobile_feed import TEXT, Feed, parse_question
from novacode_cli.remote.notices import approval_notice
from novacode_cli.remote.streaming import connected_editor

PAGE = 40  # legacy read_task page, as NovaDesk's
ROOT = "root"
TASK_ID = "cli"  # the main session's task id, as older app builds know it
SENDER = "novaconnect"  # every paired phone acts as one user of this session
APP_FILE = Path(__file__).with_name("mobile") / "index.html"
IMAGE_SIDE = 1280
IMAGES_KEPT = 40
IMAGE_CHUNK = 120_000  # base64 characters per read_image call
UPLOAD_CHUNK = 160_000  # base64 characters per upload call
UPLOAD_MAX = 8 * 1024 * 1024
UPLOADS_KEPT = 8
UPLOAD_TTL = 600.0
FOLLOW_CHECK = 3.0  # seconds between a follower's looks at the leader
PEER_WATCH = 2.0  # seconds between the leader's looks at its followers' sessions
#: The argument that names the session, or an id that session handed out, per call.
ROUTE_KEY = {
    "read_task": "taskId",
    "read_item": "taskId",
    "send_message": "taskId",
    "read_modes": "taskId",
    "set_mode": "taskId",
    "close_task": "taskId",
    "warm_voice": "taskId",
    "read_usage": "taskId",
    "launch_options": "host",
    "create_task": "host",
    "read_image": "id",
    "respond_approval": "id",
}
PUSH_DELAY = 0.25
JOB_LOG_CHARS = 40_000  # the tail of a background job's output the phone reads
_TERMINAL = "**You · terminal**\n\n"
LAUNCH_HOST = "rc"
SENT_KEPT = 64
SENT_ID_MAX = 64
_DIFF_POST = re.compile(r"^✏️ `[^`]+`")

if TYPE_CHECKING:
    from novacode_cli.remote.relay_host import RelayHost


def _jobs():
    from novacode_cli.shell.jobs import get_registry

    return get_registry()


def lan_address() -> str:
    """The interface address other devices on the LAN can reach."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))  # UDP connect sends nothing
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def thumbnail(path: Path | io.BytesIO) -> tuple[bytes, int, int]:
    """An image as a JPEG of at most IMAGE_SIDE pixels a side."""
    from PIL import Image

    with Image.open(path) as image:
        image.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
        if image.mode not in ("RGB", "L"):
            background = Image.new("RGB", image.size, (255, 255, 255))
            rgba = image.convert("RGBA")
            background.paste(rgba, mask=rgba.split()[-1])
            image = background
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=82, optimize=True)
        return out.getvalue(), image.width, image.height


class MobileBridge:
    def __init__(
        self,
        config: BridgeConfig,
        message_queue: asyncio.Queue,
        *,
        port: int,
        on_status=None,
        relay: RelayHost | None = None,
    ):
        self._config, self._queue, self._port, self._on_status = (
            config,
            message_queue,
            port,
            on_status,
        )
        self.relay = relay
        if relay is not None:
            relay.call = self.call
        self._feeds: dict[str, Feed] = {}
        self._topics: dict[int, str] = {}  # topic id -> sid
        self._next_topic = 0
        self._feed_for(ROOT, "NovaCode")
        # broker nonce -> (task id, text, title, kind)
        self._approvals: dict[str, tuple[str, str, str, str]] = {}
        self._images: OrderedDict[str, bytes] = OrderedDict()
        self._uploads: dict[str, dict] = {}
        self._sent: OrderedDict[str, None] = OrderedDict()  # client ids of sends already taken
        self._menu: list[dict] = []
        self._push: asyncio.TimerHandle | None = None
        self.app = None  # the terminal (NovaApp), once it shares its sessions: the modes are its
        self.launcher = None  # what opens new sessions for the phone (rc.RemoteControl)
        self._runner: web.AppRunner | None = None
        self._ready = asyncio.Event()
        self._connected = False
        self._last_error: str | None = None
        # Another NovaCode here may hold the relay: this one is then a follower (see peers).
        self.role = peers.LEADER if relay is not None else "local"
        self._group = Path.cwd().name or "NovaCode"  # what the phone calls this process
        self._peer_token = ""
        self._http: aiohttp.ClientSession | None = None

    is_connected = property(lambda self: self._connected)
    last_error = property(lambda self: self._last_error)
    bot_user = property(lambda self: "NovaConnect")

    def pairing_link(self) -> str:
        """The link the QR code carries; over the relay, a fresh single-use one."""
        if self.role == peers.FOLLOWER:
            return ""  # phones are paired from the session that holds the relay
        if self.relay is not None:
            return self.relay.pairing_link()
        return f"http://{lan_address()}:{self._port}/#token={self._config.token}"

    async def wait_for_ready(self, timeout: float = 10) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            return False
        return self._connected

    def adopt(self, previous: MobileBridge) -> None:
        """Keep a restarted bridge's sessions, transcripts, images and menu."""
        self._feeds, self._topics, self._next_topic = (
            previous._feeds,
            previous._topics,
            previous._next_topic,
        )
        self._images, self._menu, self._approvals = (
            previous._images,
            previous._menu,
            previous._approvals,
        )
        self.app, self.launcher = previous.app, previous.launcher
        for feed in self._feeds.values():
            feed.on_change = self._changed

    @property
    def _running(self) -> bool:
        return self._feeds[ROOT].running

    # -- sessions (the TUI's topic interface) -------------------------------------

    def _feed_for(self, sid: str, title: str) -> Feed:
        feed = self._feeds.get(sid)
        if feed is None:
            feed = Feed(sid, TASK_ID if sid == ROOT else sid, title)
            feed.on_change = self._changed
            self._feeds[sid] = feed
        return feed

    def _feed_of(self, task_id: object) -> Feed:
        if task_id in (None, "", TASK_ID):
            return self._feeds[ROOT]
        feed = next((f for f in self._feeds.values() if f.task_id == task_id), None)
        if feed is None:
            raise ValueError("That session is closed.")
        return feed

    async def ensure_session_topic(
        self, sid: str, session_id: str, name: str, *, verify: bool = False, group: str = ""
    ) -> int:
        """Give a session a topic id, as Telegram does, so messages can address it.

        *group* is the folder it works in, when that is not this process's own.
        """
        del session_id, verify
        feed = self._feed_for(sid, " ".join((name or "").split())[:80] or sid)
        if sid != ROOT and name:
            feed.title = " ".join(name.split())[:80]
        feed.group = group or feed.group
        if feed.tid is None:
            self._next_topic += 1
            feed.tid = self._next_topic
            self._topics[feed.tid] = sid
            self._changed()
        return feed.tid

    async def close_topic(self, thread_id: int) -> None:
        sid = self._topics.pop(thread_id, None)
        if sid and sid != ROOT:
            self._feeds.pop(sid, None)
            self._changed()

    async def post(self, text: str, *, thread_id: int | None = None, sid: str = ROOT) -> None:
        feed = self._feeds.get(self._topics.get(thread_id, sid) if thread_id is not None else sid)
        if feed is not None:
            feed.add("notice", text=text[:TEXT])

    async def sync_command_menu(self, commands: list[dict[str, str]]) -> bool:
        """The slash commands and skills the phone offers while typing."""
        self._menu = [
            {
                "command": str(c.get("command", "")),
                "description": str(c.get("description", ""))[:120],
            }
            for c in commands
            if isinstance(c, dict) and c.get("command")
        ]
        return True

    async def stream_target(self, *, sid=ROOT) -> RemoteMessage | None:
        if not self._connected:
            return None
        return self._target(self._feed_for(sid, sid if sid != ROOT else "NovaCode"))

    # -- the message every turn replies through -----------------------------------------

    def _target(self, feed: Feed) -> RemoteMessage:
        async def status(text, final=False):
            if final:
                feed.end_turn()
                # ponytail: the summary's own marker (status.py); a stopped turn is your doing
                if not text.startswith("⏹"):
                    failed = text.startswith("❌")
                    self._notify(
                        "Task failed" if failed else "Task finished",
                        "failed" if failed else "done",
                        feed,
                    )

        status_fn = connected_editor(self, status)
        status_fn.events = feed.event  # remote.status.feed hands it every UI event

        async def answer(text, final=False):
            feed.answer_text(text, final=final)

        async def reply(text):
            if text.startswith(_TERMINAL):  # a prompt typed in the terminal, mirrored
                feed.begin_turn()
                feed.add("user", text=text[len(_TERMINAL) :][:TEXT], via="terminal")
                return
            if feed.events_seen and _DIFF_POST.match(text):
                return  # the edit's tool card already carries this diff
            feed.add("assistant", text=text[:TEXT], author="Nova", streaming=False)
            if not feed.events_seen:
                feed.end_turn()

        async def ask(text):
            prompt, options = parse_question(text)
            item = feed.add("question", text=prompt[:TEXT], options=options, open=True)
            self._notify("Question for you", "question", feed)

            async def retract():
                feed.update(item, open=False)

            return retract

        async def approval(prompt: str, nonce: str):
            return await self._show_approval(feed, prompt, nonce)

        async def images(markdown: str, workspace_root: str | None) -> None:
            from novacode_cli.remote.images import resolve_workspace_image
            from novacode_cli.remote.telegram_format import image_sources

            sources = (await asyncio.to_thread(image_sources, markdown))[:5]
            for source in sources:
                path = await asyncio.to_thread(resolve_workspace_image, source, workspace_root)
                if path is not None:
                    await self._add_image(feed, path)

        async def read_image(path: str, workspace_root: str | None) -> None:
            from novacode_cli.remote.images import resolve_workspace_image

            resolved = await asyncio.to_thread(resolve_workspace_image, path, workspace_root)
            if resolved is not None:
                await self._add_image(feed, resolved)

        async def inline_image(data: bytes) -> None:
            await self._add_image(feed, io.BytesIO(data), caption="Screenshot")

        route = {"sid": feed.sid} if feed.tid is None else {"sid": feed.sid, "thread": feed.tid}
        message = RemoteMessage(
            RemotePlatform.MOBILE,
            self._config.chat_id,
            "Nova",
            "",
            reply,
            edit_fn=status_fn,
            answer_edit_fn=connected_editor(self, answer),
            ask_fn=ask,
            thread_id=feed.tid,
            route=route,
            image_preview_fn=images,
            read_image_fn=read_image,
            inline_image_fn=inline_image,
            approval_check=lambda _sender: self._connected,
            approval_fn=approval,
        )
        message.sender_id = SENDER
        return message

    async def _show_approval(self, feed: Feed, prompt: str, nonce: str):
        """The broker's approval card, until the phone answers it or it expires.

        The prompt is written for chat apps; the card has its own buttons and
        renders Markdown, so the session label and button hint are dropped.
        """
        title, kind = approval_notice(prompt)
        if kind == "plan":
            # The broker sends a plan as its Markdown; the card's title says what it is.
            text = prompt.removeprefix("Review plan approval\n\n")
            text = text.replace("\nChoose Approve or Reject below.\nExpires in 5 minutes.", "")
            if len(text) > TEXT:
                text = text[:TEXT] + "\n\n… The rest of the plan is on the computer."
        else:
            text = re.sub(r"Label \(JSON\):\n```\n.*?\n```\n", "", prompt, flags=re.S)
            text = re.sub(r"Details \d+/\d+ \(JSON\):\n```", "```json", text)
            text = text.replace("Choose Approve or Reject below.\n", "")[:TEXT]
        self._approvals[nonce] = (feed.task_id, text, title, kind)
        self._changed()
        self._notify(title, kind, feed, approval=nonce if kind == "approval" else "")

        async def retract():
            self._approvals.pop(nonce, None)
            self._changed()

        return retract

    async def _add_image(self, feed: Feed, path: Path | io.BytesIO, caption: str | None = None) -> None:
        try:
            data, width, height = await asyncio.to_thread(thumbnail, path)
        except Exception:  # noqa: BLE001 - a preview is best-effort
            return
        image_id = secrets.token_hex(8)
        self._images[image_id] = data
        while len(self._images) > IMAGES_KEPT:
            self._images.popitem(last=False)
        name = caption or getattr(path, "name", "") or "Image"
        feed.add("image", image=image_id, width=width, height=height, caption=name[:120])

    # -- push -------------------------------------------------------------------------------

    def _notify(self, title: str, kind: str, feed: Feed, *, approval: str = "") -> None:
        """A notification on the paired phones: the type of request, the session's name and where.

        A tool approval's nonce lets the phone answer it from the notification
        (``respond_approval``); only a paired phone's call over the relay can.
        """
        if self.relay is None:
            return
        item, multiple = feed.task_id, bool(peers.followers())
        if self.role == peers.FOLLOWER:
            item, multiple = peers.prefixed(os.getpid(), item), True
            approval = approval and peers.prefixed(os.getpid(), approval)
            self.relay.refresh_devices()
        # With several NovaCode sessions open, the folder tells them apart.
        where = self._group if multiple else "NovaCode"
        data = {"tab": "code", "item": item, "kind": kind}
        if approval:
            data["approval"] = approval
        self.relay.notify(title, f"{feed.title} · {where}", data)

    def _changed(self) -> None:
        """Tell online phones to look again, at most every PUSH_DELAY seconds."""
        if self.relay is None or self._push is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._push = loop.call_later(PUSH_DELAY, self._send_push)

    def _send_push(self) -> None:
        self._push = None
        if self.relay is not None:
            revs = {f.task_id: f.rev for f in self._feeds.values()}
            asyncio.ensure_future(self.relay.broadcast({"event": {"changed": revs}}))

    # -- tools ----------------------------------------------------------------------------

    def _tasks(self) -> dict:
        feeds = [self._feeds[ROOT], *(f for sid, f in self._feeds.items() if sid != ROOT)]
        tasks = [
            {
                "id": f.task_id,
                "title": f.title,
                "state": "running" if f.running else "idle",
                "items": f.visible(),
                "rev": f.rev,
                "main": f.sid == ROOT,
                "group": f.group or self._group,
                "closable": self.launcher is not None and f.sid != ROOT,
                "approvals": sum(entry[0] == f.task_id for entry in self._approvals.values()),
            }
            for f in feeds
        ]
        live = next((f.task_id for f in feeds if f.running), None)
        return {
            "tasks": tasks,
            "activeId": TASK_ID,
            "liveTaskId": live,
            "commands": len(self._menu),
            "jobs": sum(j.status == "running" for j in _jobs().list_jobs()),
            # Who opens a new session: the phone shows the button only when someone does.
            **({"launch": LAUNCH_HOST} if self.launcher is not None else {}),
        }

    # -- background jobs (Ctrl+B, or an agent's background=True command) ---------------------

    @staticmethod
    def _job(args: dict):
        job = _jobs().resolve(args.get("id", ""))
        if job is None:
            raise ValueError("That background task is gone.")
        return job

    def _job_tool(self, name: str, args: dict) -> dict:
        registry = _jobs()
        if name == "list_jobs":
            jobs = sorted(registry.list_jobs(), key=lambda j: (j.status != "running", -j.id))
            return {
                "jobs": [
                    {
                        "id": j.task_id,
                        "command": j.command[:400],
                        "status": j.status,
                        "exitCode": j.exit_code,
                        "runtime": round(j.runtime(), 1),
                        "byAgent": j.agent_launched,
                    }
                    for j in jobs
                ]
            }
        job = self._job(args)
        if name == "job_logs":
            output = job.output
            return {
                "id": job.task_id,
                "status": job.status,
                "output": output[-JOB_LOG_CHARS:],
                "truncated": len(output) > JOB_LOG_CHARS,
            }
        if name == "stop_job":
            return {"stopped": registry.terminate(job.id)}
        restarted = registry.restart(job.id)
        if restarted is None:
            raise ValueError("That task cannot be restarted from here.")
        return {"id": restarted.task_id}

    def _legacy_page(self, feed: Feed, offset: object) -> dict:
        """read_task without ``since``: the flat messages older app builds read."""
        messages = []
        for item in feed.items:
            kind = item.get("kind")
            if item.get("deleted"):
                continue
            if kind in ("user", "assistant") and item.get("text"):
                messages.append({"role": kind, "text": item["text"]})
            elif kind in ("notice", "error", "question") and item.get("text"):
                messages.append({"role": "notice", "text": item["text"]})
            elif kind == "tool":
                messages.append(
                    {
                        "role": "tool",
                        "label": item.get("label", ""),
                        "input": item.get("input", ""),
                        "output": item.get("output", ""),
                        "ok": item.get("ok"),
                    }
                )
        start = max(0, min(offset if isinstance(offset, int) else 0, len(messages)))
        page = messages[start : start + PAGE]
        end = start + len(page)
        return {"nextOffset": end if end < len(messages) else None, "messages": page}

    # -- other NovaCode sessions on this computer (see peers) ------------------------------

    async def _ask(self, peer: peers.Peer, name: str, args: dict, timeout: float = 15) -> dict:
        """Call a follower over loopback: the same JSON-RPC the phone speaks to this process."""
        if self._http is None:
            self._http = aiohttp.ClientSession()
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
        try:
            async with self._http.post(
                f"http://127.0.0.1:{peer.port}/mcp",
                json=body,
                headers={"Authorization": f"Bearer {peer.token}"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                reply = await response.json()
            result = reply["result"]
            value = json.loads(result["content"][0]["text"])
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, IndexError, TypeError):
            raise ValueError("That session has ended.") from None
        if result.get("isError"):
            raise ValueError(str(value))
        return value

    @staticmethod
    def _theirs(pid: int, items: object) -> list:
        """A follower's items with the image ids it handed out named for the phone."""
        shown = []
        for item in items if isinstance(items, list) else []:
            item = dict(item)  # noqa: PLW2901
            if isinstance(item.get("image"), str):
                item["image"] = peers.prefixed(pid, item["image"])
            if isinstance(item.get("images"), list):
                item["images"] = [
                    peers.prefixed(pid, i) if isinstance(i, str) else i for i in item["images"]
                ]
            shown.append(item)
        return shown

    async def _all_tasks(self) -> dict:
        """This process's sessions and every follower's, each follower's ids prefixed with its pid."""
        mine = self._tasks()
        tasks, live, taken = list(mine["tasks"]), mine["liveTaskId"], [self._group]
        launch = mine.get("launch")
        for peer in peers.followers():
            group = peers.label(peer.name, taken)
            taken.append(group)
            try:
                theirs = await self._ask(peer, "list_tasks", {}, timeout=3)
            except ValueError:
                continue  # it is closing: the next listing leaves it out
            own = next((t.get("group") for t in theirs.get("tasks", []) if t.get("main")), None)
            for task in theirs.get("tasks", []):
                tasks.append(
                    {
                        **task,
                        "id": peers.prefixed(peer.pid, task["id"]),
                        # Its own folder's name may be taken; another folder's is kept.
                        "group": group if task.get("group") in (None, own) else task["group"],
                    }
                )
            if live is None and theirs.get("liveTaskId"):
                live = peers.prefixed(peer.pid, theirs["liveTaskId"])
            if launch is None and theirs.get("launch"):
                launch = peers.prefixed(peer.pid, theirs["launch"])
        return {
            **mine,
            "tasks": tasks,
            "liveTaskId": live,
            **({"launch": launch} if launch else {}),
        }

    async def _attach(self, peer: peers.Peer, args: dict) -> dict:
        """Attachments arrive here before the phone says which session gets them: pass them on."""

        async def pass_on(data: bytes) -> str:
            encoded = base64.b64encode(data).decode()
            remote = None
            for start in range(0, max(len(encoded), 1), UPLOAD_CHUNK):
                piece = {"data": encoded[start : start + UPLOAD_CHUNK]}
                reply = await self._ask(
                    peer, "upload", {**piece, **({"id": remote} if remote else {})}
                )
                remote = reply["id"]
            return remote

        sent = dict(args)
        if isinstance(args.get("images"), list):
            sent["images"] = [await pass_on(self._take(upload)) for upload in args["images"]]
        if args.get("audio") is not None or args.get("audioData") is not None:
            # A follower may be an older Nova: an inline note goes over as an upload.
            sent.pop("audioData", None)
            sent["audio"] = await pass_on(self._audio_of(args))
        return sent

    async def _route(self, name: str, args: dict):
        """Answer for a follower's session by asking that follower; NotImplemented when it is ours."""
        if name == "list_tasks":
            return await self._all_tasks()
        key = ROUTE_KEY.get(name)
        pid, bare = peers.split(args.get(key)) if key else (None, "")
        if pid is None:
            return NotImplemented
        peer = next((p for p in peers.followers() if p.pid == pid), None)
        if peer is None:
            raise ValueError("That session has ended.")
        args = {**args, key: bare}
        if name == "send_message":
            args = await self._attach(peer, args)
        return self._named_for_phone(pid, name, await self._ask(peer, name, args), bare)

    def _named_for_phone(self, pid: int, name: str, value: dict, bare: str) -> dict:
        """A follower's answer with the ids it handed out (session, approvals, images) prefixed."""
        if name not in ("read_task", "send_message", "create_task") or not isinstance(value, dict):
            return value
        value = {**value, "taskId": peers.prefixed(pid, str(value.get("taskId", bare)))}
        if "items" in value:
            value["items"] = self._theirs(pid, value["items"])
        if "approvals" in value:
            value["approvals"] = [
                {**a, "id": peers.prefixed(pid, str(a.get("id")))} for a in value["approvals"]
            ]
        return value

    async def _tool(self, name: str, args: dict) -> dict:  # noqa: C901, PLR0911, PLR0912
        if self.role == peers.LEADER:
            routed = await self._route(name, args)
            if routed is not NotImplemented:
                return routed
        if name == "list_tasks":
            return self._tasks()
        if name == "list_commands":
            return {"commands": self._menu}
        if name == "read_usage":
            return await self._usage(args.get("taskId"))
        if name == "read_task":
            feed = self._feed_of(args.get("taskId"))
            body = {
                "taskId": feed.task_id,
                "title": feed.title,
                "state": "running" if feed.running else "idle",
                "startedAt": feed.started,
                "approvals": [
                    {"id": nonce, "text": text, "title": title, "kind": kind}
                    for nonce, (task, text, title, kind) in self._approvals.items()
                    if task == feed.task_id
                ],
            }
            since = args.get("since")
            if isinstance(since, int) and not isinstance(since, bool):
                items, rev, more = feed.page(since)
                return {**body, "items": items, "rev": rev, "more": more, "cleared": feed.cleared}
            return {**body, **self._legacy_page(feed, args.get("offset", 0))}
        if name == "read_item":
            feed = self._feed_of(args.get("taskId"))
            item = feed.find(str(args.get("id", "")))
            if item is None:
                raise ValueError("That item is gone.")
            return {"id": item["id"], "output": feed.full.get(item["id"], item.get("output", ""))}
        if name == "read_image":
            data = self._images.get(str(args.get("id", "")))
            if data is None:
                raise ValueError("That image is no longer kept.")
            encoded = base64.b64encode(data).decode()
            offset = args.get("offset", 0)
            offset = offset if isinstance(offset, int) and offset >= 0 else 0
            chunk = encoded[offset : offset + IMAGE_CHUNK]
            end = offset + len(chunk)
            return {
                "data": chunk,
                "next": end if end < len(encoded) else None,
                "mime": "image/jpeg",
            }
        if name == "upload":
            return self._upload(args)
        if name == "warm_voice":
            # The phone opened its microphone: load the speech model while it records.
            from novacode_cli.remote.voice_notes import warm_voice

            task = asyncio.get_running_loop().create_task(warm_voice())
            self._warming = task  # held so the task is not collected mid-load
            return {"ok": True}
        if name == "respond_approval":
            nonce, approve = args.get("id"), args.get("approve")
            if nonce not in self._approvals or not isinstance(approve, bool):
                raise ValueError("That approval is no longer pending.")
            task = self._approvals.pop(nonce)[0]  # answered once; the broker checks it again
            answer = self._target(self._feed_of(task))
            answer.text = f"{'approve' if approve else 'reject'} {nonce}"
            self._changed()
            self._enqueue(answer)
            return {"ok": True}
        if name == "send_message":
            return await self._send(args)
        if name in ("read_modes", "set_mode"):
            return await self._modes(name, args)
        if name in ("launch_options", "create_task", "close_task"):
            return await self._launch(name, args)
        if name in ("list_jobs", "job_logs", "stop_job", "restart_job"):
            return self._job_tool(name, args)
        raise ValueError(f"{name} is not available from NovaCode")

    def _tracker_of(self, feed: Feed):
        """*feed*'s own context counter: each TUI pane keeps one; the app holds the front pane's."""
        app = self.app
        pane = next((p for p in getattr(app, "_panes", ()) if p.sid == feed.sid), None)
        if pane is None and feed.sid != ROOT:
            return None
        if pane is None or pane is getattr(app, "_active_pane", None):
            return getattr(app, "token_tracker", None)
        return pane.state.get("token_tracker")

    async def _usage(self, task_id: object = None) -> dict:
        """What ``/usage`` shows, plus the context window of the session *task_id*."""
        from novacode_cli.commands.provider_usage import all_usage

        found = await asyncio.to_thread(all_usage)
        value: dict = {
            "plans": [
                {
                    "name": usage.name,
                    "windows": [
                        {"label": label, "used": used, "resetsAt": resets}
                        for label, used, resets in usage.windows
                    ],
                    "note": usage.note,
                    "lines": usage.lines,
                }
                for usage in found
            ]
        }
        try:
            feed = self._feed_of(task_id)
        except ValueError:  # closed since the phone asked: the plans still show
            return value
        tracker = self._tracker_of(feed)
        if tracker is not None and tracker.context_window_size:
            value["context"] = {
                "title": feed.title,
                "used": tracker.current_context,
                "window": tracker.context_window_size,
            }
        return value

    async def _launch(self, name: str, args: dict) -> dict:
        """Open and close sessions, where this process does that (``nova rc``)."""
        if self.launcher is None:
            raise ValueError("Run nova rc on the computer to open sessions from the phone.")
        if name == "launch_options":
            return {"folders": await self.launcher.folders()}
        if name == "close_task":
            feed = self._feed_of(args.get("taskId"))
            if feed.sid == ROOT:
                raise ValueError("The main session stays open while nova rc runs.")
            await self.launcher.close(feed.sid)
            return {"closed": True}
        title, folder = (
            args.get(key) if isinstance(args.get(key), str) else "" for key in ("title", "folder")
        )
        title = " ".join(title.split())[:80]
        sid = await self.launcher.create(title, folder, worktree=args.get("worktree") is True)
        return {"taskId": sid, "title": title}

    async def _modes(self, name: str, args: dict) -> dict:
        """The composer's modes (Plan, Lite, Code Mode …): what they are, or one changed."""
        sid = self._feed_of(args.get("taskId")).sid
        if self.app is None and self.launcher is not None:  # nova rc: no terminal, its workers
            if name == "set_mode":
                return {"modes": await self.launcher.set_mode(sid, args.get("id"), args.get("value"))}
            return {"modes": await self.launcher.modes(sid)}
        if self.app is None:
            raise ValueError("This NovaCode has no modes to switch from the phone.")
        from novacode_cli.tui import phone_modes

        if name == "set_mode":
            return {"modes": await phone_modes.change(self.app, sid, args.get("id"), args.get("value"))}
        return {"modes": await asyncio.to_thread(phone_modes.listing, self.app, sid)}

    def _enqueue(self, message: RemoteMessage) -> None:
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            raise ValueError("Nova's queue is full; try again shortly") from None

    def _upload(self, args: dict) -> dict:
        """Receive a photo or voice note in chunks small enough for one relay frame."""
        now = time.monotonic()
        for key in [k for k, u in self._uploads.items() if now - u["at"] > UPLOAD_TTL]:
            del self._uploads[key]
        chunk = args.get("data")
        if not isinstance(chunk, str) or len(chunk) > UPLOAD_CHUNK:
            raise ValueError("Send the file in pieces of at most 160,000 base64 characters.")
        try:
            data = base64.b64decode(chunk, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("That piece is not base64.") from None
        upload_id = args.get("id")
        if upload_id is None:
            if len(self._uploads) >= UPLOADS_KEPT:
                oldest = min(self._uploads, key=lambda k: self._uploads[k]["at"])
                del self._uploads[oldest]
            upload_id = secrets.token_hex(8)
            self._uploads[upload_id] = {"data": bytearray(), "at": now}
        upload = self._uploads.get(upload_id)
        if upload is None:
            raise ValueError("That upload expired; send it again.")
        if len(upload["data"]) + len(data) > UPLOAD_MAX:
            del self._uploads[upload_id]
            raise ValueError("Files sent from the phone can be at most 8 MB.")
        upload["data"] += data
        upload["at"] = now
        return {"id": upload_id, "size": len(upload["data"])}

    def _audio_of(self, args: dict) -> bytes:
        """A voice note sent inline (`audioData`, base64: one round trip fewer) or uploaded."""
        data = args.get("audioData")
        if not isinstance(data, str):
            return self._take(args.get("audio"))
        try:
            return base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("The voice note arrived damaged; record it again.") from None

    def _take(self, upload_id: object) -> bytes:
        upload = self._uploads.pop(upload_id, None) if isinstance(upload_id, str) else None
        if upload is None:
            raise ValueError("That attachment expired; attach it again.")
        return bytes(upload["data"])

    async def _send(self, args: dict) -> dict:
        """A send, once per `clientId`: a phone that timed out and tries again is not sent twice."""
        cid = args.get("clientId")
        if not isinstance(cid, str) or not 0 < len(cid) <= SENT_ID_MAX:
            return await self._send_once(args)
        if cid in self._sent:
            return {
                "taskId": args.get("taskId"),
                "started": False,
                "steered": False,
                "duplicate": True,
            }
        self._sent[cid] = None
        while len(self._sent) > SENT_KEPT:
            self._sent.popitem(last=False)
        try:
            return await self._send_once(args)
        except BaseException:
            self._sent.pop(cid, None)  # it did not go through: a retry is a real one
            raise

    async def _send_once(self, args: dict) -> dict:
        from novacode_cli.remote.images import decode_image

        feed = self._feed_of(args.get("taskId"))
        text = args.get("text") if isinstance(args.get("text"), str) else ""
        text = text.strip()[:TEXT]
        images = args.get("images") if isinstance(args.get("images"), list) else []
        if len(images) > 4:
            raise ValueError("Send at most four images at a time.")
        decoded = []
        shown = []
        for upload_id in images:
            data = self._take(upload_id)
            try:
                decoded.append(await asyncio.to_thread(decode_image, data))
            except ValueError as exc:
                raise ValueError(f"Image not sent to Nova: {exc}") from None
            image_id = secrets.token_hex(8)
            self._images[image_id] = data
            shown.append(image_id)
        voice = args.get("audio") is not None or args.get("audioData") is not None
        if voice:
            from novacode_cli.remote.voice_notes import (
                VoiceNotesUnavailable,
                VoiceNoteTooLong,
                transcribe_voice_note,
            )

            audio = self._audio_of(args)
            try:
                spoken = (await transcribe_voice_note(audio)).strip()
            except (VoiceNotesUnavailable, VoiceNoteTooLong) as exc:
                raise ValueError(str(exc)) from None
            except Exception:  # noqa: BLE001 - decoding or the speech model failed
                raise ValueError("Could not transcribe that voice note.") from None
            if not spoken:
                raise ValueError("No speech was found in that voice note.")
            text = f"{text}\n\n{spoken}".strip() if text else spoken
        if not text and not decoded:
            raise ValueError("text is required")
        was_running = feed.running
        # /clear starts the chat over on the phone too (mid-turn it would only steer the turn).
        clearing = not was_running and not decoded and text.lower() == "/clear"
        if clearing:
            feed.clear()
        if not was_running:
            feed.begin_turn()
        if not clearing:
            feed.add("user", text=text, images=shown, voice=voice)
        message = self._target(feed)
        message.text = text
        message.user_name = "Phone"
        message.images = decoded
        try:
            self._enqueue(message)
        except ValueError:
            if not was_running:
                feed.end_turn()
            raise
        return {
            "taskId": feed.task_id,
            "started": not was_running,
            "steered": was_running,
            "text": text,
        }

    async def call(self, call: dict) -> dict:
        """One JSON-RPC call from an authenticated phone, on either transport."""
        cid = call.get("id")
        if call.get("method") == "initialize":
            result = {
                "serverInfo": {"name": "novacode-cli"},
                "capabilities": {
                    "tools": {},
                    "novaconnect": 2,
                    "push": self.relay is not None,
                    "jobs": True,
                    "inlineAudio": True,
                },
            }
            return {"jsonrpc": "2.0", "id": cid, "result": result}
        if call.get("method") != "tools/call" or not isinstance(call.get("params"), dict):
            return {
                "jsonrpc": "2.0",
                "id": cid,
                "error": {"code": -32601, "message": "unknown method"},
            }
        params = call["params"]
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            value, error = await self._tool(str(params.get("name", "")), args), False
        except ValueError as exc:
            value, error = str(exc), True
        content = [{"type": "text", "text": json.dumps(value)}]
        return {"jsonrpc": "2.0", "id": cid, "result": {"content": content, "isError": error}}

    async def _rpc(self, request: web.Request) -> web.Response:
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
        token = self._peer_token or self._config.token  # a follower answers only its leader
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            call = await request.json()
            if not isinstance(call, dict):
                raise ValueError
        except ValueError:
            return web.json_response(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}},
                status=400,
            )
        return web.json_response(await self.call(call))

    async def _page(self, _request: web.Request) -> web.Response:
        return web.FileResponse(APP_FILE, headers={"Cache-Control": "no-store"})

    # -- lifecycle ------------------------------------------------------------------------

    async def run(self) -> None:
        if self.relay is not None:
            if await asyncio.to_thread(peers.claim, self._group) == peers.FOLLOWER:
                return await self._run_follower()
            self.role = peers.LEADER
            try:
                return await self._run_relay()
            finally:
                peers.release()
        try:
            app = web.Application(client_max_size=UPLOAD_CHUNK + 64_000)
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

    async def _run_relay(self) -> None:
        relay = self.relay
        task = asyncio.create_task(relay.run())
        ready = asyncio.ensure_future(relay.ready.wait())
        watch = asyncio.create_task(self._watch_followers())
        self._connected = True  # the session stays shared while the relay reconnects
        try:
            await asyncio.wait({task, ready}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            if not relay.connected:
                self._last_error = relay.error or f"Could not reach the relay at {relay.relay}."
                return
            self._ready.set()
            await task
            self._last_error = relay.error
        finally:
            ready.cancel()
            task.cancel()
            watch.cancel()
            await asyncio.gather(task, ready, watch, return_exceptions=True)
            await relay.close()
            self._ready.set()
            await self.stop()

    async def _watch_followers(self) -> None:
        """Only this process is on the relay, so a follower cannot tell the phone its session
        changed (the app polls slowly and waits to be told): look, and tell it."""
        seen: dict[int, tuple] = {}
        while True:
            await asyncio.sleep(PEER_WATCH)
            now: dict[int, tuple] = {}
            for peer in await asyncio.to_thread(peers.followers):
                try:
                    listing = await self._ask(peer, "list_tasks", {}, timeout=PEER_WATCH)
                except ValueError:
                    continue  # closing: its absence is the change
                now[peer.pid] = tuple(
                    (t.get("id"), t.get("rev"), t.get("state"), t.get("approvals"))
                    for t in listing.get("tasks", [])
                )
            if now != seen:
                seen = now
                self._changed()

    async def _run_follower(self) -> None:
        """Another NovaCode holds the relay: answer it over loopback until it goes away.

        When it does, this returns and the bridge watchdog starts the bridge again, which
        then finds no leader and becomes one.
        """
        self.role = peers.FOLLOWER
        self._peer_token = secrets.token_urlsafe(32)
        try:
            app = web.Application(client_max_size=UPLOAD_CHUNK + 64_000)
            app.router.add_post("/mcp", self._rpc)
            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            site = web.TCPSite(self._runner, "127.0.0.1", 0)
            await site.start()
            # ponytail: aiohttp has no public accessor for the port it picked.
            port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
            peer = peers.me(self._group, peers.FOLLOWER, port=port, token=self._peer_token)
            await asyncio.to_thread(peers.register, peer)
            self._connected = True
            self._ready.set()
            while await asyncio.to_thread(peers.leader_alive):
                await asyncio.sleep(FOLLOW_CHECK)
            self._last_error = "The NovaCode session that held the phone connection ended."
        except OSError as exc:
            self._last_error = f"Could not share this session with the phone: {exc.strerror or exc}"
        finally:
            peers.release()
            self._ready.set()
            await self.stop()

    async def stop(self) -> None:
        self._connected = False
        if self._http is not None:
            await self._http.close()
            self._http = None
        if self._push is not None:
            self._push.cancel()
            self._push = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
