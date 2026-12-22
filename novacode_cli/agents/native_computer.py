"""Give Claude its native computer toolset in place of Nova's two computer tools.

Claude 5.x models are trained on Anthropic's `computer_toolset_20260801` (screenshot,
left_click, type, zoom, ...). Here the request swaps computer_screenshot/computer_action
for that toolset, and each native call Claude makes comes back as an ordinary
computer_screenshot/computer_action call, so approvals, policy, plan mode and the
screenshot_id handshake see exactly what they always did. The native blocks stay in
the message content; requests restore them so the API sees its own calls.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, AnyMessage

if TYPE_CHECKING:
    from collections.abc import Callable

TOOLS = {"computer_screenshot", "computer_action"}
#: Members Nova's runtime has no input for; Claude does not see them.
DISABLED = (
    "middle_click", "triple_click", "left_mouse_down", "left_mouse_up",
    "cursor_position", "hold_key", "wait",
)  # fmt: skip
TOOLSET = {
    "type": "computer_toolset_20260801",
    "configs": {name: {"enabled": False} for name in DISABLED},
}
CLICKS = {"left_click": "click", "right_click": "right_click", "double_click": "double_click"}
SCROLL = {"down": (0, 1), "up": (0, -1), "right": (1, 0), "left": (-1, 0)}
#: Models that take the toolset (Anthropic's computer use page, December 2026).
MODELS = re.compile(r"claude-(?:(?:opus|sonnet|haiku|fable|mythos)-5|opus-4-8|haiku-4-5)(?:[-.]|$)")


def _native(model: object) -> bool:
    from novacode_cli.agents.provider_caching import public_provider

    metadata = getattr(model, "metadata", None) or {}
    name = str(metadata.get("nova_model") or getattr(model, "model", "")).lower()
    return public_provider(model) == "anthropic" and bool(MODELS.match(name))


def _blocks(message: AnyMessage) -> dict[str, dict]:
    """The native tool_use blocks in an assistant message, by id."""
    if not isinstance(message, AIMessage) or not isinstance(message.content, list):
        return {}
    return {
        b["id"]: b
        for b in message.content
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("toolset_name")
    }


def _input(block: dict) -> dict:
    if block.get("input"):
        return block["input"]
    try:
        return json.loads(block.get("partial_json") or "{}")
    except json.JSONDecodeError:
        return {}


def _restore(message: AnyMessage, *, native: bool) -> AnyMessage:
    """For the request: native calls back under their own names, or plain if no toolset."""
    blocks = _blocks(message)
    if not blocks:
        return message
    if not native:  # Another model now: a toolset_name with no toolset is rejected.
        content = [
            {k: v for k, v in b.items() if k != "toolset_name"} if b.get("id") in blocks else b
            for b in message.content
        ]
        return message.model_copy(update={"content": content})
    calls = [
        {**call, "name": blocks[call["id"]]["name"], "args": _input(blocks[call["id"]])}
        if call["id"] in blocks
        else call
        for call in message.tool_calls
    ]
    return message.model_copy(update={"tool_calls": calls})


def _point(args: dict, key: str = "coordinate") -> tuple[int, int]:
    try:
        x, y = args[key]
        return int(x), int(y)
    except (KeyError, TypeError, ValueError):
        return -1, -1  # Fails validation, which tells Claude.


def translate(call: dict, screenshot_id: str) -> dict:
    """One native call as Nova's tool call; an unsupported one keeps its name (and fails)."""
    name, args = call["name"], call.get("args") or {}
    if name == "screenshot":
        return {**call, "name": "computer_screenshot", "args": {}}
    if args.get("text") and name in {*CLICKS, "scroll", "left_click_drag"}:
        return call  # ponytail: modifier keys held during a click aren't supported.
    if name in CLICKS:
        x, y = _point(args)
        action = {"action": CLICKS[name], "x": x, "y": y}
    elif name == "mouse_move":
        x, y = _point(args)
        action = {"action": "move", "x": x, "y": y}
    elif name == "left_click_drag":
        (x, y), (end_x, end_y) = _point(args, "start_coordinate"), _point(args)
        action = {"action": "drag", "x": x, "y": y, "end_x": end_x, "end_y": end_y}
    elif name == "scroll":
        # ponytail: scrolls where the pointer is; `coordinate` is not honoured.
        sx, sy = SCROLL.get(str(args.get("scroll_direction")), (0, 0))
        amount = min(100, max(0, int(args.get("scroll_amount") or 3)))
        action = {"action": "scroll", "dx": sx * amount, "dy": sy * amount}
    elif name == "type":
        action = {"action": "type", "text": str(args.get("text", ""))}
    elif name == "key":  # ponytail: `repeat` is not honoured.
        action = {"action": "key", "keys": [k for k in str(args.get("text", "")).split("+") if k]}
    elif name == "zoom":
        region = args.get("region") or [0, 0, 0, 0]
        try:
            x, y, end_x, end_y = (int(v) for v in region)
        except (TypeError, ValueError):
            x = y = end_x = end_y = -1
        action = {"action": "zoom", "x": x, "y": y, "end_x": end_x, "end_y": end_y}
    else:
        return call
    return {**call, "name": "computer_action", "args": {**action, "screenshot_id": screenshot_id}}


class NativeComputerToolset(AgentMiddleware):
    """See the module docstring. Innermost, so every other middleware sees Nova's tools."""

    def __init__(self, screenshot_id: Callable[[], str]) -> None:
        """``screenshot_id`` returns the latest observation's id (Claude never sees ids)."""
        super().__init__()
        self._screenshot_id = screenshot_id

    def _for_request(self, request: Any) -> tuple[Any, bool]:  # noqa: ANN401 - a ModelRequest
        names = {getattr(tool, "name", None) for tool in request.tools}
        native = TOOLS <= names and _native(request.model)
        messages = [_restore(m, native=native) for m in request.messages]
        changed = any(a is not b for a, b in zip(messages, request.messages))
        if not native:
            return (request.override(messages=messages) if changed else request), False
        tools = [t for t in request.tools if getattr(t, "name", None) not in TOOLS]
        return request.override(
            messages=messages,
            tools=[*tools, TOOLSET],
            # One action per reply: each needs the screenshot the one before it returns.
            model_settings={**request.model_settings, "parallel_tool_calls": False},
        ), True

    def _translated(self, response: Any) -> Any:  # noqa: ANN401 - a ModelResponse
        if isinstance(response, AIMessage):
            return self._translated(SimpleNamespace(result=[response])).result[0]
        for index, message in enumerate(getattr(response, "result", None) or []):
            blocks = _blocks(message)
            if blocks:
                screenshot_id = self._screenshot_id()
                calls = [
                    translate(call, screenshot_id) if call["id"] in blocks else call
                    for call in message.tool_calls
                ]
                response.result[index] = message.model_copy(update={"tool_calls": calls})
        return response

    def wrap_model_call(self, request: Any, handler: Any) -> Any:  # noqa: ANN401, D102
        request, native = self._for_request(request)
        response = handler(request)
        return self._translated(response) if native else response

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:  # noqa: ANN401, D102
        request, native = self._for_request(request)
        response = await handler(request)
        return self._translated(response) if native else response
