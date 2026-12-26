"""Measure UI-thread cost of background events flooding the Textual app.

Run: python scripts/bench_background_flood.py [phase ...]
Reports CPU time of the UI thread (``time.thread_time``), which is steady on a
busy machine, plus counts of cross-thread posts. Real NovaApp, no network.

ruff: noqa: T201
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
import threading
import time

sys.path.insert(0, ".")
sys.path.insert(0, "scripts")

import bench_ui_responsiveness as b
from novacode_cli.shell.jobs import JobRegistry
from novacode_cli.ui_events import SubagentTask


def _count_posts(app) -> dict:
    """Count callbacks marshalled in from other threads."""
    counts = {"posts": 0}
    original = app._post_to_ui

    def counting(callback, *args):
        if threading.get_ident() != app._thread_id:
            counts["posts"] += 1
        return original(callback, *args)

    app._post_to_ui = counting
    return counts


async def dock_first_event(app) -> dict:
    """First subagent row: how long the UI thread is blocked resolving its model."""
    app._panel_config = None
    app._panel_model_cache.clear()
    task = SubagentTask(
        task_id="ptc_task_000001",
        status="running",
        phase_kind="code",
        phase_id="call_code_0",
        subagent_type="researcher",
        label="research: docling",
        started_at=time.time(),
    )
    start = time.perf_counter()
    app._ingest_subagent_task(task)
    return {"ui_blocked_ms": round((time.perf_counter() - start) * 1000, 1)}


async def tasklog_flood(app, registry: JobRegistry) -> dict:
    """A task-log card following a job that prints 4000 chunks in about 2 s."""
    from novacode_cli.tui.widgets import TaskLogCard

    job = registry.add("make -j8", tool_name="bash")
    card = TaskLogCard(job, registry)
    await app._mount(card)
    await asyncio.sleep(0.3)
    counts = _count_posts(app)

    def produce() -> None:
        for n in range(4000):
            registry.append_log(job.id, f"line {n} compiling thing\n")
            if n % 50 == 0:
                time.sleep(0.025)

    cpu = time.thread_time()
    await asyncio.to_thread(produce)
    await asyncio.sleep(0.4)
    ui_cpu = (time.thread_time() - cpu) * 1000
    registry.complete(job.id, 0)
    await asyncio.sleep(0.4)
    return {"posts": counts["posts"], "ui_thread_cpu_ms": round(ui_cpu, 1)}


async def post_overhead(app) -> dict:
    """20000 cross-thread posts of a no-op: cost on the UI loop and the producer."""
    done = threading.Event()
    total = 20000
    seen = 0

    def callback() -> None:
        nonlocal seen
        seen += 1
        if seen == total:
            done.set()

    def produce() -> float:
        start = time.perf_counter()
        for _ in range(total):
            app._post_to_ui(callback)
        return (time.perf_counter() - start) * 1000

    cpu = time.thread_time()
    producer_ms = await asyncio.to_thread(produce)
    await asyncio.to_thread(done.wait, 30)
    return {
        "ui_thread_cpu_ms": round((time.thread_time() - cpu) * 1000),
        "producer_ms": round(producer_ms),
        "delivered": seen,
    }


async def panel_churn(app, registry: JobRegistry) -> dict:
    """The Background Tasks panel open while shell jobs start and finish quickly."""
    from textual.screen import Screen

    from novacode_cli.tui.screens import BackgroundTasksScreen

    cpu = {"render": 0.0, "refresh": 0.0, "refreshes": 0, "renders": 0}
    wall = {"render": [], "refresh": []}
    original_render = Screen._compositor_refresh
    original_refresh = BackgroundTasksScreen._refresh

    def timed_render(screen):
        start = time.thread_time()
        wall_start = time.perf_counter()
        try:
            return original_render(screen)
        finally:
            wall["render"].append((time.perf_counter() - wall_start) * 1000)
            cpu["render"] += time.thread_time() - start
            cpu["renders"] += 1

    def timed_refresh(screen):
        start = time.thread_time()
        wall_start = time.perf_counter()
        try:
            return original_refresh(screen)
        finally:
            wall["refresh"].append((time.perf_counter() - wall_start) * 1000)
            cpu["refresh"] += time.thread_time() - start
            cpu["refreshes"] += 1

    Screen._compositor_refresh = timed_render
    BackgroundTasksScreen._refresh = timed_refresh
    try:
        app.push_screen(BackgroundTasksScreen(registry=registry))
        await asyncio.sleep(0.5)
        cpu.update(render=0.0, refresh=0.0, refreshes=0, renders=0)
        wall["render"].clear()
        wall["refresh"].clear()
        gaps: list[float] = []
        last = time.perf_counter()

        def tick() -> None:
            nonlocal last
            now = time.perf_counter()
            gaps.append((now - last) * 1000)
            last = now

        timer = app.set_interval(0.016, tick)
        started = time.thread_time()
        await asyncio.gather(
            asyncio.to_thread(b._job_storm, registry, 5.0, random.Random(7)), asyncio.sleep(5.3)
        )
        total = time.thread_time() - started
        timer.stop()
        app.pop_screen()
    finally:
        Screen._compositor_refresh = original_render
        BackgroundTasksScreen._refresh = original_refresh
    gaps.sort()
    return {
        "ui_thread_cpu_ms": round(total * 1000),
        "refresh_cpu_ms": round(cpu["refresh"] * 1000),
        "render_cpu_ms": round(cpu["render"] * 1000),
        "refreshes": cpu["refreshes"],
        "renders": cpu["renders"],
        "render_wall_max_ms": round(max(wall["render"], default=0), 1),
        "refresh_wall_max_ms": round(max(wall["refresh"], default=0), 1),
        "frame_max_ms": round(gaps[-1], 1) if gaps else None,
        "frame_p95_ms": round(gaps[int(len(gaps) * 0.95)], 1) if gaps else None,
    }


async def main() -> None:
    default = {"dock_first_event", "post_overhead", "tasklog_flood", "panel_churn"}
    wanted = set(sys.argv[1:]) or default
    results: dict = {}
    app = b._app()
    async with app.run_test(size=(140, 44)):
        registry = JobRegistry()
        app._task_registry = registry
        await asyncio.sleep(0.5)
        if "dock_first_event" in wanted:
            results["dock_first_event"] = await dock_first_event(app)
        if "post_overhead" in wanted:
            results["post_overhead"] = await post_overhead(app)
        if "tasklog_flood" in wanted:
            results["tasklog_flood"] = await tasklog_flood(app, registry)
        if "panel_churn" in wanted:
            results["panel_churn"] = await panel_churn(app, registry)
    print(json.dumps(results, indent=2))  # noqa: T201 — benchmark result.


if __name__ == "__main__":
    asyncio.run(main())
