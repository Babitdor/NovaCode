"""How a streamed reply's cost grows with its length (the turn alone, no load).

Run: uv run python scripts/bench_stream_scaling.py [--sizes 300 600 1200] [--profile N]

Prints, per size, the turn's wall time, the model's own streaming time
(tokens x delay) and the UI overhead per token. Linear rendering keeps the
per-token cost flat as replies grow; a rising per-token cost means something
re-renders the whole reply on every delta. ``--profile N`` profiles one N-token
turn and prints the top functions by cumulative time.

ruff: noqa: T201
"""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import io
import pstats
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.bench_agent_turn import StreamingModel, _app, run_tests  # noqa: E402


async def one_turn(tokens: int, profiler: cProfile.Profile | None = None) -> dict:
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    from novacode_cli.tui.widgets import ChatMessage

    model = StreamingModel(token_count=tokens)
    app = _app(create_agent(model, [run_tests], checkpointer=InMemorySaver()))
    async with app.run_test(size=(140, 44)) as pilot:
        await pilot.pause(0.5)
        if profiler:
            profiler.enable()
        started = time.perf_counter()
        await app._stream_prompt("Fix the upload retry bug")
        seconds = time.perf_counter() - started
        if profiler:
            profiler.disable()
        chars = max(
            (len(m.raw_text or "") for m in app._transcript().children if isinstance(m, ChatMessage)),
            default=0,
        )
    model_seconds = tokens * model.token_delay + 0.2  # + the tool's own sleep
    return {
        "tokens": tokens,
        "seconds": round(seconds, 2),
        "model_seconds": round(model_seconds, 2),
        "ui_ms_per_token": round((seconds - model_seconds) * 1000 / tokens, 2),
        "reply_chars": chars,
        "failed": bool(getattr(app, "_stream_turn_failed", False)),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="*", default=[300, 600, 1200])
    parser.add_argument("--profile", type=int, default=0)
    args = parser.parse_args()
    if args.profile:
        profiler = cProfile.Profile()
        print(asyncio.run(one_turn(args.profile, profiler)))
        out = io.StringIO()
        pstats.Stats(profiler, stream=out).sort_stats("cumulative").print_stats(45)
        print(out.getvalue())
        return
    for size in args.sizes:
        print(asyncio.run(one_turn(size)), flush=True)


if __name__ == "__main__":
    main()
