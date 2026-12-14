"""Words for a phone notification: what type of request it is and what kind of action.

A notification crosses Expo's push servers, so it names the type ("Approve: run a
command") and never the content (the command, a path, the question itself). NovaDesk
words its notifications the same way.
"""

from __future__ import annotations

import re

#: Tool names as phrases; an unknown tool is named as it is.
LABELS = {
    **dict.fromkeys(
        ("execute", "shell", "bash", "powershell", "run_shell_command"), "run a command"
    ),
    **dict.fromkeys(
        ("write_file", "edit_file", "multiedit", "apply_patch", "notebookedit"), "change files"
    ),
    **dict.fromkeys(("fetch_url", "webfetch", "web_fetch"), "open a web page"),
    **dict.fromkeys(("web_search", "websearch"), "search the web"),
    **dict.fromkeys(("task", "start_async_task", "summon_agent", "agent"), "start a helper agent"),
    **dict.fromkeys(
        ("computer_action", "computer_save_file", "computer_screenshot"), "use the computer"
    ),
}

#: The notification kinds that are updates, not requests: they get the quiet channel.
UPDATES = frozenset({"done", "failed"})

# json.dumps(indent=2) puts an action's own name at six spaces; an argument called
# "name" is deeper, and is content.
_ACTION_NAME = re.compile(r'^ {6}"name": "([^"]+)"', re.MULTILINE)
_NO_NAME = "an action"


def action_label(name: str) -> str:
    """A tool's name as a phrase (``mcp__server__tool`` reads as ``tool``)."""
    tool = name.rsplit("__", 1)[-1]
    lower = tool.lower()
    if lower in LABELS:
        return LABELS[lower]
    if lower.startswith("composio_"):
        return "use your connected apps"
    return f"use {tool[:40]}"


def action_summary(names: list[str]) -> str:
    """``run a command``, ``run a command and change files``, ``a, b +2 more``."""
    labels = list(dict.fromkeys(action_label(name) for name in names))
    if len(labels) <= 2:  # noqa: PLR2004 - two read as a sentence, more as a list
        return " and ".join(labels)
    return f"{labels[0]}, {labels[1]} +{len(labels) - 2} more"


def approval_notice(prompt: str) -> tuple[str, str]:
    """The title and kind for an approval card's prompt (``remote.approvals`` writes it)."""
    if "Review plan approval" in prompt:
        return "Plan ready for review", "plan"
    summary = action_summary(_ACTION_NAME.findall(prompt))
    return (f"Approve: {summary}" if summary else "Approval needed"), "approval"


def channel_for(kind: str) -> str:
    """Needs-you notices are loud, updates quiet, so a phone can mute one and keep the other."""
    return "nova-updates" if kind in UPDATES else "nova"
