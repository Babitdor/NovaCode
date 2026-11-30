"""The same failure in different sessions is one weakness, not N unrelated events."""

from __future__ import annotations

import asyncio
import itertools
import time

import pytest
from langgraph.store.memory import InMemoryStore

from novacode_cli.hermes import failure_signatures as fs
from novacode_cli.hermes.tracker import ToolUsageTracker

ERROR = "pytest: command not found"


def test_one_failure_one_signature_across_machines_runs_and_ids():
    same = [
        "FileNotFoundError: [Errno 2] No such file: 'C:\\repo\\a.py' (line 12)",
        "FileNotFoundError: [Errno 2] No such file: '/tmp/x/b.py' (line 40)",
        "FileNotFoundError: [Errno 2] No such file: '/home/me/proj/c.py' (line 7)",
    ]
    assert len({fs.signature("read_file", e) for e in same}) == 1
    ids = [
        "Error 7f3a9c2e-1b2d-4c5e-8f90-123456789abc at /srv/app/main.py:99",
        "Error 01234567-89ab-cdef-0123-456789abcdef at C:\\work\\x.py:3",
    ]
    assert len({fs.signature("read_file", e) for e in ids}) == 1
    assert fs.signature("read_file", ids[0]) != fs.signature("read_file", same[0])
    assert fs.signature("execute", same[0]) != fs.signature("read_file", same[0])
    # Only the first line identifies a failure; a traceback tail does not split it.
    assert fs.signature("execute", f"{ERROR}\nat line 3") == fs.signature("execute", ERROR)


def test_secrets_never_reach_the_store_or_split_a_signature():
    one = "401 Unauthorized for key sk-abcdefghijklmnopqrstuvwxyz123456"
    two = "401 Unauthorized for key sk-ZYXWVUTSRQPONMLKJIHGFEDCBA654321"
    assert "sk-" not in fs.clean(one)
    assert "[redacted]" in fs.clean(one)
    assert fs.signature("web_fetch", one) == fs.signature("web_fetch", two)
    assert len(fs.clean("x" * 5000)) == 300


def test_normalization_is_linear_on_hostile_input():
    hostile = [
        "/" + "a/" * 20_000 + "!",
        "C:" + "\\ " * 20_000,
        "'" * 30_000,
        "0x" + "f" * 30_000,
        "a." * 20_000 + "/",
    ]
    started = time.perf_counter()
    for text in hostile:
        fs.signature("execute", text)
    assert time.perf_counter() - started < 1.0


@pytest.mark.asyncio
async def test_recurring_needs_repeats_across_sessions():
    store = InMemoryStore()
    for session in ("s1", "s1", "s2"):
        await fs.record(store, "execute", ERROR, session=session)
    await fs.record(store, "grep", "regex parse error at 3", session="s1")
    assert await fs.record(store, "grep", "  ", session="s1") is None, "no text, no signature"
    assert await fs.record(store, "grep", None, session="s1") is None

    hits = await fs.recurring(store)
    assert [(h["tool"], h["count"], h["sessions"]) for h in hits] == [("execute", 3, ["s1", "s2"])]
    assert await fs.recurring(store, min_sessions=3) == []
    assert "(×3, 2 sessions)" in fs.describe(hits)  # noqa: RUF001
    assert await fs.lookup(store, [hits[0]["id"], "missing"]) == hits
    assert await fs.recurring(InMemoryStore()) == []


@pytest.mark.asyncio
async def test_the_index_is_bounded_and_a_new_failure_always_gets_in(monkeypatch):
    clock = itertools.count(1)
    monkeypatch.setattr(fs.time, "time", lambda: float(next(clock)))
    monkeypatch.setattr(fs, "MAX_SIGNATURES", 3)
    store = InMemoryStore()
    for _ in range(5):  # a frequent but stale failure
        await fs.record(store, "execute", ERROR, session="old")
    for n in range(4):
        await fs.record(store, f"tool{n}", f"failure kind {chr(97 + n)}", session="new")
    items = (await store.aget(fs.NAMESPACE, "index")).value["items"]
    assert len(items) == 3
    assert {e["tool"] for e in items.values()} == {"tool1", "tool2", "tool3"}, (
        "least recently seen goes; the newest failure is never evicted on arrival"
    )


@pytest.mark.asyncio
async def test_concurrent_failures_are_all_counted():
    """Team mode records from several agents at once; the index is one key."""

    class SlowStore(InMemoryStore):
        async def aget(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            item = await super().aget(*args, **kwargs)
            await asyncio.sleep(0)  # yield between read and write, as a real store does
            return item

    store = SlowStore()
    await asyncio.gather(
        *(fs.record(store, "execute", ERROR, session=f"agent{n % 4}") for n in range(40))
    )
    (entry,) = (await store.aget(fs.NAMESPACE, "index")).value["items"].values()
    assert entry["count"] == 40
    assert sorted(entry["sessions"]) == ["agent0", "agent1", "agent2", "agent3"]


@pytest.mark.asyncio
async def test_a_broken_store_never_breaks_the_turn():
    class Broken(InMemoryStore):
        async def aget(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise OSError("disk full")

    assert await fs.record(Broken(), "execute", ERROR, session="s") is None
    assert await fs.recurring(Broken()) == []
    assert await fs.lookup(Broken(), ["x"]) == []


@pytest.mark.asyncio
async def test_a_failed_tool_call_keeps_its_redacted_error_and_counts_toward_its_signature():
    store = InMemoryStore()
    tracker = ToolUsageTracker(store, owner="session-a")
    await tracker.record_tool_usage(
        "execute",
        False,  # noqa: FBT003
        error_excerpt="auth failed with ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    )
    await tracker.record_tool_usage("execute", True)  # noqa: FBT003
    await tracker.record_tool_usage("execute", False)  # noqa: FBT003 - no text: no signature
    episodes = await tracker.get_tool_history()
    assert episodes[0]["error"] == "auth failed with [redacted]"
    assert "error" not in episodes[1], "successes carry no error"
    (entry,) = (await store.aget(fs.NAMESPACE, "index")).value["items"].values()
    assert (entry["tool"], entry["count"], entry["sessions"]) == ("execute", 1, ["session-a"])
    assert "ghp_" not in entry["example"]

    disabled = ToolUsageTracker(InMemoryStore(), enabled=False)
    await disabled.record_tool_usage("execute", False, error_excerpt=ERROR)  # noqa: FBT003
    assert await fs.recurring(disabled._store, min_count=1, min_sessions=1) == []
