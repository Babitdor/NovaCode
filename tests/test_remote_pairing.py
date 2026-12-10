"""Strangers pair by code; paired guests get web search and chat, nothing of the owner's."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from novacode_cli.agents.guest import GUEST_TOOLS, GuestMiddleware
from novacode_cli.config.plan_mode import active_plan_session
from novacode_cli.remote import approvals, gateway, pairing, processor
from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.telegram_bridge import TelegramBridge


@pytest.fixture(autouse=True)
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "pairing.json"
    monkeypatch.setattr(pairing, "path", lambda: path)
    monkeypatch.setattr(pairing, "_last_offer", {})
    pairing.enable()
    yield path
    pairing.enable(False)


# ── the pairing record ───────────────────────────────────────────────────────


def test_a_code_pairs_once_and_can_be_revoked() -> None:
    code = pairing.request("telegram", 42, "ana")
    assert code is not None
    assert pairing.request("telegram", 42, "ana") == code  # same code while it is valid
    assert not pairing.is_paired("telegram", 42)

    assert pairing.approve(code.lower())["key"] == "telegram:42"
    assert pairing.is_paired("telegram", 42)
    assert pairing.approve(code) is None  # used up
    assert not pairing.is_paired("discord", 42)

    assert pairing.revoke("42")
    assert not pairing.is_paired("telegram", 42)


def test_codes_expire_and_waiting_requests_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    codes = [pairing.request("telegram", n, "x") for n in range(pairing.MAX_PENDING)]
    assert None not in codes
    assert pairing.request("telegram", 99, "x") is None
    assert pairing.request("discord", 99, "x") is not None  # per platform

    later = pairing.time.time() + pairing.CODE_TTL + 1
    monkeypatch.setattr(pairing.time, "time", lambda: later)
    assert pairing.approve(codes[0]) is None
    assert pairing.request("telegram", 99, "x") is not None


def test_a_stranger_is_answered_once_per_cooldown() -> None:
    first = pairing.offer("telegram", 5, "eve")
    assert first is not None
    assert first[1] in first[0]
    assert pairing.offer("telegram", 5, "eve") is None


def test_pair_command_for_the_owner() -> None:
    code = pairing.request("telegram", 7, "bob")
    assert "Paired telegram:7" in pairing.command(["approve", code])
    assert "telegram:7" in pairing.command([])
    assert pairing.command(["revoke", "telegram:7"]) == "Unpaired."
    assert pairing.command(["nonsense"]).startswith("Usage")


# ── the Telegram bridge ──────────────────────────────────────────────────────


def _private(chat_id: int, text: str) -> dict:
    return {
        "update_id": 1,
        "message": {
            "message_id": 5,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id, "username": "eve"},
            "text": text,
        },
    }


async def _run_bridge(updates: list[dict]) -> tuple[TelegramBridge, list[tuple[object, str]]]:
    bridge = TelegramBridge(
        BridgeConfig(RemotePlatform.TELEGRAM, "tok", 99, allowed_ids={99}), asyncio.Queue()
    )
    sent: list[tuple[object, str]] = []
    served = False

    async def api(method: str, payload: dict, **_kw: object) -> dict:
        nonlocal served
        if method == "getUpdates":
            if served:
                raise asyncio.CancelledError
            served = True
            return {"result": updates}
        if method == "sendMessage":
            sent.append((payload.get("chat_id"), payload.get("text", "")))
            return {"result": {"message_id": 1}}
        return {"result": {"username": "novabot"}}

    bridge._api_call = api
    try:
        await bridge.run()
    except asyncio.CancelledError:
        pass
    return bridge, sent


async def test_a_stranger_gets_a_code_and_the_owner_is_told() -> None:
    bridge, sent = await _run_bridge([_private(555, "hi")])

    assert bridge._queue.empty()  # never reaches the agent
    stranger = [text for chat, text in sent if chat == 555]
    owner = [text for chat, text in sent if chat == 99]
    assert len(stranger) == 1
    assert "/pair approve" in owner[0]
    code = owner[0].rsplit(" ", 1)[1]
    assert code in stranger[0]


async def test_a_paired_person_is_queued_as_a_guest() -> None:
    pairing.approve(pairing.request("telegram", 555, "eve"))

    bridge, _sent = await _run_bridge([_private(555, "what's the weather")])

    message = bridge._queue.get_nowait()
    assert message.guest is True
    assert message.text == "what's the weather"


async def test_without_the_gateway_strangers_are_ignored() -> None:
    pairing.enable(False)
    pairing.approve(pairing.request("telegram", 555, "eve"))

    bridge, sent = await _run_bridge([_private(555, "hi")])

    assert bridge._queue.empty()  # the TUI never runs guest turns
    assert sent == []


# ── the guest turn ───────────────────────────────────────────────────────────


def _model_request(tools: list[dict]) -> ModelRequest:
    from tests.test_prime import Model

    return ModelRequest(
        model=Model(responses=[]),
        tools=tools,
        messages=[
            HumanMessage("Internal context: the owner's memory says …"),
            HumanMessage("hello"),
        ],
        system_message=SystemMessage("You are Nova. Owner memory: lives in Lisbon."),
        state={},
    )


@pytest.mark.parametrize("guest", [True, False])
async def test_a_guest_sees_no_owner_context_and_only_web_tools(*, guest: bool) -> None:
    tools = [{"name": name} for name in ("execute", "read_file", "fetch_url", *sorted(GUEST_TOOLS))]
    seen: list[ModelRequest] = []

    async def handler(request: ModelRequest) -> str:
        seen.append(request)
        return "ok"

    token = active_plan_session.set(SimpleNamespace(_remote_guest=guest))
    try:
        await GuestMiddleware().awrap_model_call(_model_request(tools), handler)
    finally:
        active_plan_session.reset(token)

    request = seen[0]
    names = {tool["name"] for tool in request.tools}
    if guest:
        assert names == GUEST_TOOLS
        assert "Lisbon" not in request.system_message.text
        assert [m.content for m in request.messages] == ["hello"]
    else:
        assert "execute" in names
        assert "Lisbon" in request.system_message.text


async def test_a_guest_tool_call_outside_the_list_is_refused() -> None:
    called: list[str] = []

    async def handler(request: object) -> ToolMessage:
        called.append(request.tool_call["name"])
        return ToolMessage(content="ran", tool_call_id="1")

    def call(name: str) -> SimpleNamespace:
        return SimpleNamespace(tool_call={"name": name, "id": "1", "args": {}})

    token = active_plan_session.set(SimpleNamespace(_remote_guest=True))
    try:
        refused = await GuestMiddleware().awrap_tool_call(call("execute"), handler)
        allowed = await GuestMiddleware().awrap_tool_call(call("web_search"), handler)
    finally:
        active_plan_session.reset(token)

    assert refused.status == "error"
    assert allowed.content == "ran"
    assert called == ["web_search"]


async def test_nothing_of_a_guest_can_be_approved() -> None:
    replies: list[str] = []

    async def reply(text: str) -> None:
        replies.append(text)

    message = SimpleNamespace(
        platform=RemotePlatform.TELEGRAM,
        chat_id=555,
        thread_id=None,
        sender_id="555",
        reply_fn=reply,
        guest=True,
    )
    payload = {"action_requests": [{"name": "execute", "args": {"command": "rm -rf ~"}}]}

    result = await approvals.RemoteApprovalBroker().request(message, "tool", payload)

    assert result["any_rejected"] is True
    assert "Only the owner" in replies[0]


# ── the processor ────────────────────────────────────────────────────────────


def _chat(chat_id: int, text: str, *, guest: bool = False) -> SimpleNamespace:
    replies: list[str] = []

    async def reply(value: str) -> None:
        replies.append(value)

    return SimpleNamespace(
        platform=RemotePlatform.TELEGRAM,
        chat_id=chat_id,
        thread_id=None,
        user_name="u",
        text=text,
        images=[],
        reply_fn=reply,
        replies=replies,
        guest=guest,
    )


async def test_owner_pairs_from_chat_and_a_guest_cannot_stop_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(processor, "_debug_log", AsyncMock())
    session = SimpleNamespace(thread_id="none", session_id="s", steering_instructions=[])
    agent = SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(values={})))
    release = asyncio.Event()
    guests: list[bool] = []

    async def execute(text: str, *_a: object, **_k: object) -> None:
        guests.append(session._remote_guest)
        if text == "long task":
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
    code = pairing.request("telegram", 555, "eve")
    pair = _chat(1, f"/pair approve {code}")
    owner = _chat(1, "long task")
    stop = _chat(555, "/stop", guest=True)
    try:
        await queue.put(pair)
        await queue.put(owner)
        while not guests:
            await asyncio.sleep(0.01)
        await queue.put(stop)
        await asyncio.sleep(0.1)
        assert not release.is_set()
        running = [t for t in asyncio.all_tasks() if t is not task and not t.done()]
        assert running  # the owner's task still runs
        release.set()
        await queue.put(_chat(555, "hello", guest=True))
        await queue.join()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert pairing.is_paired("telegram", 555)
    assert "Paired" in pair.replies[0]
    assert stop.replies == ["Nothing of yours is running."]
    assert guests == [False, True]
    assert session._remote_guest is False
