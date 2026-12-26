"""The composer's modes, switched from a paired phone (NovaConnect) in the terminal.

What is listed comes from ``remote.modes``, shared with ``nova rc``. A change here runs
the same handler as the terminal's own button, which keeps the two in step and every
rule (Freehand's exclusions, Serena's readiness check) in one place.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from textual.worker import WorkerFailed

from novacode_cli.remote import modes as shared
from novacode_cli.remote.routing import ROOT

if TYPE_CHECKING:
    from novacode_cli.tui.app import NovaApp

#: The terminal's handler and command for each session switch.
HANDLERS = {
    "plan": ("_run_plan", "/plan"),
    "browser": ("_run_browser_use", "/browser-use"),
    "serena": ("_run_serena", "/serena"),
    "oracle": ("_run_oracle_mode", "/oracle-mode"),
    "prime": ("_run_prime", "/prime"),
    "passing": ("_run_passing", "/passing"),
}


def listing(app: NovaApp, sid: str) -> list[dict[str, Any]]:
    """Every mode this session has, with its value and why it is locked, if it is."""
    # A session tab runs in its own process, which takes none of the per-session modes.
    values = shared.session_values(app._remote_owner_state()) if sid == ROOT else None
    return shared.listing(values, running=app._turn_running())


async def _apply(app: NovaApp, mode: str, value: bool | str) -> None:  # noqa: FBT001
    if mode == "code":
        await app._set_code_mode(value)
    elif mode == "freehand":
        await app._set_freehand(value)
    elif mode == "lite":
        await app._run_lite_mode(f"/lite-mode {value}")
    elif mode == "strength":
        await app._run_lite_mode(f"/lite-mode {app._compression_mode} {value}")
    else:
        # These handlers act on the visible session: bring the main one up, as a prompt does.
        root = app._root_pane
        if app._active_pane is not root:
            await app._switch_to(root)
            if app._active_pane is not root:
                raise ValueError("The terminal is busy switching tabs. Try again.")
        if mode == "agent":
            app._set_agent_profile(value)
            return
        if mode == "approval":
            await _approval(app, str(value))
            return
        if mode == "serena" and value:
            from novacode_cli.agents.serena_mode import serena_mcp_ready

            ready, why = await asyncio.to_thread(serena_mcp_ready)
            if not ready:
                raise ValueError(why)
        handler, command = HANDLERS[mode]
        # "/plan on" would send "on" to Nova as a prompt: bare /plan is its "on".
        argument = "off" if not value else "" if mode == "plan" else "on"
        await getattr(app, handler)(f"{command} {argument}".strip())


async def _approval(app: NovaApp, value: str) -> None:
    """Manual, Accept edits or Plan, through the same handlers as Shift+Tab."""
    state = app.session_state
    if why := shared.refuse_approval(shared.approval_of(state), value, running=app._turn_running()):
        raise ValueError(why)
    if value != "acceptEdits" and not await app._apply_auto_approve(state, enabled=False):
        raise ValueError("Could not reach this session.")
    plan = value == "plan"
    if plan != (getattr(state, "plan_mode_enabled", False) is True):
        await app._run_plan("/plan" if plan else "/plan off")
    if value == "acceptEdits" and not await app._apply_auto_approve(state, enabled=True):
        raise ValueError("Could not reach this session.")


async def change(app: NovaApp, sid: str, mode: object, value: object) -> list[dict[str, Any]]:
    """Set one mode to a value the listing offers; returns the listing afterwards."""
    entry = shared.choose(await asyncio.to_thread(listing, app, sid), mode, value)
    if entry is None:
        return await asyncio.to_thread(listing, app, sid)
    # As a worker of the app: the bridge's own task is outside Textual's context.
    worker = app.run_worker(
        _apply(app, entry["id"], value), group="phone_modes", exit_on_error=False
    )
    try:
        await worker.wait()
    except WorkerFailed as failed:
        if isinstance(failed.error, (OSError, ValueError)):
            raise ValueError(str(failed.error)) from None
        raise ValueError(f"{entry['label']} could not be changed.") from failed
    modes = await asyncio.to_thread(listing, app, sid)
    if shared.find(modes, mode)["value"] != value:
        raise ValueError(f"{entry['label']} could not be changed. The terminal says why.")
    return modes
