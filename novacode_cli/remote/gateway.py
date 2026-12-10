"""``nova --gateway``: keep the remote bridges and cron answering with no window open.

The TUI is normally the only consumer of the remote queue, so closing it
silences Telegram, Discord, webhooks and cron. The gateway runs the console
processor (:func:`~novacode_cli.remote.processor.remote_message_processor`)
on the same queue instead, until the process is stopped.

Each chat (and each forum topic or thread), each cron job and the webhooks
get a conversation of their own, so one chat never sees another's history.
The thread ids are stable per folder, so a restart resumes them. A cron job
answers where its ``deliver`` target says; webhooks answer every chat.

Every approval goes to the chat that asked (``RemoteApprovalBroker``).
Auto-approve is forced off: an always-on agent reachable from chat must never
act without a human yes. Cron runs have no chat owner, so their approvals are
rejected by the broker; they can still read, answer and report.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)


async def start_saved_bridges(manager: Any) -> list[str]:
    """Start Telegram, Discord, Slack and email from saved credentials unless already running."""
    from novacode_cli.remote.bridge import RemotePlatform
    from novacode_cli.remote.config import (
        async_get_discord_config,
        async_get_telegram_config,
        async_load_remote_config,
    )

    notes: list[str] = []
    telegram = await async_get_telegram_config()
    if telegram and telegram.get("chat_id") and not manager.bridges(RemotePlatform.TELEGRAM):
        ok, err = await manager.start_telegram(telegram["token"], telegram["chat_id"])
        notes.append("telegram: connected" if ok else f"telegram: {err}")
    discord = await async_get_discord_config()
    if discord and discord.get("channel_id") and not manager.bridges(RemotePlatform.DISCORD):
        ok, err = await manager.start_discord(
            discord["token"], discord["channel_id"], ping=discord.get("ping", True)
        )
        notes.append("discord: connected" if ok else f"discord: {err}")
    slack = (await async_load_remote_config()).get("slack")
    if (
        isinstance(slack, dict)
        and slack.get("token")
        and slack.get("app_token")
        and slack.get("channel_id")
        and not manager.bridges(RemotePlatform.SLACK)
    ):
        ok, err = await manager.start_slack(slack["token"], slack["app_token"], slack["channel_id"])
        notes.append("slack: connected" if ok else f"slack: {err}")
    mail = (await async_load_remote_config()).get("email")
    if isinstance(mail, dict) and mail.get("password") and not manager.bridges(RemotePlatform.EMAIL):
        ok, err = await manager.start_email(mail)
        notes.append("email: connected" if ok else f"email: {err}")
    return notes


def broadcast_reply(manager: Any) -> Callable[..., Awaitable[None]]:
    """A reply sink for sources with no chat of their own (cron, webhooks).

    ``target`` is ``"all"`` connected chats, ``"none"``, or one chat as
    ``"<platform>:<chat id>"``.
    """

    async def _reply(text: str, target: str = "all") -> None:
        if target == "none":
            return
        for chat in await manager.stream_targets(sid="cron"):
            if target != "all" and target != f"{chat.platform.value}:{chat.chat_id}":
                continue
            with contextlib.suppress(Exception):
                await chat.reply_fn(text)

    return _reply


def gateway_thread_id(cwd: Path, chat: str = "") -> str:
    """A stable thread id for one chat's gateway conversation in this folder."""
    key = str(cwd.resolve()) + ("\0" + chat if chat else "")
    return "gateway-" + hashlib.sha256(key.encode()).hexdigest()[:16]


def chat_key(message: Any) -> str:
    """Which conversation a message belongs to: platform, chat and topic."""
    key = f"{message.platform.value}:{message.chat_id}"
    topic = getattr(message, "thread_id", None)
    return f"{key}:{topic}" if topic is not None else key


async def start_webhooks(session_state: Any, reply: Callable[[str], Awaitable[None]]) -> str | None:
    """Start the loopback webhook server, but only once a source has been registered."""
    from novacode_cli.commands.webhook_handler import _get_server
    from novacode_cli.hermes import config
    from novacode_cli.memory.store import get_durable_store

    store = get_durable_store()
    if not await store.asearch(config.WEBHOOK_CONFIG_NS, limit=1):
        return None
    server = _get_server(session_state)
    server.reply_fn = reply
    try:
        await server.start()
    except OSError as exc:  # e.g. a TUI session already holds the port
        return f"webhooks: {exc}"
    return f"webhooks: listening on {server.url}"


async def run_gateway(
    *,
    agent: Any,
    assistant_id: str,
    session_state: Any,
    backend: Any,
    token_tracker: Any,
    console: Any,
) -> int:
    """Connect saved bridges, route cron output to chat, and process the queue forever."""
    from novacode_cli.input_utils import ImageTracker
    from novacode_cli.remote import gateway_service
    from novacode_cli.remote.processor import remote_message_processor
    from novacode_cli.ui.execution import execute_task

    cwd = Path.cwd()
    other = gateway_service.claim(cwd)
    if other is not None:
        console.print(
            f"  A gateway is already running (pid {other['pid']}) in {other.get('cwd')}. "
            "Two would compete for the same chats; stop it first: nova gateway stop",
            markup=False,
        )
        return 1
    # A service writes stdout to a log file; flush each line so `nova gateway logs` is current.
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(line_buffering=True)
    try:
        return await _serve(
            agent=agent,
            assistant_id=assistant_id,
            session_state=session_state,
            backend=backend,
            token_tracker=token_tracker,
            console=console,
            cwd=cwd,
            processor=remote_message_processor,
            execute_fn=execute_task,
            image_tracker=ImageTracker(),
        )
    finally:
        gateway_service.release()


async def _serve(
    *,
    agent: Any,
    assistant_id: str,
    session_state: Any,
    backend: Any,
    token_tracker: Any,
    console: Any,
    cwd: Path,
    processor: Any,
    execute_fn: Any,
    image_tracker: Any,
) -> int:
    session_state.auto_approve = False
    from novacode_cli.remote import pairing

    pairing.enable()  # private messages from strangers get a pairing code
    manager = session_state._remote_bridge_manager
    for note in await start_saved_bridges(manager):
        console.print(f"  {note}", markup=False)
    if not manager.bridges():
        console.print(
            "  No bridge is connected. Start one once with /remote start telegram|discord; "
            "the gateway reuses the saved credentials.",
            markup=False,
        )
    reply = broadcast_reply(manager)
    scheduler = getattr(session_state, "_cron_scheduler", None)
    if scheduler is not None:
        scheduler.reply_fn = reply
    note = await start_webhooks(session_state, reply)
    if note:
        console.print(f"  {note}", markup=False)
    # One conversation per chat; stable ids let a restart resume them (SQLite checkpointer).
    session_state.thread_id = gateway_thread_id(cwd)

    await processor(
        session_state._remote_message_queue,
        agent,
        assistant_id,
        session_state,
        console,
        token_tracker,
        backend,
        image_tracker,
        set(),
        execute_fn=execute_fn,
        thread_for=lambda message: gateway_thread_id(cwd, chat_key(message)),
    )
    return 0
