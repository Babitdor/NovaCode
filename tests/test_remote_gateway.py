"""``nova --gateway`` starts saved bridges, routes cron output to chat, and never auto-approves."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from novacode_cli.remote import gateway, gateway_service, processor
from novacode_cli.remote.bridge import RemotePlatform
from novacode_cli.remote.scheduler import CronScheduler

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


@pytest.fixture(autouse=True)
def gateway_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the running-gateway record out of the real home folder."""
    record = tmp_path / "gateway.json"
    monkeypatch.setattr(gateway_service, "pid_path", lambda: record)
    return record


class FakeManager:
    def __init__(self) -> None:
        self.running: list[str] = []
        self.sent: list[str] = []
        self.start_telegram = AsyncMock(side_effect=self._start("telegram"))
        self.start_discord = AsyncMock(side_effect=self._start("discord"))

    def _start(self, name: str) -> Callable[..., Awaitable[tuple[bool, str]]]:
        async def start(*_args: object, **_kwargs: object) -> tuple[bool, str]:
            self.running.append(name)
            return True, ""

        return start

    def bridges(self, platform: object = None) -> list[str]:
        value = getattr(platform, "value", None)
        return [b for b in self.running if value in (None, b)]

    async def stream_targets(self, *, sid: str = "root") -> list[SimpleNamespace]:  # noqa: ARG002
        def chat(name: str) -> SimpleNamespace:
            async def reply(text: str) -> None:
                self.sent.append(f"{name}: {text}" if len(self.running) > 1 else text)

            return SimpleNamespace(platform=RemotePlatform(name), chat_id=7, reply_fn=reply)

        return [chat(name) for name in self.running]


async def test_starts_only_saved_bridges(monkeypatch: pytest.MonkeyPatch) -> None:
    from novacode_cli.remote import config

    monkeypatch.setattr(
        config, "async_get_telegram_config", AsyncMock(return_value={"token": "t", "chat_id": "7"})
    )
    monkeypatch.setattr(config, "async_get_discord_config", AsyncMock(return_value=None))
    monkeypatch.setattr(config, "async_load_remote_config", AsyncMock(return_value={}))
    manager = FakeManager()

    assert await gateway.start_saved_bridges(manager) == ["telegram: connected"]
    assert await gateway.start_saved_bridges(manager) == []  # already running: not restarted
    manager.start_discord.assert_not_awaited()


async def test_cron_answer_reaches_chat() -> None:
    queue: asyncio.Queue = asyncio.Queue()
    scheduler = CronScheduler(queue)
    manager = FakeManager()
    manager.running.append("telegram")
    scheduler.reply_fn = gateway.broadcast_reply(manager)

    await scheduler.fire_now("summarise the repo")
    await (await queue.get()).reply_fn("summary")

    assert manager.sent == ["summary"]


async def test_cron_reply_is_noop_by_default() -> None:
    queue: asyncio.Queue = asyncio.Queue()
    await CronScheduler(queue).fire_now("x")
    assert await (await queue.get()).reply_fn("ignored") is None


async def test_gateway_forces_auto_approve_off(monkeypatch: pytest.MonkeyPatch) -> None:
    run = AsyncMock()
    monkeypatch.setattr(processor, "remote_message_processor", run)
    monkeypatch.setattr(gateway, "start_saved_bridges", AsyncMock(return_value=[]))
    monkeypatch.setattr(gateway, "start_webhooks", AsyncMock(return_value=None))
    manager = FakeManager()
    session = SimpleNamespace(
        thread_id="fresh",
        auto_approve=True,
        _remote_bridge_manager=manager,
        _remote_message_queue=asyncio.Queue(),
        _cron_scheduler=None,
    )

    code = await gateway.run_gateway(
        agent=object(),
        assistant_id="nova",
        session_state=session,
        backend=None,
        token_tracker=None,
        console=SimpleNamespace(print=lambda *_a, **_k: None),
    )

    assert code == 0
    assert session.auto_approve is False
    assert run.await_args.kwargs["execute_fn"] is not None
    assert session.thread_id == gateway.gateway_thread_id(Path.cwd())  # resumes after restart


def test_thread_id_is_stable_per_folder(tmp_path: Path) -> None:
    assert gateway.gateway_thread_id(tmp_path) == gateway.gateway_thread_id(tmp_path)
    assert gateway.gateway_thread_id(tmp_path) != gateway.gateway_thread_id(tmp_path / "x")


async def test_webhooks_stay_closed_until_a_source_is_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from novacode_cli.memory import store

    empty = SimpleNamespace(asearch=AsyncMock(return_value=[]))
    monkeypatch.setattr(store, "get_durable_store", lambda: empty)
    session = SimpleNamespace()

    assert await gateway.start_webhooks(session, AsyncMock()) is None
    assert not hasattr(session, "_webhook_server")


def chat_message(
    platform: str, chat_id: object, text: str, topic: object = None
) -> SimpleNamespace:
    async def reply(_text: str) -> None:
        pass

    return SimpleNamespace(
        platform=RemotePlatform(platform),
        chat_id=chat_id,
        thread_id=topic,
        user_name="someone",
        text=text,
        images=[],
        reply_fn=reply,
    )


def test_each_chat_and_topic_is_its_own_conversation(tmp_path: Path) -> None:
    def thread(*args: object) -> str:
        return gateway.gateway_thread_id(tmp_path, gateway.chat_key(chat_message(*args)))

    assert thread("telegram", 7, "a") == thread("telegram", 7, "b")
    assert (
        len(
            {
                thread("telegram", 7, "a"),
                thread("telegram", 8, "a"),
                thread("telegram", 7, "a", 42),
                thread("discord", 7, "a"),
                thread("cron", "job1", "a"),
                gateway.gateway_thread_id(tmp_path),
            }
        )
        == 6
    )


async def test_another_chat_waits_instead_of_steering(monkeypatch: pytest.MonkeyPatch) -> None:
    """While one chat's turn runs, a message from another chat is its own next turn."""
    monkeypatch.setattr(processor, "_debug_log", AsyncMock())
    session = SimpleNamespace(thread_id="none", session_id="s", steering_instructions=[])
    agent = SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(values={})))
    ran: list[tuple[str, str]] = []
    release = asyncio.Event()

    async def execute(text: str, *_args: object, **_kwargs: object) -> None:
        ran.append((text, session.thread_id))
        if text == "first":
            await release.wait()

    queue: asyncio.Queue = asyncio.Queue()
    task = asyncio.create_task(
        processor.remote_message_processor(
            queue,
            agent,
            "nova",
            session,
            SimpleNamespace(print=lambda *_a, **_k: None),
            None,
            None,
            None,
            set(),
            execute_fn=execute,
            thread_for=gateway.chat_key,
        )
    )
    try:
        await queue.put(chat_message("telegram", 1, "first"))
        while not ran:
            await asyncio.sleep(0.01)
        await queue.put(chat_message("telegram", 2, "second"))
        await asyncio.sleep(0.1)
        assert session.steering_instructions == []  # not injected into chat 1's turn
        release.set()
        while len(ran) < 2:
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert ran == [("first", "telegram:1"), ("second", "telegram:2")]


async def test_a_job_answers_only_where_it_was_told() -> None:
    manager = FakeManager()
    manager.running += ["telegram", "discord"]
    deliver = gateway.broadcast_reply(manager)

    await deliver("to one", "discord:7")
    await deliver("to none", "none")
    await deliver("to all")

    assert manager.sent == ["discord: to one", "telegram: to all", "discord: to all"]


async def test_scheduled_runs_may_stay_quiet() -> None:
    from datetime import datetime

    queue: asyncio.Queue = asyncio.Queue()
    scheduler = CronScheduler(queue)
    targets: list[str] = []

    async def reply(_text: str, target: str = "all") -> None:
        targets.append(target)

    scheduler.reply_fn = reply
    await scheduler.add_job("* * * * *", "check the inbox", deliver="telegram:7")
    await scheduler._tick(datetime(2026, 1, 1, 9, 0))  # noqa: DTZ001
    message = await queue.get()
    await message.reply_fn("news")

    assert processor.QUIET_REPLY in message.text
    assert targets == ["telegram:7"]
    assert processor.is_quiet(" **NO_REPLY** ") and not processor.is_quiet("NO_REPLY, but…")
    with pytest.raises(ValueError, match="deliver"):
        await scheduler.add_job("* * * * *", "x", deliver="somewhere")


async def test_a_second_gateway_is_refused(gateway_record: Path) -> None:
    import os

    import psutil

    gateway_record.write_text(
        f'{{"pid": {os.getppid()}, "created": {psutil.Process(os.getppid()).create_time()}, '
        '"cwd": "elsewhere"}',
        encoding="utf-8",
    )
    printed: list[str] = []

    code = await gateway.run_gateway(
        agent=object(),
        assistant_id="nova",
        session_state=SimpleNamespace(),
        backend=None,
        token_tracker=None,
        console=SimpleNamespace(print=lambda text, **_k: printed.append(text)),
    )

    assert code == 1
    assert "already running" in printed[0]
    assert gateway_record.exists()  # the other gateway's record is left alone


def test_a_stale_record_is_ignored(gateway_record: Path) -> None:
    gateway_record.write_text('{"pid": 999999999, "created": 0}', encoding="utf-8")
    assert gateway_service.running() is None
    assert gateway_service.claim(Path.cwd()) is None
    gateway_service.release()
    assert not gateway_record.exists()


@pytest.mark.parametrize("system", ["win32", "linux", "darwin"])
def test_service_files_start_the_gateway_in_the_folder(system: str, tmp_path: Path) -> None:
    command = ["/opt/nova bin/nova", "--gateway"]
    files = gateway_service.service_files(system, tmp_path / "proj", command, tmp_path)
    text = "\n".join(files.values())

    assert str(tmp_path / "proj") in text
    assert "--gateway" in text
    assert str(tmp_path / ".nova" / "gateway.log") in text
    install = gateway_service.service_commands(system, "install", files)
    assert install and all(isinstance(arg, str) for cmd in install for arg in cmd)
    assert gateway_service.service_commands(system, "uninstall", files)
