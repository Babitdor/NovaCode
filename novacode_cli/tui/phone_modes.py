"""The composer's modes, shown and switched from a paired phone (NovaConnect).

The phone draws whatever is listed here, so a new mode needs no app release. A
change runs the same handler as the terminal's own button, which keeps the two in
step and every rule (Freehand's exclusions, Serena's readiness check) in one place.
Auto-approve is left out on purpose: the phone never loosens approvals here.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from textual.worker import WorkerFailed

from novacode_cli.agents.profiles import AGENT_SUMMARIES
from novacode_cli.commands.lite_mode_handler import STRENGTHS
from novacode_cli.config.nova_config import CAVEMAN_LEVELS, NovaConfig
from novacode_cli.remote.routing import ROOT

if TYPE_CHECKING:
    from novacode_cli.tui.app import NovaApp

#: Modes that rebuild or swap the toolset, so they wait for the turn to end.
BETWEEN_TURNS = frozenset({"agent", "plan", "browser", "serena"})
#: Modes Freehand replaces (the buttons it greys out in the terminal).
FREEHAND_REPLACES = frozenset(
    {"agent", "plan", "prime", "passing", "oracle", "lite", "strength", "code"}
)
#: Session switches: the state flag, then the handler and command that set it.
SWITCHES = {
    "plan": ("plan_mode_enabled", "_run_plan", "/plan"),
    "browser": ("browser_mode_enabled", "_run_browser_use", "/browser-use"),
    "serena": ("serena_mode_enabled", "_run_serena", "/serena"),
    "oracle": ("oracle_enabled", "_run_oracle_mode", "/oracle-mode"),
    "prime": ("prime_enabled", "_run_prime", "/prime"),
    "passing": ("handoff_enabled", "_run_passing", "/passing"),
}
ABOUT = {
    "plan": ("Plan", "Nova investigates and proposes a plan; it edits nothing."),
    "browser": ("Browser", "Web research with the browsers you trust."),
    "serena": ("Serena", "Work through Serena's code tools and your MCP servers only."),
    "oracle": ("Oracle", "Independent scored reviews of Nova's work."),
    "prime": ("Prime", "Deep Work: plan, build and check in stages."),
    "passing": ("Passing", "Save a handoff of the project as Nova works."),
}


def _strength(level: str) -> str:
    name = STRENGTHS[level.removeprefix("wenyan-")]
    return f"{name} · Chinese" if level.startswith("wenyan-") else name


def _about(summary: str) -> str:
    """What an agent is good at: its summary without the role in front."""
    text = summary.split(" · ", 1)[1]
    return text[:1].upper() + text[1:]


def listing(app: NovaApp, sid: str) -> list[dict[str, Any]]:
    """Every mode this session has, with its value and why it is locked, if it is."""
    config = NovaConfig()
    freehand = config.get_freehand_enabled()
    modes: list[dict[str, Any]] = []

    def add(mode: str, label: str, detail: str, value: bool | str, **more: Any) -> None:  # noqa: FBT001
        entry = {"id": mode, "label": label, "detail": detail, "value": value, **more}
        if freehand and mode in FREEHAND_REPLACES:
            entry["locked"] = "Freehand is on. Turn it off to use this."
        elif mode in BETWEEN_TURNS and app._turn_running():
            entry["locked"] = "Nova is working. Change this when the turn ends."
        modes.append(entry)

    # A session tab runs in its own process, which takes none of the per-session modes.
    if sid == ROOT:
        state = app._remote_owner_state()
        add(
            "agent",
            "Agent",
            "Who answers in this session.",
            getattr(state, "agent_profile", None) or "nova",
            scope="session",
            options=[
                {"id": name, "label": name.title(), "detail": _about(summary)}
                for name, summary in AGENT_SUMMARIES.items()
            ],
        )
        for mode, (flag, _handler, _command) in SWITCHES.items():
            add(mode, *ABOUT[mode], getattr(state, flag, False) is True, scope="session")

    style = config.get_compression_mode()
    add(
        "lite",
        "Lite Mode",
        "Shorter replies that use fewer tokens.",
        style,
        scope="computer",
        options=[
            {"id": "off", "label": "Off", "detail": "Normal replies."},
            {"id": "caveman", "label": "Caveman", "detail": "Terse: the answer first, no filler."},
            {"id": "ponytail", "label": "Ponytail", "detail": "The smallest change that works."},
        ],
    )
    if style != "off":
        caveman = style == "caveman"
        add(
            "strength",
            "Lite strength",
            "How far Lite Mode goes.",
            config.get_caveman_level() if caveman else config.get_ponytail_level(),
            scope="computer",
            options=[
                {"id": level, "label": _strength(level), "detail": ""}
                for level in (CAVEMAN_LEVELS if caveman else STRENGTHS)
            ],
        )
    add(
        "code",
        "Code Mode",
        "Nova combines several tool calls in one script.",
        config.get_code_mode_enabled(),
        scope="computer",
    )
    add(
        "freehand",
        "Freehand",
        "One bash tool and self-managed context. Approvals stay on.",
        freehand,
        scope="computer",
    )
    return modes


def _find(modes: list[dict[str, Any]], mode: object) -> dict[str, Any]:
    entry = next((m for m in modes if m["id"] == mode), None)
    if entry is None:
        raise ValueError("That mode is not available in this session.")
    return entry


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
        if mode == "serena" and value:
            from novacode_cli.agents.serena_mode import serena_mcp_ready

            ready, why = await asyncio.to_thread(serena_mcp_ready)
            if not ready:
                raise ValueError(why)
        _flag, handler, command = SWITCHES[mode]
        # "/plan on" would send "on" to Nova as a prompt: bare /plan is its "on".
        argument = "off" if not value else "" if mode == "plan" else "on"
        await getattr(app, handler)(f"{command} {argument}".strip())


async def change(app: NovaApp, sid: str, mode: object, value: object) -> list[dict[str, Any]]:
    """Set one mode to a value the listing offers; returns the listing afterwards."""
    entry = _find(await asyncio.to_thread(listing, app, sid), mode)
    allowed = [o["id"] for o in entry["options"]] if "options" in entry else [True, False]
    if type(value) is not type(entry["value"]) or value not in allowed:
        raise ValueError(f"{entry['label']} has no such setting.")
    if value == entry["value"]:
        return await asyncio.to_thread(listing, app, sid)
    if reason := entry.get("locked"):
        raise ValueError(reason)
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
    if _find(modes, mode)["value"] != value:
        raise ValueError(f"{entry['label']} could not be changed. The terminal says why.")
    return modes
