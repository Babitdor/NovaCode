"""Old computer screenshots leave the model's request in steps; the thread keeps them."""

from __future__ import annotations

from types import SimpleNamespace

from langchain_core.messages import HumanMessage, ToolMessage

from novacode_cli.agents.screenshot_pruning import NOTE, ScreenshotPruning, prune


def shot(n: int, name: str = "computer_action") -> ToolMessage:
    image = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{n}"}}
    return ToolMessage([{"type": "text", "text": f"shot {n}"}, image], tool_call_id=str(n), name=name)


def images(messages: list) -> list[int]:
    return [
        int(m.content[1]["image_url"]["url"].rsplit(",", 1)[1])
        for m in messages
        if isinstance(m, ToolMessage) and m.content[1] is not NOTE
    ]


def test_the_cut_moves_every_three_screenshots_and_keeps_text():
    for count, kept in [(5, [0, 1, 2, 3, 4]), (6, [3, 4, 5]), (8, [3, 4, 5, 6, 7]), (9, [6, 7, 8])]:
        messages = [HumanMessage("go"), *(shot(n) for n in range(count))]
        out = prune(messages)
        assert images(out) == kept
        assert [m.content[0]["text"] for m in out[1:]] == [f"shot {n}" for n in range(count)]
    assert messages[1].content[1] is not NOTE  # The thread itself is untouched.


def test_other_images_and_claude_requests_are_left_alone():
    messages = [shot(n, name="read_file") for n in range(9)]
    assert prune(messages) is messages

    class Handler:
        def __call__(self, request):
            self.request = request
            return request

    claude = SimpleNamespace(metadata={"nova_provider": "anthropic"})
    request = SimpleNamespace(model=claude, messages=[shot(n) for n in range(9)])
    handler = Handler()
    ScreenshotPruning().wrap_model_call(request, handler)
    assert handler.request is request
