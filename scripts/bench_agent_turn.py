"""Measure UI smoothness while a real agent turn streams and background work runs.

Run: uv run python scripts/bench_agent_turn.py [--tokens N] [--json]

Drives ``NovaApp._stream_prompt`` with a real LangGraph agent (``create_agent``)
whose fake model streams Markdown tokens at a realistic rate and calls a tool
with large output, so the whole live path runs on the UI loop: LangGraph and
its callbacks, Nova's event layer, ``_deliver``/``_render`` and Markdown and
tool-output rendering. Phases:

* ``idle``: nothing running (the floor).
* ``turn``: the agent turn alone.
* ``turn_under_load``: the turn plus shell-job churn and subagent-dock fan-out
  on worker threads.

Reports, per phase, event-loop lag: how late a 10 ms timer fires, which is
what every keypress, scroll and frame waits behind. (Textual's test pilot is
not used to time keys: ``pilot.press`` waits for the screen to go idle, which
never happens while output streams.)

ruff: noqa: T201
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

PARAGRAPH = (
    "## Findings\n\nThe **upload** path streams chunks to S3 through `UploadSession.put`, "
    "and the retry wrapper in `client/retry.py` swallows `TimeoutError` on the last "
    "attempt. Here is the minimal fix:\n\n```python\ndef put(self, chunk: bytes) -> None:\n"
    "    for attempt in range(self.retries):\n        try:\n            return self._send(chunk)\n"
    "        except TimeoutError:\n            if attempt == self.retries - 1:\n"
    "                raise\n```\n\n- keeps the signature\n- re-raises on the final attempt\n"
    "- adds no dependency\n\n| check | result |\n|---|---|\n| unit | pass |\n| lint | pass |\n\n"
)


def _tokens(count: int) -> list[str]:
    """Varied Markdown (headings, code, lists, tables): never a verbatim repeat.

    Nova stops a model that repeats itself word for word, so each section is
    different, as a real answer is.
    """
    rng = random.Random(7)
    vocab = PARAGRAPH.replace("\n", " ").split()
    words: list[str] = []
    section = 0
    while len(words) < count:
        section += 1
        body = rng.sample(vocab, k=min(len(vocab), 40))
        words += [f"\n\n## Step {section}: {rng.choice(vocab)}\n\n", *body]
        words += [f"\n\n```python\ndef step_{section}(x):\n    return x * {section}\n```\n\n"]
        words += [f"- item {section}.{i} {rng.choice(vocab)}\n" for i in range(3)]
        words += [f"\n| check {section} | {rng.choice(['pass', 'fail'])} |\n|---|---|\n"]
    return [w + " " for w in words[:count]]


class StreamingModel(BaseChatModel):
    """First call: a tool call. Then: Markdown streamed token by token."""

    token_count: int = 2500
    token_delay: float = 0.004

    @property
    def _llm_type(self) -> str:
        return "bench-stream"

    def bind_tools(self, *_a: Any, **_k: Any) -> StreamingModel:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN003, ARG002
        raise NotImplementedError

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN003, ARG002
        if isinstance(messages[-1], HumanMessage):
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {"name": "run_tests", "args": "{}", "id": "call_1", "index": 0}
                    ],
                )
            )
            return
        for token in _tokens(self.token_count):
            await asyncio.sleep(self.token_delay)
            chunk = ChatGenerationChunk(message=AIMessageChunk(content=token))
            if run_manager is not None:
                await run_manager.on_llm_new_token(token, chunk=chunk)
            yield chunk

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN003
        text = "".join(_tokens(self.token_count))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(text))])


@tool
async def run_tests() -> str:
    """Run the test suite."""
    await asyncio.sleep(0.2)
    return "\n".join(
        f"tests/test_mod_{i % 40}.py::test_case_{i} PASSED [{i * 100 // 1500:3d}%]"
        for i in range(1500)
    )


class LagProbe:
    """Every 10 ms, record how late the event loop ran a scheduled callback."""

    def __init__(self, interval: float = 0.010) -> None:
        self.interval = interval
        self.lags_ms: list[float] = []
        self._handle = None
        self._loop = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._schedule()

    def _schedule(self) -> None:
        due = self._loop.time() + self.interval
        self._handle = self._loop.call_at(due, self._fire, due)

    def _fire(self, due: float) -> None:
        self.lags_ms.append(max(0.0, (self._loop.time() - due) * 1000))
        self._schedule()

    def stop(self) -> None:
        if self._handle is not None:
            self._handle.cancel()


def _stats(values: list[float]) -> dict:
    if not values:
        return {}
    v = sorted(values)

    def pct(p: float) -> float:
        return round(v[min(len(v) - 1, int(len(v) * p))], 1)

    return {
        "n": len(v),
        "p50": pct(0.50),
        "p95": pct(0.95),
        "p99": pct(0.99),
        "max": round(v[-1], 1),
        "over_50ms": sum(1 for x in v if x > 50),
        "over_100ms": sum(1 for x in v if x > 100),
    }


def _app(agent: Any) -> Any:  # noqa: ANN401
    from novacode_cli.states.Session import SessionState
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=agent,
        assistant_id="nova-agent",
        session_state=SessionState(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="test-model",
    )
    app._home_style = "minimal"
    return app


async def main(tokens: int) -> dict:
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    from novacode_cli.shell.jobs import JobRegistry
    from scripts.bench_ui_responsiveness import _dock_storm, _job_storm

    graph = create_agent(
        StreamingModel(token_count=tokens), [run_tests], checkpointer=InMemorySaver()
    )
    app = _app(graph)
    results: dict = {}
    rng = random.Random(2026)
    async with app.run_test(size=(140, 44)) as pilot:
        await pilot.pause(1.0)
        import os

        if os.environ.get("NOVA_FREEZE_LOG"):  # capture stacks of every stall over 50 ms
            from novacode_cli.tui.stall_watch import StallWatch

            StallWatch(asyncio.get_running_loop(), threshold=0.05,
                       log_path=Path(os.environ["NOVA_FREEZE_LOG"])).start()
        registry = JobRegistry()
        app._task_registry = registry
        for phase in ("idle", "turn", "turn_under_load"):
            probe = LagProbe()
            probe.start()
            started = time.perf_counter()
            if phase == "idle":
                await asyncio.sleep(3.0)
            else:
                load = []
                if phase == "turn_under_load":
                    load = [
                        asyncio.create_task(asyncio.to_thread(_job_storm, registry, 6.0, rng)),
                        asyncio.create_task(asyncio.to_thread(_dock_storm, app, 6.0, rng)),
                    ]
                await app._stream_prompt("Fix the upload retry bug")
                for task in load:
                    task.cancel()
            probe.stop()
            from novacode_cli.tui.widgets import ChatMessage

            replies = [
                len(m.raw_text or "")
                for m in app._transcript().children
                if isinstance(m, ChatMessage)
            ]
            results[phase] = {
                "seconds": round(time.perf_counter() - started, 1),
                "reply_chars": max(replies, default=0),
                "failed": bool(getattr(app, "_stream_turn_failed", False)),
                "last_lines": [
                    str(getattr(c, "raw_text", None) or c.render())[:200]
                    for c in list(app._transcript().children)[-4:]
                ],
                "loop_lag_ms": _stats(probe.lags_ms),
            }
            await pilot.pause(0.5)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tokens", type=int, default=2500)
    parser.add_argument("--out", help="also write the JSON here")
    args = parser.parse_args()
    out = asyncio.run(main(args.tokens))
    print(json.dumps(out, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(out, indent=2), encoding="utf-8")
    # One line per phase for quick comparison.
    for phase, r in out.items():
        lag = r["loop_lag_ms"]
        print(
            f"# {phase:16s} {r['seconds']:5.1f}s chars={r['reply_chars']} failed={r['failed']} "
            f"lag p50={lag.get('p50')} p95={lag.get('p95')} p99={lag.get('p99')} "
            f"max={lag.get('max')} >50ms={lag.get('over_50ms')} >100ms={lag.get('over_100ms')}",
            file=sys.stderr,
        )
    _ = statistics  # keep import for ad-hoc analysis in a REPL
