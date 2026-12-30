"""``--mode pipe --no-tools`` streams a model with no agent behind it."""

import asyncio
import json

from langchain_core.messages import AIMessageChunk

from novacode_cli.cli_args import parse_args
from novacode_cli.headless import complete


class FakeModel:
    def __init__(self):
        self.calls = []

    async def astream(self, messages):
        self.calls.append(messages)
        if messages[-1].content == "fail":
            raise RuntimeError("no quota")
        yield AIMessageChunk(content="", additional_kwargs={"reasoning_content": "hmm"})
        yield AIMessageChunk(content=[{"type": "text", "text": "ok"}])


def drive(*frames):
    model, events = FakeModel(), []
    lines = iter([(json.dumps(f) + "\n").encode() for f in frames])
    asyncio.run(complete.serve(model, lambda t, **f: events.append({"type": t, **f}), lambda _: next(lines, b"")))
    return model, events


def test_streams_a_reply_with_system_prompt_and_image():
    model, events = drive(
        {"type": "prompt", "id": "a", "system": "be brief", "content": "look",
         "images": [{"base64_data": "AAAA", "format": "jpg"}]},
    )
    assert [e["type"] for e in events] == ["started", "reasoning_delta", "text_delta", "done"]
    assert events[-1]["ok"] and events[2]["content"] == "ok"
    system, human = model.calls[0]
    assert system.content == "be brief"
    assert human.content[1]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"


def test_history_keeps_text_only_and_errors_do_not_end_the_session():
    session = complete.Completion(FakeModel(), lambda *a, **k: None)

    async def scenario():
        await session.turn({"id": "1", "content": "one", "images": [{"base64_data": "AAAA", "format": "png"}]})
        await session.turn({"id": "2", "content": "fail"})
        for i in range(10):
            await session.turn({"id": str(i), "content": "more"})

    asyncio.run(scenario())
    assert len(session.history) == 2 * complete.HISTORY_TURNS
    assert all(isinstance(m.content, str) and m.content != "fail" for m in session.history)


def test_refuses_anything_that_would_need_tools():
    model, events = drive({"type": "approval", "decision": "approve"}, {"type": "command", "content": "/x"})
    assert [e["type"] for e in events] == ["error", "error"]
    assert not model.calls


def test_no_tools_requires_pipe_mode(monkeypatch):
    monkeypatch.setattr("sys.argv", ["nova", "--mode", "pipe", "--no-tools"])
    assert parse_args().no_tools
