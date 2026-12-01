"""Every way of turning auto-approve on must stick.

/auto-approve, Shift+Tab and an approval prompt's "Approve all" all go through
NovaApp._apply_auto_approve. Before, only /auto-approve did: the other two left
a child pane's worker asking, and let the end of a plan run or /remote stop put
the old value back.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from novacode_cli.tui.app import NovaApp
from tests.test_plan_auto_scope import _stub


def _app(state, panes=(), *, reachable=True):
    calls = []

    class _Supervisor:
        async def set_auto_approve(self, sid, *, enabled):
            calls.append((sid, enabled))
            return reachable

    app = SimpleNamespace(
        session_state=state,
        _panes=list(panes),
        _active_pane=None,
        _plan_scoped_auto_approve=False,
        _status_tail="x",
        _supervisor=lambda: _Supervisor(),
        _update_mode_badge=lambda *a: None,
        _refresh_status=lambda: None,
    )
    return app, calls


def test_approve_all_during_a_plan_run_survives_the_end_of_the_plan():
    stub, ran = _stub("# Plan\n1. do it", auto_approve=True, scoped=True)
    stub._supervisor = None
    stub._panes = []
    stub._active_pane = None
    stub._update_mode_badge = lambda *a: None
    stub._refresh_status = lambda: None
    # "Approve all" on a tool prompt while the plan runs.
    assert asyncio.run(NovaApp._apply_auto_approve(stub, stub.session_state, True))
    asyncio.run(NovaApp._maybe_run_approved_plan(stub))
    assert ran
    assert stub.session_state.auto_approve is True


def test_approve_all_in_a_child_pane_reaches_its_worker():
    child_state = SimpleNamespace(auto_approve=False)
    child = SimpleNamespace(kind="child", sid="s2", state={"session_state": child_state})
    # The child's prompt runs with its state swapped in and no pane passed.
    app, calls = _app(child_state, [child])
    assert asyncio.run(NovaApp._apply_auto_approve(app, child_state, True))
    assert calls == [("s2", True)]
    assert child_state.auto_approve is True


def test_an_unreachable_worker_leaves_the_local_flag_alone():
    child_state = SimpleNamespace(auto_approve=False)
    child = SimpleNamespace(kind="child", sid="s2", state={"session_state": child_state})
    app, _ = _app(child_state, [child], reachable=False)
    assert not asyncio.run(NovaApp._apply_auto_approve(app, child_state, True))
    assert child_state.auto_approve is False


def test_remote_stop_keeps_auto_approve_turned_on_during_the_remote_session():
    state = SimpleNamespace(auto_approve=False, _pre_remote_auto_approve=False)
    app, _ = _app(state)
    assert asyncio.run(NovaApp._apply_auto_approve(app, state, True))
    assert state._pre_remote_auto_approve is True  # what /remote stop restores


def test_the_main_session_needs_no_worker():
    state = SimpleNamespace(auto_approve=False)
    app, calls = _app(state)
    assert asyncio.run(NovaApp._apply_auto_approve(app, state, True))
    assert calls == []
    assert state.auto_approve is True
    assert app._plan_scoped_auto_approve is False


def test_a_remote_turn_does_not_restore_auto_approve_when_it_ends():
    # The turn used to write back the value from its start, undoing an
    # "Approve all" given during the turn.
    import inspect

    from novacode_cli.remote import processor

    assert "_prev_auto_approve" not in inspect.getsource(processor)
