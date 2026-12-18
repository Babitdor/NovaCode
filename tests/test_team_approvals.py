"""Approval replies are bound to exact calls and current effective policy."""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from novacode_cli.states.Session import Notification, SessionState
from novacode_cli.teams.coordinator import TeamCoordinator
from novacode_cli.teams.models import Identity

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def fixed_policy(monkeypatch: pytest.MonkeyPatch):
    from novacode_cli.security import policy

    known = policy.ApprovalPolicy(
        tool_tiers={"read_file": "allow", "shell": "deny", "write_file": "ask"},
        shell_allow=[],
        shell_deny=[],
        path_allow=[],
        path_deny=[],
        domain_allow=[],
        domain_deny=[],
    )
    monkeypatch.setattr(policy, "get_policy", lambda *_args, **_kwargs: known)


async def setup_worker(tmp_path: Path):
    adapter = AsyncMock()
    adapter.start.return_value.stop.return_value = True
    adapter.start.return_value.request.cwd = tmp_path
    host = TeamCoordinator(tmp_path, Identity("p", "r"), {"default": adapter}, workspace=tmp_path)
    team = await host.request(host.lead, "team_create", {"name": "test"})
    member = await host.spawn(host.lead, "read", team["id"])
    return host, Identity("p", "r", member["id"], team["id"])


async def test_readonly_allowed_but_explicit_deny_survives_auto_approve(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    host.session_state = SessionState(auto_approve=True)
    allowed = await host.authorize(
        member, {"tool": "read_file", "args": {"file_path": "/a"}, "tool_call_id": "read"}
    )
    denied = await host.authorize(
        member, {"tool": "shell", "args": {"command": "rm -rf /"}, "tool_call_id": "deny"}
    )
    assert allowed["allowed"]
    assert not denied["allowed"]
    await host.close()


async def test_user_decision_is_required_and_waiters_are_released(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    state = host.session_state = SessionState()

    def approve(notification: Notification) -> None:
        if notification.action_id:
            state.resolve_approval(notification.action_id, approve=True)

    state._notification_callback = approve
    result = await host.authorize(
        member,
        {
            "tool": "write_file",
            "args": {"file_path": "/a", "content": "approved"},
            "tool_call_id": "w1",
        },
    )
    assert result["allowed"]
    assert not state._pending_approvals
    await host.close()


async def test_cancelled_approval_never_executes_or_leaks_future(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    state = host.session_state = SessionState()
    pending = asyncio.Event()
    state._notification_callback = lambda _: pending.set()
    operation = asyncio.create_task(
        host.authorize(
            member,
            {
                "tool": "write_file",
                "args": {"file_path": "/a"},
                "tool_call_id": "w2",
            },
        )
    )
    await asyncio.wait_for(pending.wait(), timeout=5)
    assert state._pending_approvals
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert not state._pending_approvals
    await host.close()


async def test_explicit_read_ask_is_forwarded_instead_of_implicitly_allowed(tmp_path: Path):
    from novacode_cli.security.policy import get_policy

    host, member = await setup_worker(tmp_path)
    get_policy().tool_tiers["read_file"] = "ask"
    result = await host.authorize(
        member, {"tool": "read_file", "args": {"file_path": "/a"}, "tool_call_id": "r"}
    )
    assert not result["allowed"]  # No parent UI means ask must fail closed.
    await host.close()


async def test_policy_change_invalidates_pending_approval(tmp_path: Path):
    from novacode_cli.security.policy import get_policy

    host, member = await setup_worker(tmp_path)
    state = host.session_state = SessionState()
    pending = asyncio.Event()
    state._notification_callback = lambda _: pending.set()
    request = asyncio.create_task(
        host.authorize(
            member,
            {
                "tool": "write_file",
                "args": {"file_path": "/a", "content": "yes"},
                "tool_call_id": "w",
            },
        )
    )
    await pending.wait()
    get_policy().tool_tiers["write_file"] = "deny"
    for action in list(state._pending_approvals):
        state.resolve_approval(action, approve=True)
    assert not (await request)["allowed"]
    assert not state._pending_approvals
    await host.close()


async def test_stopping_agent_settles_its_pending_approval(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    state = host.session_state = SessionState()
    pending = asyncio.Event()
    state._notification_callback = lambda _: pending.set()
    request = asyncio.create_task(
        host.authorize(
            member,
            {
                "tool": "write_file",
                "args": {"file_path": "/a", "content": "yes"},
                "tool_call_id": "w",
            },
        )
    )
    await pending.wait()
    await host.cancel(host.lead, member.agent)
    result = await asyncio.wait_for(request, timeout=1)
    assert not result["allowed"]
    assert not state._pending_approvals
    await host.close()


async def test_granted_call_id_cannot_authorize_a_second_execution(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    call = {"tool": "read_file", "args": {"file_path": "/a"}, "tool_call_id": "once"}
    assert (await host.authorize(member, call))["allowed"]
    assert not (await host.authorize(member, call))["allowed"]
    await host.close()


async def test_external_write_requires_real_approval_even_in_auto_mode(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    host.session_state = SessionState(auto_approve=True)
    external = tmp_path.parent / "Research" / "report.md"
    result = await host.authorize(
        member,
        {
            "tool": "write_file",
            "args": {"file_path": str(external)},
            "tool_call_id": "outside",
            "write_paths": [str(external)],
        },
    )
    assert not result["allowed"]
    assert "outside the project" in result["reason"]
    await host.close()


async def test_explicit_external_call_approval_is_preserved(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    state = host.session_state = SessionState(auto_approve=True)
    external = tmp_path.parent / "Research" / "report.md"
    notices = []

    def approve(notification: Notification) -> None:
        notices.append(notification)
        state.resolve_approval(notification.action_id, approve=True)

    state._notification_callback = approve
    call = {
        "tool": "write_file",
        "args": {"file_path": str(external)},
        "tool_call_id": "approved-external",
        "write_paths": [str(external)],
    }
    assert (await host.authorize(member, call))["allowed"]
    assert len(notices) == 1
    assert not (await host.authorize(member, call))["allowed"]
    await host.close()


async def test_explicit_path_allow_grants_external_destination(tmp_path: Path):
    from novacode_cli.security.policy import get_policy

    host, member = await setup_worker(tmp_path)
    host.session_state = SessionState(auto_approve=True)
    external = tmp_path.parent / "Research" / "report.md"
    get_policy().path_allow.append(external.as_posix())
    assert (
        await host.authorize(
            member,
            {
                "tool": "write_file",
                "args": {"file_path": str(external)},
                "tool_call_id": "allowed-root",
                "write_paths": [str(external)],
            },
        )
    )["allowed"]
    get_policy().path_deny.append(external.as_posix())
    assert not (
        await host.authorize(
            member,
            {
                "tool": "write_file",
                "args": {"file_path": str(external)},
                "tool_call_id": "denied-root",
                "write_paths": [str(external)],
            },
        )
    )["allowed"]
    await host.close()


async def test_in_project_write_stays_automatic(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    host.session_state = SessionState(auto_approve=True)
    root = host.workspace
    assert (
        await host.authorize(
            member,
            {
                "tool": "write_file",
                "args": {"file_path": "/notes/report.md"},
                "tool_call_id": "inside",
                "write_paths": [str(root / "notes/report.md")],
            },
        )
    )["allowed"]
    await host.close()


async def isolated_worker(tmp_path: Path, *, swarm: bool = False):
    adapter = AsyncMock()
    adapter.start.return_value.stop.return_value = True
    adapter.start.return_value.request.cwd = tmp_path
    host = TeamCoordinator(
        tmp_path, Identity("p", "r"), {"worktree": adapter}, workspace=tmp_path, swarm_enabled=swarm
    )
    team = await host.request(host.lead, "team_create", {"name": "t", "swarm": swarm})
    task = None
    if swarm:
        task = await host.request(
            host.lead,
            "task_create",
            {"team_id": team["id"], "title": "a", "description": "do a"},
        )
    member = await host.spawn(host.lead, "edit", team["id"], mode="worktree")
    return host, adapter, Identity("p", "r", member["id"], team["id"]), task


def write_call(path: Path, call_id: str, tool: str = "write_file") -> dict:
    return {
        "tool": tool,
        "args": {"file_path": str(path)},
        "tool_call_id": call_id,
        "write_paths": [str(path)],
    }


async def test_worktree_worker_edits_its_own_worktree_without_asking(tmp_path: Path):
    host, _adapter, worker, _task = await isolated_worker(tmp_path)
    host.session_state = SessionState()  # No notification channel: a human is unreachable.
    inside = tmp_path / "css" / "tokens.css"
    assert (await host.authorize(worker, write_call(inside, "edit")))["allowed"]
    # Deletes and anything outside the worktree still need a human.
    assert not (await host.authorize(worker, write_call(inside, "rm", "delete")))["allowed"]
    outside = tmp_path.parent / "elsewhere" / "x.md"
    assert not (await host.authorize(worker, write_call(outside, "out")))["allowed"]
    await host.close()


async def test_default_mode_worker_still_asks_for_edits(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    host.session_state = SessionState()
    inside = tmp_path / "notes.md"
    result = await host.authorize(member, write_call(inside, "shared"))
    assert not result["allowed"]  # A shared workspace is the user's real files.
    await host.close()


async def test_refused_approval_blocks_the_task_and_records_why(tmp_path: Path):
    host, adapter, worker, task = await isolated_worker(tmp_path, swarm=True)
    state = host.session_state = SessionState()
    state._notification_callback = lambda n: (
        state.resolve_approval(n.action_id, approve=False) if n.action_id else None
    )
    outside = tmp_path.parent / "elsewhere" / "x.md"
    assert not (await host.authorize(worker, write_call(outside, "refused")))["allowed"]
    event = adapter.start.call_args.args[1]
    await event("idle", {"summary": "All done, tests pass"})  # The worker claims success.
    done = await host.request(host.lead, "task_get", {"task_id": task["id"]})
    assert done["status"] == "blocked"
    assert done["result"]["permission_denials"][0]["reason"] == "rejected"
    assert "write_file" in done["result"]["reason"]
    await host.close()


async def test_reads_inside_the_worktree_never_ask_but_escapes_still_do(tmp_path: Path):
    from novacode_cli.security.policy import get_policy

    host, _adapter, worker, _task = await isolated_worker(tmp_path)
    host.session_state = SessionState()  # No way to reach a human.
    for tool in ("ls", "read_file", "glob"):
        get_policy().tool_tiers.pop(tool, None)  # As with a real policy that never lists reads.

    def read(tool: str, call_id: str, **args: str) -> dict:
        return {"tool": tool, "args": args, "tool_call_id": call_id}

    assert (await host.authorize(worker, read("ls", "a", path="/")))["allowed"]
    assert (await host.authorize(worker, read("read_file", "b", file_path="css/a.css")))["allowed"]
    assert (await host.authorize(worker, read("glob", "c", pattern="**/*.py")))["allowed"]
    assert (await host.authorize(worker, read("read_file", "v", file_path="/toolkit/a.py")))[
        "allowed"
    ]
    # Routes that point outside the worktree are not "inside" it, whatever they look like.
    for route in ("/memories/agent.md", "/skills/x/SKILL.md", "/project-memory/NOVA.md"):
        assert not (await host.authorize(worker, read("read_file", route, file_path=route)))[
            "allowed"
        ]
    if os.name == "nt":  # A real host path; on POSIX a leading slash is virtual.
        outside = str(tmp_path.parent / "elsewhere" / "secret.txt")
        assert not (await host.authorize(worker, read("read_file", "d", file_path=outside)))[
            "allowed"
        ]
    assert not (await host.authorize(worker, read("glob", "e", pattern="../../*")))["allowed"]
    assert not (await host.authorize(worker, read("read_file", "f", file_path="../x")))["allowed"]
    await host.close()


async def test_refusals_the_worker_reports_block_the_task(tmp_path: Path):
    host, adapter, _worker, task = await isolated_worker(tmp_path, swarm=True)
    event = adapter.start.call_args.args[1]
    refused = [
        {"action": "execute npm install", "reason": "needed a human the worker could not reach"}
    ]
    await event("idle", {"summary": "Done", "refused": refused})
    done = await host.request(host.lead, "task_get", {"task_id": task["id"]})
    assert done["status"] == "blocked"
    assert "execute npm install" in done["result"]["reason"]
    await host.close()


async def test_capability_and_policy_refusals_name_the_grant_and_the_rule(tmp_path: Path):
    host, member = await setup_worker(tmp_path)
    host.capabilities["general-purpose"] = {"read_file", "grep"}
    outside = await host.authorize(
        member, {"tool": "write_file", "args": {"file_path": "/a"}, "tool_call_id": "cap"}
    )
    assert not outside["allowed"]
    assert "not granted to this general-purpose worker" in outside["reason"]
    assert "Granted: grep, read_file" in outside["reason"]
    assert "BLOCKED" in outside["reason"]
    host.capabilities.clear()
    denied = await host.authorize(
        member, {"tool": "shell", "args": {"command": "ls"}, "tool_call_id": "deny"}
    )
    assert not denied["allowed"]
    assert denied["reason"].startswith("Denied by policy (")
    assert "hard rule" in denied["reason"]
    await host.close()
