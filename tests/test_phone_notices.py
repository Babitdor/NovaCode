"""What a phone notification says: the type of request, never its content."""

from __future__ import annotations

import json

import pytest

from novacode_cli.remote.notices import (
    action_label,
    action_summary,
    approval_notice,
    channel_for,
)


def prompt(*actions: tuple[str, dict], kind: str = "tool") -> str:
    """An approval prompt as ``remote.approvals`` writes it for the phone."""
    if kind == "plan":
        details = json.dumps({"plan": "Delete the old billing tables"}, indent=2)
        return f"Review plan approval\nDetails 1/1 (JSON):\n```json\n{details}\n```"
    details = json.dumps({"actions": [{"name": n, "args": a} for n, a in actions]}, indent=2)
    return f"Review tool approval\nDetails 1/1 (JSON):\n```json\n{details}\n```"


def test_a_command_approval_says_it_is_a_command_and_not_which():
    title, kind = approval_notice(prompt(("execute", {"command": "rm -rf /secret/place"})))
    assert (title, kind) == ("Approve: run a command", "approval")
    assert "rm" not in title and "secret" not in title


def test_an_argument_called_name_is_content_not_an_action():
    title, _ = approval_notice(prompt(("execute", {"name": "private-customer", "command": "ls"})))
    assert title == "Approve: run a command"


def test_several_actions_are_summarised():
    both = prompt(("execute", {}), ("edit_file", {}))
    assert approval_notice(both)[0] == "Approve: run a command and change files"
    many = prompt(("execute", {}), ("edit_file", {}), ("fetch_url", {}), ("web_search", {}))
    assert approval_notice(many)[0] == "Approve: run a command, change files +2 more"
    same = prompt(("write_file", {}), ("edit_file", {}))
    assert approval_notice(same)[0] == "Approve: change files"


def test_a_plan_is_a_plan_without_its_text():
    title, kind = approval_notice(prompt(kind="plan"))
    assert (title, kind) == ("Plan ready for review", "plan")
    assert "billing" not in title


def test_an_unreadable_request_is_still_an_approval():
    assert approval_notice("something else entirely") == ("Approval needed", "approval")


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("bash", "run a command"),
        ("PowerShell", "run a command"),
        ("mcp__github__create_issue", "use create_issue"),
        ("nova-desktop__COMPOSIO_MULTI_EXECUTE_TOOL", "use your connected apps"),
        ("computer_action", "use the computer"),
        ("x" * 80, "use " + "x" * 40),
    ],
)
def test_tool_names_read_as_phrases(name, label):
    assert action_label(name) == label


def test_no_actions_is_an_empty_summary():
    assert action_summary([]) == ""


def test_requests_are_loud_and_updates_are_quiet():
    for kind in ("approval", "question", "plan", "connect", ""):
        assert channel_for(kind) == "nova"
    for kind in ("done", "failed"):
        assert channel_for(kind) == "nova-updates"
