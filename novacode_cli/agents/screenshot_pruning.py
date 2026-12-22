"""Show the model only its newest computer screenshots.

Every action returns a screenshot (about 1,500 tokens each), so a long desktop task
carries dozens the model no longer needs. Older ones become a one-line note in the
request only; the thread keeps them. The cut moves in steps of KEEP, so the request
prefix (and the provider's prompt cache) changes only every few screenshots.
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AnyMessage, ToolMessage

KEEP = 3
TOOLS = {"computer_screenshot", "computer_action"}
IMAGES = {"image", "image_url", "input_image"}
NOTE = {"type": "text", "text": "[older screenshot removed to save context]"}


def _image(block: object) -> bool:
    return isinstance(block, dict) and block.get("type") in IMAGES


def _screenshot(message: AnyMessage) -> bool:
    return (
        isinstance(message, ToolMessage)
        and message.name in TOOLS
        and isinstance(message.content, list)
        and any(_image(block) for block in message.content)
    )


def prune(messages: list[AnyMessage]) -> list[AnyMessage]:
    """Keep the newest KEEP to 2*KEEP-1 screenshots; the rest become a note."""
    shots = [i for i, message in enumerate(messages) if _screenshot(message)]
    cut = max(0, (len(shots) - KEEP) // KEEP * KEEP)
    if not cut:
        return messages
    out = list(messages)
    for i in shots[:cut]:
        content = [NOTE if _image(block) else block for block in out[i].content]
        out[i] = out[i].model_copy(update={"content": content})
    return out


def _edits_break_thinking(model: object) -> bool:
    # Claude checks that history before each thinking block is unchanged; an edited
    # tool result there can fail the request. Its prompt cache keeps old screenshots cheap.
    metadata = getattr(model, "metadata", None) or {}
    return metadata.get("nova_provider") == "anthropic" or "Anthropic" in type(model).__name__


class ScreenshotPruning(AgentMiddleware):
    """Drop old computer screenshots from each model request (see the module docstring)."""

    def _for_request(self, request: Any) -> Any:  # noqa: ANN401 - a ModelRequest
        if _edits_break_thinking(request.model):
            return request
        messages = list(request.messages)
        pruned = prune(messages)
        return request if pruned is messages else request.override(messages=pruned)

    def wrap_model_call(self, request: Any, handler: Any) -> Any:  # noqa: ANN401, D102
        return handler(self._for_request(request))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:  # noqa: ANN401, D102
        return await handler(self._for_request(request))
