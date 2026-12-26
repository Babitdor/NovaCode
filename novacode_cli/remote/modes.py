"""The composer's modes as a paired phone (NovaConnect's mode pill) sees them.

One listing for the terminal (``tui/phone_modes``), a session process and ``nova rc``,
so each offers the same modes under the same rules. The phone draws whatever is
listed here, so a new mode needs no app release. Approvals are one choice
(Manual, Accept edits, Plan), the composer's Shift+Tab cycle, which the phone's
hand button switches.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from novacode_cli.agents.profiles import AGENT_SUMMARIES
from novacode_cli.commands.lite_mode_handler import STRENGTHS
from novacode_cli.config.nova_config import CAVEMAN_LEVELS, NovaConfig

#: Modes that rebuild or swap the toolset, so they wait for the turn to end.
BETWEEN_TURNS = frozenset({"agent", "plan", "browser", "serena"})
#: Modes Freehand replaces (the buttons it greys out in the terminal).
FREEHAND_REPLACES = frozenset(
    {"agent", "plan", "prime", "passing", "oracle", "lite", "strength", "code"}
)
#: Session switches and the session flag each one is.
FLAGS = {
    "plan": "plan_mode_enabled",
    "browser": "browser_mode_enabled",
    "serena": "serena_mode_enabled",
    "oracle": "oracle_enabled",
    "prime": "prime_enabled",
    "passing": "handoff_enabled",
}
ABOUT = {
    "plan": ("Plan", "Nova investigates and proposes a plan; it edits nothing."),
    "browser": ("Browser", "Web research with the browsers you trust."),
    "serena": ("Serena", "Work through Serena's code tools and your MCP servers only."),
    "oracle": ("Oracle", "Independent scored reviews of Nova's work."),
    "prime": ("Prime", "Deep Work: plan, build and check in stages."),
    "passing": ("Passing", "Save a handoff of the project as Nova works."),
}
#: Saved for the whole computer rather than held by a session.
COMPUTER = frozenset({"lite", "strength", "code", "freehand"})
#: The composer's approval states, as Shift+Tab cycles them. Accept edits is auto-approve.
APPROVAL = [
    {"id": "manual", "label": "Manual", "detail": "Nova asks before it edits or runs anything."},
    {"id": "acceptEdits", "label": "Accept edits", "detail": "Nova runs its tools without asking."},
    {"id": "plan", "label": "Plan", "detail": ABOUT["plan"][1]},
]


def approval_of(state: Any) -> str:  # noqa: ANN401 - session proxies
    """Which approval choice a session is on."""
    if getattr(state, "plan_mode_enabled", False) is True:
        return "plan"
    return "acceptEdits" if getattr(state, "auto_approve", False) is True else "manual"


def refuse_approval(current: str, value: str, *, running: bool) -> str | None:
    """Why the approval choice may not move from *current* to *value* now, if it may not."""
    if "plan" not in (current, value):
        return None  # approvals alone change at once, even mid-turn
    if running:
        return "Nova is working. Plan mode changes when the turn ends."
    if value == "plan" and NovaConfig().get_freehand_enabled():
        return "Freehand is on. Turn it off to use Plan mode."
    return None


def _strength(level: str) -> str:
    name = STRENGTHS[level.removeprefix("wenyan-")]
    return f"{name} · Chinese" if level.startswith("wenyan-") else name


def _about(summary: str) -> str:
    """What an agent is good at: its summary without the role in front."""
    text = summary.split(" · ", 1)[1]
    return text[:1].upper() + text[1:]


def session_values(state: Any) -> dict[str, Any]:  # noqa: ANN401 - session proxies
    """A session's own modes, as the listing takes them."""
    values: dict[str, Any] = {mode: getattr(state, flag, False) is True for mode, flag in FLAGS.items()}
    values["agent"] = getattr(state, "agent_profile", None) or "nova"
    values["approval"] = approval_of(state)
    return values


def listing(session: dict[str, Any] | None, *, running: bool) -> list[dict[str, Any]]:
    """Every mode, with its value and why it is locked, if it is.

    *session* is the session's own values (``session_values``); ``None`` lists only
    the computer's, for a session whose modes are not reachable from here.
    """
    config = NovaConfig()
    freehand = config.get_freehand_enabled()
    modes: list[dict[str, Any]] = []

    def add(mode: str, label: str, detail: str, value: bool | str, **more: Any) -> None:  # noqa: FBT001
        entry = {"id": mode, "label": label, "detail": detail, "value": value, **more}
        if freehand and mode in FREEHAND_REPLACES:
            entry["locked"] = "Freehand is on. Turn it off to use this."
        elif mode in BETWEEN_TURNS and running:
            entry["locked"] = "Nova is working. Change this when the turn ends."
        modes.append(entry)

    if session is not None:
        add(
            "agent",
            "Agent",
            "Who answers in this session.",
            session["agent"],
            scope="session",
            options=[
                {"id": name, "label": name.title(), "detail": _about(summary)}
                for name, summary in AGENT_SUMMARIES.items()
            ],
        )
        # Plan is one of the approval choices, not a switch of its own.
        modes.append(
            {
                "id": "approval",
                "label": "Permissions",
                "detail": "How Nova asks before it acts.",
                "value": session["approval"],
                "scope": "session",
                "options": APPROVAL,
            }
        )
        for mode in FLAGS:
            if mode != "plan":
                add(mode, *ABOUT[mode], session[mode], scope="session")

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


def find(modes: list[dict[str, Any]], mode: object) -> dict[str, Any]:
    entry = next((m for m in modes if m["id"] == mode), None)
    if entry is None:
        raise ValueError("That mode is not available in this session.")
    return entry


def choose(modes: list[dict[str, Any]], mode: object, value: object) -> dict[str, Any] | None:
    """The entry to change to *value*; ``None`` if it is set already. Refusals raise."""
    entry = find(modes, mode)
    allowed = [o["id"] for o in entry["options"]] if "options" in entry else [True, False]
    if type(value) is not type(entry["value"]) or value not in allowed:
        raise ValueError(f"{entry['label']} has no such setting.")
    if value == entry["value"]:
        return None
    if reason := entry.get("locked"):
        raise ValueError(reason)
    return entry


async def set_computer(mode: str, value: bool | str) -> None:  # noqa: FBT001
    """Save one of the computer's modes, without a terminal to show it."""
    from novacode_cli.commands.lite_mode_handler import handle_lite_mode_command

    config = NovaConfig()
    if mode == "code":
        await asyncio.to_thread(config.set_code_mode_enabled, value)
    elif mode == "freehand":
        await asyncio.to_thread(config.set_freehand_enabled, value)
    else:
        style = value if mode == "lite" else f"{config.get_compression_mode()} {value}"
        await asyncio.to_thread(handle_lite_mode_command, style)


async def set_session(state: Any, mode: str, value: bool | str) -> None:  # noqa: ANN401, FBT001
    """Change one of a session's own modes, as NovaDesk's composer does headless."""
    from novacode_cli.commands.handoff_handler import handle_passing_command
    from novacode_cli.commands.prime_handler import handle_prime_command

    word = "on" if value else "off"
    if mode == "approval":
        state.auto_approve = False  # before Plan, as Shift+Tab does
        await set_session(state, "plan", value == "plan")
        state.auto_approve = value == "acceptEdits"
    elif mode == "agent":
        state.browser_mode_enabled = False
        state.serena_mode_enabled = False
        state.agent_profile = value
    elif mode == "serena" and value:
        from novacode_cli.agents.serena_mode import serena_mcp_ready

        ready, why = await asyncio.to_thread(serena_mcp_ready)
        if not ready:
            raise ValueError(why)
        state.serena_mode_enabled = True
    elif mode == "plan" and value:
        state.plan_mode_enabled = True
        state.plan_content = state.approved_plan_content = None  # as /plan: earlier approvals expire
    elif mode == "plan":
        state.plan_mode_enabled = False
        with contextlib.suppress(Exception):
            state.clear_plan_agent()
    elif mode == "passing":
        handle_passing_command(state, word)
    elif mode == "prime":
        handle_prime_command(state, word)
    else:
        setattr(state, FLAGS[mode], value)
