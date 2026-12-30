"""``nova --mode pipe --no-tools``: the configured model over the pipe protocol.

For applications that only need a model, such as a desktop-control host that runs
the actions itself. There is no agent, so no tool, MCP server, plugin or file
access can exist. Frames match ``pipe.py``; a prompt may also carry ``system``.
"""

import asyncio
import contextlib
import itertools
import json
import os
import sys
import threading
import uuid

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from novacode_cli.headless.input import MAX_PROMPT_SIZE

#: Earlier exchanges kept as text. Hosts resend their state every turn.
HISTORY_TURNS = 6
MAX_IMAGES = 5
IMAGE_FORMATS = ("png", "jpeg", "jpg", "webp", "gif")


def _split(chunk) -> tuple[str, str]:
    """(answer text, reasoning text) of one streamed chunk, for any provider."""
    thought = chunk.additional_kwargs.get("reasoning_content") or ""
    content = chunk.content
    if isinstance(content, str):
        return content, thought
    text = ""
    for block in content:
        if isinstance(block, str):
            text += block
        elif block.get("type") == "text":
            text += block.get("text", "")
        elif block.get("type") in ("thinking", "reasoning"):
            thought += block.get("thinking") or block.get("reasoning") or ""
    return text, thought


def _content(msg: dict):
    """LangChain content for a prompt frame, or raise ValueError."""
    text, images = msg.get("content"), msg.get("images") or []
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Prompt requires non-empty content")
    if not isinstance(images, list) or len(images) > MAX_IMAGES:
        raise ValueError(f"images must be a list of at most {MAX_IMAGES}")
    if not images:
        return text
    blocks = [{"type": "text", "text": text}]
    for image in images:
        data = image.get("base64_data") if isinstance(image, dict) else None
        kind = str(image.get("format", "")).lower() if data else ""
        if not isinstance(data, str) or kind not in IMAGE_FORMATS:
            raise ValueError("Each image needs base64_data and a supported format")
        kind = "jpeg" if kind == "jpg" else kind
        blocks.append({"type": "image_url", "image_url": {"url": f"data:image/{kind};base64,{data}"}})
    return blocks


class Completion:
    def __init__(self, model, publish):
        self.model = model
        self.publish = publish
        self.system = ""
        self.history = []

    async def turn(self, msg: dict) -> None:
        pid = msg.get("id")
        try:
            content = _content(msg)
            if isinstance(msg.get("system"), str):
                self.system = msg["system"]
            messages = [SystemMessage(self.system)] if self.system else []
            messages += [*self.history, HumanMessage(content)]
            self.publish("started", request_id=pid)
            answer = ""
            async for chunk in self.model.astream(messages):
                text, thought = _split(chunk)
                if thought:
                    self.publish("reasoning_delta", content=thought, request_id=pid)
                if text:
                    answer += text
                    self.publish("text_delta", content=text, request_id=pid)
        except asyncio.CancelledError:
            self.publish("done", request_id=pid, status="cancelled", ok=False)
            raise
        except Exception as exc:  # noqa: BLE001 - a failed request must not end the process
            self.publish("error", code="execution_error", message=f"{type(exc).__name__}: {exc}", request_id=pid)
            self.publish("done", request_id=pid, status="error", ok=False)
            return
        # Screenshots are not kept: they are stale by the next turn and costly to resend.
        self.history += [HumanMessage(msg["content"]), AIMessage(answer)]
        del self.history[: -2 * HISTORY_TURNS]
        self.publish("done", request_id=pid, status="success", ok=True)


async def serve(model, publish, readline) -> None:
    """Handle frames until shutdown or end of input. One prompt runs at a time."""
    session = Completion(model, publish)
    loop = asyncio.get_running_loop()
    inbox: asyncio.Queue = asyncio.Queue()

    def pump():
        # A daemon thread: a blocked readline must not hold up exit on Windows.
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            while raw := readline(MAX_PROMPT_SIZE + 1):
                loop.call_soon_threadsafe(inbox.put_nowait, raw)
            loop.call_soon_threadsafe(inbox.put_nowait, None)

    threading.Thread(target=pump, name="nova-pipe-input", daemon=True).start()
    running = None
    while (raw := await inbox.get()) is not None:
        try:
            if len(raw) > MAX_PROMPT_SIZE:
                raise ValueError("Input frame is too large")
            msg = json.loads(raw)
            kind = msg["type"]
        except (ValueError, KeyError, TypeError):
            publish("error", code="invalid_input", message="Expected a JSON object with a type")
            if len(raw) > MAX_PROMPT_SIZE:
                break
            continue
        if kind == "shutdown":
            break
        busy = running is not None and not running.done()
        if kind == "cancel":
            if busy:
                running.cancel()
        elif kind == "ping":
            publish("pong", id=msg.get("id"))
        elif kind != "prompt":
            publish("error", code="invalid_request", message=f"Unsupported without tools: {kind}")
        elif busy:
            publish("error", code="busy", message="A prompt is running", request_id=msg.get("id"))
        else:
            running = asyncio.create_task(session.turn(msg))
    else:
        # End of input: let the last answer finish.
        if running:
            await running
    if running and not running.done():
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running


def _load_model(spec: str | None):
    """(model, provider). An explicit ``provider:model`` never falls back."""
    from novacode_cli.config import model_create
    from novacode_cli.onboarding import load_secrets_into_env
    from novacode_cli.utils.model_info import get_current_provider

    load_secrets_into_env()
    if not spec:
        return model_create.create_model(), get_current_provider()
    provider, name = spec.split(":", 1)
    model = model_create.create_model_from_config(provider, name)
    if model is None:
        raise ValueError(f"Unable to build requested model {spec}")
    return model, provider


def run(spec: str | None, out_fd: int | None) -> int:
    session_id, sequence = uuid.uuid4().hex, itertools.count(1)
    out = sys.__stdout__.fileno() if out_fd is None else out_fd

    def publish(type_, **fields):
        record = {"type": type_, "session_id": session_id, "sequence": next(sequence), **fields}
        data = (json.dumps(record) + "\n").encode("utf-8", "replace")
        while data:
            data = data[os.write(out, data) :]

    try:
        model, provider = _load_model(spec)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - reported to the host
        publish("error", code="process_error", message=f"{type(exc).__name__}: {exc}")
        publish("stopped", exit_code=1)
        return 1
    publish(
        "ready",
        protocol="nova.pipe",
        protocol_version=1,
        tools=False,
        provider=provider,
        model=getattr(model, "model_name", None) or getattr(model, "model", "unknown"),
    )
    try:
        asyncio.run(serve(model, publish, sys.stdin.buffer.readline))
        publish("stopped", exit_code=0)
    except OSError:
        return 141  # the host went away
    return 0
