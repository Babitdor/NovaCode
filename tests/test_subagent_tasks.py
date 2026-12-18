"""The dynamic-subagents panel's data layer: event mapping and row layout.

The three sources disagree about shape (a quickjs stream event, a sync tool call,
an async state dict), so the translation is pure and tested here rather than
through a terminal.
"""

from __future__ import annotations

import math

import pytest

from novacode_cli.core import subagent_tasks as st
from novacode_cli.ui_events import SubagentTask

# ── quickjs custom-stream events ────────────────────────────────────────────


def test_a_start_event_becomes_a_running_row():
    task = st.task_from_custom_event(
        {
            "id": "ptc_task_ab12cd34",
            "type": "subagent",
            "phase": "start",
            "eval_id": "call_eval_1",
            "subagent_type": "researcher",
            "label": "research: docling",
            "description": "research docling",
        },
        now=1000.0,
        model="deepseek-v4.1-flash",
    )

    assert task is not None
    assert task.status == "running"
    assert task.task_id == "ptc_task_ab12cd34"
    assert task.phase_id == "call_eval_1"
    assert task.subagent_type == "researcher"
    assert task.label == "research: docling"
    assert task.started_at == 1000.0
    assert task.duration_ms is None
    assert task.model == "deepseek-v4.1-flash"


def test_a_code_mode_delegation_stamps_the_code_kind():
    """Code Mode's task() stamps phase_kind "code" so the row docks."""
    task = st.task_from_custom_event(
        {
            "id": "mcp-code-abc123",
            "type": "subagent",
            "phase": "start",
            "eval_id": "call_eval_2",
            "phase_kind": "code",
            "subagent_type": "researcher",
        },
        now=1000.0,
    )

    assert task is not None
    assert task.phase_kind == "code"
    assert task.phase_id == "call_eval_2"


def test_an_unknown_phase_kind_falls_back_to_eval():
    task = st.task_from_custom_event(
        {"id": "t9", "type": "subagent", "phase": "start", "phase_kind": "mystery"},
        now=1000.0,
    )

    assert task is not None
    assert task.phase_kind == "eval"


def test_complete_and_error_events_carry_the_duration():
    done = st.task_from_custom_event(
        {"id": "t1", "type": "subagent", "phase": "complete", "duration_ms": 38300},
        now=1000.0,
    )
    failed = st.task_from_custom_event(
        {
            "id": "t2",
            "type": "subagent",
            "phase": "error",
            "duration_ms": 33600,
            "error": "'charmap' codec can't decode byte 0x8f in position 3716",
        },
        now=1000.0,
    )

    assert done is not None
    assert done.status == "done"
    assert done.duration_ms == 38300
    assert failed is not None
    assert failed.status == "failed"
    assert "charmap" in failed.error
    # A completion for a dispatch we never saw start still gets an honest TIME,
    # back-dated from the duration the bridge measured.
    assert done.started_at == 1000.0 - 38.3


def test_only_the_bridge_s_own_events_are_translated():
    """The custom stream carries whatever else middleware writes to it."""
    assert st.task_from_custom_event({"type": "council.phase.started"}, now=1.0) is None
    assert st.task_from_custom_event({"type": "subagent"}, now=1.0) is None  # no id/phase
    assert (
        st.task_from_custom_event({"id": "t", "type": "subagent", "phase": "halfway"}, now=1.0)
        is None
    )
    assert st.task_from_custom_event("not a dict", now=1.0) is None
    assert st.task_from_custom_event(None, now=1.0) is None


def test_a_missing_eval_id_leaves_the_row_ungrouped():
    task = st.task_from_custom_event({"id": "t", "type": "subagent", "phase": "start"}, now=5.0)
    assert task is not None
    assert task.phase_id is None


def test_the_event_type_constant_comes_from_the_package_when_present():
    """The literal is a fallback, not a guess: the package's value wins."""
    assert st.quickjs_event_type()
    try:
        from langchain_quickjs._subagent import SUBAGENT_STREAM_EVENT_TYPE
    except ImportError:  # pragma: no cover — the package is optional
        return
    assert st.quickjs_event_type() == SUBAGENT_STREAM_EVENT_TYPE


# ── sync dispatches ─────────────────────────────────────────────────────────


def test_a_sync_dispatch_and_its_completion_share_a_row_id():
    started = st.task_from_sync_dispatch("call_9", "reviewer", "review auth.py", 500.0)
    finished = st.task_from_sync_completion(
        "call_9", now=520.5, ok=True, started_at=500.0, subagent_type="reviewer"
    )

    assert started.task_id == finished.task_id == "call_9"
    assert started.status == "running"
    assert finished.status == "done"
    # No duration in the completion: derived from the start the tracker recorded.
    assert finished.duration_ms == 20500


def test_a_failed_sync_dispatch_is_marked_failed():
    task = st.task_from_sync_completion("c", now=2.0, ok=False, error="boom")
    assert task.status == "failed"
    assert task.error == "boom"


# ── async (remote) tasks ────────────────────────────────────────────────────


def test_async_entries_map_status_and_stay_out_of_the_eval_grouping():
    running = st.task_from_async_entry(
        {"task_id": "abc", "agent_name": "doc-writer", "status": "running"}, now=100.0
    )
    done = st.task_from_async_entry(
        {"task_id": "abc", "agent_name": "doc-writer", "status": "success"}, now=100.0
    )

    assert running is not None
    assert running.status == "running"
    assert running.phase_kind == "async"
    assert running.phase_id == "async"
    # Prefixed, so a remote thread id can never collide with a bridge dispatch id.
    assert running.task_id == "async:abc"
    assert done is not None
    assert done.status == "done"
    assert done.duration_ms is not None


def test_async_terminal_timeout_and_interrupted_are_not_running():
    """The watcher treats these as terminal; the panel must not spin them."""
    for status in ("timeout", "interrupted"):
        task = st.task_from_async_entry(
            {"task_id": "abc", "agent_name": "x", "status": status}, now=100.0
        )
        assert task is not None, status
        assert task.status == "failed", status


def test_async_entries_tolerate_junk():
    assert st.task_from_async_entry(None, now=1.0) is None
    assert st.task_from_async_entry({"agent_name": "x"}, now=1.0) is None
    # An unparseable timestamp must not lose the row.
    task = st.task_from_async_entry(
        {"task_id": "t", "status": "running", "created_at": "not-a-time"}, now=42.0
    )
    assert task is not None
    assert task.started_at == 42.0
    iso = st.task_from_async_entry(
        {"task_id": "t", "status": "running", "created_at": "2026-09-29T00:30:00+00:00"},
        now=1.0,
    )
    assert iso is not None
    assert iso.started_at > 0


# ── header, rows, columns ───────────────────────────────────────────────────


def _task(**kwargs: object) -> SubagentTask:
    base: dict[str, object] = {
        "task_id": "t",
        "status": "running",
        "label": "research: docling",
        "started_at": 100.0,
    }
    base.update(kwargs)
    return SubagentTask(**base)  # type: ignore[arg-type]


def test_row_cache_evicts_oldest_and_keeps_recent_rows():
    """Crossing the cap must trim, not clear: a dock near the cap keeps hits."""
    st._ROW_CACHE.clear()
    st._ROW_CACHE_WIDTH = 80
    try:
        for n in range(st._ROW_CACHE_CAP - 1):
            st.task_row(
                _task(task_id=f"n{n}", status="done", duration_ms=1_000),
                width=80,
                now=101.0,
            )
        survivor = st.task_row(
            _task(task_id="survivor", status="done", duration_ms=1_000),
            width=80,
            now=101.0,
        )
        assert len(st._ROW_CACHE) == st._ROW_CACHE_CAP
        # One more finish crosses the cap: the oldest 128 rows are trimmed,
        # not the whole cache.
        st.task_row(
            _task(task_id="trigger", status="done", duration_ms=1_000),
            width=80,
            now=101.0,
        )
        assert len(st._ROW_CACHE) < st._ROW_CACHE_CAP
        again = st.task_row(
            _task(task_id="survivor", status="done", duration_ms=1_000),
            width=80,
            now=101.0,
        )
        assert again is survivor, "a recent row must survive the trim and stay cached"
    finally:
        st._ROW_CACHE.clear()
        st._ROW_CACHE_WIDTH = -1


def test_panel_body_groups_phases_without_reshuffling_members():
    """The one-pass grouping preserves per-phase arrival order."""
    tasks = [
        _task(task_id="t1", label="alpha", status="running", phase_id="p2", started_at=100.0),
        _task(task_id="t2", label="bravo", status="running", phase_id="p1", started_at=101.0),
        _task(task_id="t3", label="charlie", status="done", phase_id="p2", duration_ms=500),
        _task(task_id="t4", label="delta", status="running", phase_id="p2", started_at=102.0),
    ]
    body = st.panel_body(tasks, width=120, now=110.0)
    plain = "\n".join(line.plain for line in body.lines)
    # p2 arrived first: 1 of its 3 members done. p1 second: 0 of 1.
    assert "1/3" in plain
    assert "0/1" in plain
    # The right pane keeps arrival order across phases.
    assert (
        plain.index("alpha") < plain.index("bravo") < plain.index("charlie") < plain.index("delta")
    )


def test_the_summary_counts_done_phases_and_failures():
    tasks = [
        _task(task_id="1", status="done", phase_id="p1"),
        _task(task_id="2", status="running", phase_id="p1"),
        _task(task_id="3", status="failed", phase_id="p2"),
    ]
    assert st.phase_summary(tasks) == (1, 3, 2, 1)

    title = st.panel_title(tasks)
    assert "1/3 done" in title.plain
    assert "2 phases" in title.plain
    assert "1 failed" in title.plain


def test_the_summary_says_one_phase_not_one_phases():
    title = st.panel_title([_task(phase_id="p1")])
    assert "1 phase" in title.plain
    assert "1 phases" not in title.plain


def test_the_summary_of_nothing_is_all_zeros():
    assert st.phase_summary([]) == (0, 0, 0, 0)
    assert "0/0 done" in st.panel_title([]).plain


def test_rows_and_the_header_are_exactly_the_pane_width():
    """Both ends: a ragged column is as wrong as an overlong one."""
    for width in (40, 60, 80, 120):
        task = _task()
        row = st.task_row(task, width=width, now=101.0)
        header = st.table_header(width)
        assert len(row.plain) == width, (width, row.plain)
        assert len(header.plain) == width, (width, header.plain)


def test_every_panel_line_is_exactly_the_panel_width():
    """The composed two-pane body has to tile the width, at every size."""
    tasks = [
        _task(task_id="1", status="done", phase_id="phase-aaa", duration_ms=38_300),
        _task(task_id="2", status="running", phase_id="phase-aaa", started_at=100.0),
        _task(
            task_id="3",
            status="failed",
            phase_id="phase-bbb",
            error="'charmap' codec can't decode byte 0x8f in position 3716",
            duration_ms=33_600,
        ),
    ]
    for width in (40, 59, 60, 80, 120, 200):
        lines = st.panel_lines(tasks, width=width, now=108.3)
        assert lines, width
        for line in lines:
            assert len(line.plain) == width, (width, line.plain)

    wide = [line.plain for line in st.panel_lines(tasks, width=100, now=108.3)]
    assert "Phases" in wide[0]
    assert "TASK" in wide[0]
    assert "MODEL" in wide[0]
    assert "TIME" in wide[0]
    # The pane is dropped on a narrow terminal rather than both being squeezed.
    narrow = [line.plain for line in st.panel_lines(tasks, width=50, now=108.3)]
    assert all("Phases" not in line for line in narrow)


def test_the_panel_shows_the_failure_and_the_two_phases():
    tasks = [
        _task(task_id="1", status="done", phase_id="aaa1", duration_ms=38_300),
        _task(task_id="2", status="running", phase_id="aaa1", started_at=100.0),
        _task(
            task_id="3",
            status="failed",
            phase_id="bbb2",
            label="research: chroma",
            error="charmap",
            duration_ms=33_600,
        ),
    ]
    body = "\n".join(line.plain for line in st.panel_lines(tasks, width=100, now=200.0))
    assert "charmap" in body
    assert "✗" in body
    assert "✓" in body
    # Each phase reports its own progress: the two-task phase is 1/2, the
    # single failed one 0/1.
    assert "1/2" in body
    assert "0/1" in body


def test_a_long_name_is_ellipsised_and_a_short_one_padded():
    short = st.task_row(_task(label="x"), width=80, now=101.0)
    long = st.task_row(_task(label="y" * 200), width=80, now=101.0)
    assert "…" not in short.plain
    assert "y…" in long.plain
    assert len(long.plain) == 80


def test_a_failed_row_carries_its_error_text():
    failed = _task(
        status="failed",
        subagent_type="researcher",
        label="research: chroma",
        error="'charmap' codec can't decode byte 0x8f",
        duration_ms=33600,
    )
    row = st.task_row(failed, width=110, now=999.0)
    assert "✗" in row.plain
    # The label is shown as given: it already opens with its own kind prefix
    # ("research: chroma"), and a matching subagent type on top of one would read as a
    # duplicate — see subagent_tasks.task_row. Earlier this expected the type to be
    # prefixed anyway, which the renderer has not done since it learned to detect one.
    assert "research: chroma" in row.plain
    assert "researcher: research: chroma" not in row.plain
    assert "charmap" in row.plain
    assert "33.6s" in row.plain


def test_glyphs_and_the_model_column():
    running = st.task_row(_task(), width=80, now=101.0)
    done = st.task_row(_task(status="done", duration_ms=38300), width=80, now=101.0)
    assert "●" in running.plain
    assert "Active subagents" in st.panel_title([_task()]).plain
    assert "✓" in done.plain
    assert "—" in running.plain  # an unknown model is shown, not left blank


def test_compacting_subagent_is_labeled_in_its_panel_row():
    row = st.task_row(_task(compacting=True, label="research: docs"), width=100, now=101.0)
    assert "⟳ compacting" in row.plain
    assert "research: docs" in row.plain


def test_a_finished_rows_time_uses_its_duration_and_a_running_one_ages():
    finished = _task(status="done", duration_ms=38300, started_at=1.0)
    running = _task(started_at=100.0)
    assert st.elapsed_for(finished, now=9_999.0) == 38.3
    assert st.elapsed_for(running, now=100.0) == 0.0
    assert st.elapsed_for(running, now=138.3) == pytest.approx(38.3)
    # A row with neither start nor duration is 0, never negative or NaN.
    assert st.elapsed_for(_task(started_at=0.0), now=500.0) == 0.0


def test_elapsed_formatting_at_the_boundary():
    assert st.format_elapsed(38.34) == "38.3s"
    assert st.format_elapsed(60) == "1m 00s"
    assert st.format_elapsed(64.4) == "1m 04s"
    assert st.format_elapsed(3600) == "60m 00s"
    assert st.format_elapsed(-1) == "—"
    assert st.format_elapsed(math.nan) == "—"


def test_the_phases_pane_shows_progress_and_elapsed():
    tasks = [
        _task(task_id="1", status="done", duration_ms=30_000, phase_id="p1"),
        _task(task_id="2", status="running", started_at=100.0, phase_id="p1"),
    ]
    row = st.phase_row("1", tasks, now=108.3)
    assert "1/2" in row.plain
    assert "38.3s" in row.plain  # 30s finished + 8.3s running


# ── preview: what one row is doing ──────────────────────────────────────────


def test_a_click_can_tell_a_task_from_the_phase_beside_it():
    rows = [SubagentTask(task_id="a", phase_id="p1"), SubagentTask(task_id="b", phase_id="p1")]
    wide = st.panel_body(rows, width=100, now=0.0)
    # Line 1 holds phase p1 on the left and task "a" on the right.
    assert (wide.phase_at(1), wide.task_at(1)) == ("p1", "a")
    assert wide.task_at(2) == "b"
    assert wide.task_column == st.PHASE_COLUMN + 1
    assert st.panel_body(rows, width=50, now=0.0).task_column == 0


def test_preview_joins_streamed_text_and_stays_bounded():
    entries: list[tuple[str, str, str]] = []
    for kind, text in [("text", "Read"), ("text", "ing."), ("tool", "grep(x)"), ("error", "✗ no")]:
        st.append_preview(entries, kind, text, "c1" if kind != "text" else "")
    assert entries == [("text", "Reading.", ""), ("tool", "grep(x)", "c1"), ("error", "✗ no", "c1")]
    for i in range(st.MAX_PREVIEW_ENTRIES + 50):
        st.append_preview(entries, "tool", str(i))
    assert len(entries) == st.MAX_PREVIEW_ENTRIES


def test_preview_blocks_fold_each_result_into_its_call():
    entries = [
        ("text", "## Findings\n\n- **two** hits\n", ""),
        # Two calls in flight at once: the results come back in the other order.
        ("tool", "grep(x)", "c1"),
        ("tool", "read(a.py)", "c2"),
        ("tool", "ls()", "c3"),
        ("error", "✗ no such file", "c2"),
        ("result", "✓ 2 matches", "c1"),
        ("result", "orphaned", "gone"),
        ("result", "   ", "blank"),
        ("text", "Done.", ""),
    ]
    blocks = st.preview_blocks(entries)
    assert [(b.kind, b.text) for b in blocks] == [
        ("text", "## Findings\n\n- **two** hits\n"),
        ("tool", "grep(x)"),
        ("tool", "read(a.py)"),
        ("tool", "ls()"),
        ("note", "orphaned"),  # Its call is gone; it stands alone. A blank one is dropped.
        ("text", "Done."),
    ]
    by_call = {b.call_id: b.outcome for b in blocks if b.kind == "tool"}
    assert by_call == {
        "c1": ("result", "✓ 2 matches"),
        "c2": ("error", "✗ no such file"),
        "c3": None,  # Still running.
    }
    # Keys are stable while the list grows, which is what lets the screen update in place.
    grown = st.preview_blocks([*entries, ("tool", "ls()", "c4")])
    assert [b.key for b in grown[: len(blocks)]] == [b.key for b in blocks]


def test_tool_details_keep_arguments_and_bounded_output():
    details: dict[str, st.ToolDetail] = {}
    # A result may arrive before its call is recorded; either one creates the entry.
    st.record_detail(details, "error", "c1", output="x" * (st.MAX_PREVIEW_OUTPUT + 500))
    st.record_detail(details, "tool", "c1", name="grep", args={"pattern": "todo"})
    detail = details["c1"]
    assert (detail.name, detail.args, detail.done, detail.is_error) == (
        "grep",
        {"pattern": "todo"},
        True,
        True,
    )
    assert detail.output.endswith("[output cut for the preview]")
    assert len(detail.output) < st.MAX_PREVIEW_OUTPUT + 100
    st.record_detail(details, "tool", "", name="no id")  # Nothing to key it by.
    assert list(details) == ["c1"]
    for index in range(st.MAX_PREVIEW_ENTRIES + 20):
        st.record_detail(details, "tool", f"n{index}", name="ls")
    assert len(details) == st.MAX_PREVIEW_ENTRIES
    assert "c1" not in details  # The oldest go first.


def test_a_remote_thread_keeps_its_calls_arguments_and_output():
    details = st.remote_details(
        [
            {
                "type": "ai",
                "content": "Checking.",
                "tool_calls": [{"name": "grep", "args": {"pattern": "requests"}, "id": "c1"}],
            },
            {
                "type": "tool",
                "content": [{"type": "text", "text": "Error: bad pattern"}],
                "status": "error",
                "tool_call_id": "c1",
            },
            {"type": "ai", "tool_calls": [{"name": "ls", "args": "oops", "id": "c2"}]},
            "not a message",
        ]
    )
    assert details["c1"].name == "grep"
    assert details["c1"].args == {"pattern": "requests"}
    assert (details["c1"].output, details["c1"].is_error) == ("Error: bad pattern", True)
    assert details["c2"].args == {}
    assert not details["c2"].done
    assert st.remote_details(None) == {}


def test_a_remote_thread_becomes_the_same_preview():
    entries = st.remote_preview(
        [
            {"type": "human", "content": "audit deps"},
            {
                "type": "ai",
                "content": [{"type": "text", "text": "Checking."}],
                "tool_calls": [{"name": "grep", "args": {"pattern": "requests"}, "id": "c1"}],
            },
            {
                "type": "tool",
                "name": "grep",
                "content": "Error: bad pattern",
                "status": "error",
                "tool_call_id": "c1",
            },
            "not a message",
        ]
    )
    assert [kind for kind, _, _ in entries] == ["result", "text", "tool", "error"]
    assert entries[0][1] == "task: audit deps"
    assert "grep" in entries[2][1]
    assert entries[2][2] == entries[3][2] == "c1"
    assert st.remote_preview(None) == []
