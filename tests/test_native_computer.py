"""Claude gets its native computer toolset; the rest of Nova still sees computer_action."""

from __future__ import annotations

from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_anthropic import ChatAnthropic
from langchain_anthropic.chat_models import _format_messages
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from novacode_cli.agents.native_computer import TOOLSET, NativeComputerToolset, translate


@tool
def computer_screenshot() -> str:
    """Observe."""
    return ""


@tool
def computer_action(action: str) -> str:
    """Act."""
    return action


@tool
def read_file(path: str) -> str:
    """Read."""
    return path


def claude(name: str = "claude-opus-5-5") -> ChatAnthropic:
    model = ChatAnthropic(model=name, api_key="sk-test")
    model.metadata = {"nova_provider": "anthropic", "nova_model": name}
    return model


def native_reply() -> AIMessage:
    block = {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "left_click",
        "input": {"coordinate": [120, 40]},
        "toolset_name": "computer",
    }
    return AIMessage(
        content=[block],
        tool_calls=[{"id": "toolu_1", "name": "left_click", "args": {"coordinate": [120, 40]}}],
    )


def request(model, messages) -> ModelRequest:
    return ModelRequest(
        model=model,
        messages=messages,
        system_message=None,
        tool_choice=None,
        tools=[computer_screenshot, computer_action, read_file],
        response_format=None,
        state={"messages": messages},
        runtime=None,
    )


def test_claude_gets_the_toolset_and_nova_gets_computer_action():
    middleware = NativeComputerToolset(lambda: "shot-7")
    seen = {}

    def handler(req):
        seen["request"] = req
        return ModelResponse(result=[native_reply()])

    response = middleware.wrap_model_call(request(claude(), [HumanMessage("go")]), handler)
    sent = seen["request"]
    assert [getattr(t, "name", t) for t in sent.tools] == ["read_file", TOOLSET]
    assert sent.model_settings["parallel_tool_calls"] is False
    (call,) = response.result[0].tool_calls
    assert call["name"] == "computer_action"
    assert call["args"] == {"action": "click", "x": 120, "y": 40, "screenshot_id": "shot-7"}

    # Next request: the API must see its own call and a result that names the toolset.
    history = [
        HumanMessage("go"),
        response.result[0],
        ToolMessage("OK", tool_call_id="toolu_1", name="computer_action"),
    ]
    middleware.wrap_model_call(request(claude(), history), handler)
    _, wire = _format_messages(seen["request"].messages, model="claude-opus-5-5")
    tool_use = wire[1]["content"][0]
    assert (tool_use["name"], tool_use["input"], tool_use["toolset_name"]) == (
        "left_click", {"coordinate": [120, 40]}, "computer"
    )  # fmt: skip
    assert wire[2]["content"][0]["toolset_name"] == "computer"


def test_older_claude_and_other_models_keep_novas_tools_without_toolset_names():
    middleware = NativeComputerToolset(lambda: "shot-7")
    seen = {}

    def handler(req):
        seen["request"] = req
        return ModelResponse(result=[AIMessage("done")])

    history = [HumanMessage("go"), native_reply()]
    middleware.wrap_model_call(request(claude("claude-opus-4-7"), history), handler)
    assert [t.name for t in seen["request"].tools] == [
        "computer_screenshot", "computer_action", "read_file"
    ]  # fmt: skip
    assert "toolset_name" not in seen["request"].messages[1].content[0]


def test_native_members_map_onto_computer_action():
    def call(name, **args):
        return translate({"id": "t", "name": name, "args": args}, "s")

    assert call("screenshot")["name"] == "computer_screenshot"
    assert call("key", text="ctrl+l")["args"]["keys"] == ["ctrl", "l"]
    assert call("scroll", scroll_direction="up", scroll_amount=5)["args"]["dy"] == -5
    drag = call("left_click_drag", start_coordinate=[1, 2], coordinate=[3, 4])["args"]
    assert (drag["x"], drag["y"], drag["end_x"], drag["end_y"]) == (1, 2, 3, 4)
    assert call("zoom", region=[0, 0, 100, 50])["args"]["end_x"] == 100
    # Modifier-held clicks aren't supported: left unknown, so the tool call fails visibly.
    assert call("left_click", coordinate=[1, 1], text="ctrl")["name"] == "left_click"
