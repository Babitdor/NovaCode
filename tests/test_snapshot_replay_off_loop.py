"""The Code Mode heap chain must never be decoded or diffed on the event loop."""
# ruff: noqa: ANN001, ANN202

import threading

import aiosqlite
import bsdiff4
from langchain_quickjs._snapshot import encode_snapshot
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.pregel._checkpoint import achannels_from_checkpoint

from novacode_cli.agents.code_mode import CodeModeMiddleware
from novacode_cli.agents.code_runtime import open_repl
from novacode_cli.session.checkpoint_coordinator import coordinate_saver, current_lease

CHANNEL = "_quickjs_snapshot_payload"


async def test_state_reads_replay_off_loop_and_only_new_turns(tmp_path, monkeypatch):
    calls = []
    real = bsdiff4.patch

    def counted(base, patch):
        calls.append(threading.current_thread() is threading.main_thread())
        return real(base, patch)

    monkeypatch.setattr(bsdiff4, "patch", counted)
    spec = CodeModeMiddleware.state_schema.__annotations__[CHANNEL]
    from langgraph.graph.state import _get_channel

    specs = {CHANNEL: _get_channel(CHANNEL, spec)}
    async with aiosqlite.connect(tmp_path / "c.db") as conn:
        saver = AsyncSqliteSaver(conn)
        coordinate_saver(saver)
        config = {"configurable": {"thread_id": "t", "checkpoint_ns": ""}}
        lease = await saver.acquire("t")
        token = current_lease.set(lease)
        heap, prior, checkpoint = bytearray(range(256)) * 64, b"", None
        try:
            config = await saver.aput(config, empty_checkpoint(), {}, {})

            async def turn(number: int) -> bytes:
                nonlocal prior, config, checkpoint
                heap[number * 100] ^= 0xFF
                record = encode_snapshot(bytes(heap), prior)
                prior = bytes(heap)
                await saver.aput_writes(config, [(CHANNEL, record)], f"task{number}")
                checkpoint = empty_checkpoint()
                checkpoint["channel_versions"][CHANNEL] = str(number + 1)
                config = await saver.aput(config, checkpoint, {}, {})
                return prior

            async def read() -> bytes:
                channels, _ = await achannels_from_checkpoint(
                    specs, checkpoint, saver=saver, config=config
                )
                return channels[CHANNEL].get()

            for number in range(6):
                expected = await turn(number)
            assert await read() == expected
            assert calls == [False] * 5  # one snap, five patches, none on the loop
            assert await read() == expected
            assert len(calls) == 5  # unchanged thread: nothing replayed again
            expected = await turn(7)
            assert await read() == expected
            assert calls == [False] * 6  # one new turn, one new patch
        finally:
            current_lease.reset(token)


async def test_turn_end_diffs_off_loop(monkeypatch):
    on_loop = []
    real = bsdiff4.diff

    def recorded(old, new):
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real(old, new)

    monkeypatch.setattr(bsdiff4, "diff", recorded)
    mode = CodeModeMiddleware()
    thread = mode._fallback_thread_id
    repl = await open_repl(mode._registry, thread)
    prior = await repl.acreate_snapshot()
    mode._ptc_tools_by_thread[thread] = ()
    update = await mode.aafter_agent({CHANNEL: prior}, None)
    assert update[CHANNEL][0] == "patch"
    assert on_loop == [False]
    assert mode._registry.get_if_exists(thread) is None
    assert thread not in mode._ptc_tools_by_thread
