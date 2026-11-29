"""File access outside the workspace and saved trust always asks the owner.

Directory trust is granted only by the workspace-approval screen and
``nova paths approve``. No silent branch — auto-approve, ``--allowed-tools``, or
a session "always allow" rule — may answer a call that reaches outside it.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from novacode_cli import path_approval
from novacode_cli.hitl.interrupts import get_interrupt_configs
from novacode_cli.security import session_allow
from novacode_cli.security.rule_synthesis import ProposedRule
from novacode_cli.ui.hitl_approval import evaluate_tool_actions


@pytest.fixture(autouse=True)
def isolated_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A temp workspace with a clean policy cache and no session grants."""
    from novacode_cli.config.config import settings
    from novacode_cli.config.nova_config import NovaConfig
    from novacode_cli.security import policy

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    served_saved = set(path_approval._SERVED_WORKSPACES)
    path_approval._SERVED_WORKSPACES.clear()
    monkeypatch.setattr(settings, "project_root", workspace)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(policy, "_read_json", lambda _path: {})
    monkeypatch.setattr(policy, "_CACHED_POLICY", policy.load_policy(workspace))
    monkeypatch.setattr(NovaConfig, "get_auto_approve_decisions_enabled", lambda _self: False)
    session_allow.reset_session_allow()
    yield workspace
    session_allow.reset_session_allow()
    path_approval._SERVED_WORKSPACES.clear()
    path_approval._SERVED_WORKSPACES.update(served_saved)


def _outside(tmp_path: Path) -> Path:
    directory = tmp_path / "outside"
    directory.mkdir()
    target = directory / "secret.txt"
    target.write_text("private", encoding="utf-8")
    return target


def test_read_outside_workspace_requires_approval(isolated_workspace: Path, tmp_path: Path):
    target = _outside(tmp_path)
    assert path_approval.requires_path_approval("read_file", {"file_path": str(target)})
    inside = isolated_workspace / "notes.md"
    assert not path_approval.requires_path_approval("read_file", {"file_path": str(inside)})


def test_auto_approve_cannot_answer_outside_access(tmp_path: Path):
    target = _outside(tmp_path)
    decisions = evaluate_tool_actions(
        {"action_requests": [{"name": "read_file", "args": {"file_path": str(target)}}]},
        SimpleNamespace(auto_approve=True),
    )
    assert decisions == [None]


def test_allowed_tools_cannot_answer_outside_access(tmp_path: Path):
    target = _outside(tmp_path)
    decisions = evaluate_tool_actions(
        {"action_requests": [{"name": "write_file", "args": {"file_path": str(target)}}]},
        SimpleNamespace(auto_approve=False, headless_allowed_tools={"write_file"}),
    )
    assert decisions == [None]


def test_session_allow_cannot_answer_outside_access(tmp_path: Path):
    target = _outside(tmp_path)
    session_allow.get_session_allow().add(
        ProposedRule("tool", "read_file", "Allow read_file", "read_file")
    )
    decisions = evaluate_tool_actions(
        {"action_requests": [{"name": "read_file", "args": {"file_path": str(target)}}]},
        SimpleNamespace(auto_approve=False),
    )
    assert decisions == [None]


def test_hard_denial_stays_authoritative_outside(tmp_path: Path):
    ssh_key = tmp_path / ".ssh" / "id_rsa"
    ssh_key.parent.mkdir()
    ssh_key.write_text("secret", encoding="utf-8")
    decisions = evaluate_tool_actions(
        {"action_requests": [{"name": "write_file", "args": {"file_path": str(ssh_key)}}]},
        SimpleNamespace(auto_approve=True),
    )
    assert decisions[0]["type"] == "reject"


def test_outside_read_of_secret_path_asks_rather_than_silently_denying(tmp_path: Path):
    ssh_key = tmp_path / ".ssh" / "id_rsa"
    ssh_key.parent.mkdir()
    ssh_key.write_text("secret", encoding="utf-8")
    decisions = evaluate_tool_actions(
        {"action_requests": [{"name": "read_file", "args": {"file_path": str(ssh_key)}}]},
        SimpleNamespace(auto_approve=True),
    )
    assert decisions == [None]


def test_inside_workspace_write_keeps_normal_auto_approval(isolated_workspace: Path):
    decisions = evaluate_tool_actions(
        {
            "action_requests": [
                {
                    "name": "write_file",
                    "args": {"file_path": str(isolated_workspace / "new.py")},
                }
            ]
        },
        SimpleNamespace(auto_approve=True),
    )
    assert decisions == [{"type": "approve"}]


def test_saved_trusted_directory_needs_no_prompt(tmp_path: Path):
    trusted = tmp_path / "trusted"
    (trusted / "nested").mkdir(parents=True)
    target = trusted / "nested" / "file.txt"
    target.write_text("x", encoding="utf-8")
    path_approval.PathApprovalManager().approve_path(trusted, recursive=True)
    assert not path_approval.requires_path_approval("read_file", {"file_path": str(target)})
    assert not path_approval.requires_path_approval("write_file", {"file_path": str(target)})


def test_nova_data_and_skill_directories_are_pre_approved():
    from novacode_cli.config.config import HOME_DIR, settings

    memory_file = HOME_DIR / "agents" / "nova-agent" / "agent.md"
    memory_file.parent.mkdir(parents=True, exist_ok=True)
    memory_file.write_text("note", encoding="utf-8")
    assert not path_approval.requires_path_approval(
        "write_memory", {"memory_type": "user", "content": "note"}
    )
    assert not path_approval.requires_path_approval("write_file", {"file_path": str(memory_file)})
    skill_file = settings.get_global_claude_skills_dir() / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_text("# skill", encoding="utf-8")
    assert not path_approval.requires_path_approval("read_file", {"file_path": str(skill_file)})


def test_read_memory_outside_is_gated():
    # A non-"/" path is taken literally by read_memory; on POSIX a "/"-rooted
    # path is virtual, so a relative escape is the portable outside case.
    assert path_approval.requires_path_approval(
        "read_memory", {"path": "../outside-memory-notes.md"}
    )
    assert not path_approval.requires_path_approval("read_memory", {"memory_type": "user"})


def test_registered_agent_workspace_is_approved(tmp_path: Path):
    served = tmp_path / "granted"
    served.mkdir()
    (served / "a.txt").write_text("x", encoding="utf-8")
    path_approval.register_workspace_root(served)
    try:
        assert not path_approval.requires_path_approval(
            "read_file", {"file_path": str(served / "a.txt")}
        )
    finally:
        path_approval._SERVED_WORKSPACES.discard(served.resolve())


def test_background_agent_workspace_env_is_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    served = tmp_path / "background"
    served.mkdir()
    (served / "a.py").write_text("x", encoding="utf-8")
    monkeypatch.setenv("NOVA_WORKSPACE_ROOT", str(served))
    assert not path_approval.requires_path_approval(
        "read_file", {"file_path": str(served / "a.py")}
    )


def test_scratchpad_is_pre_approved():
    from novacode_cli.sessions import scratchpad

    info = scratchpad.provision("outside-approval-test")
    assert info is not None
    try:
        target = info.host_path / "draft.md"
        target.write_text("x", encoding="utf-8")
        assert not path_approval.requires_path_approval("write_file", {"file_path": str(target)})
    finally:
        scratchpad.cleanup("outside-approval-test")


@pytest.mark.parametrize(
    ("tool_name", "args_key"),
    [("ls", "path"), ("glob", "path"), ("grep", "path"), ("edit_file", "file_path")],
)
def test_every_file_tool_is_gated(tmp_path: Path, tool_name: str, args_key: str):
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    args = {args_key: str(outside)}
    if tool_name in {"glob", "grep"}:
        args["pattern"] = "x"
    assert path_approval.requires_path_approval(tool_name, args)


def test_read_tools_stay_gated_even_when_policy_allows_them():
    from novacode_cli.security import policy

    policy._CACHED_POLICY.tool_tiers["read_file"] = "allow"
    assert "read_file" in get_interrupt_configs()


def test_glob_pattern_cannot_reach_outside(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "secret.txt"
    target.write_text("x", encoding="utf-8")
    assert path_approval.requires_path_approval(
        "glob", {"pattern": str(target), "path": "/"}
    )


def test_read_tools_interrupt_only_outside_workspace(isolated_workspace: Path, tmp_path: Path):
    configs = get_interrupt_configs()
    for name in ("read_file", "ls", "glob", "grep", "read_memory"):
        assert name in configs
    predicate = configs["read_file"]["when"]

    outside = _outside(tmp_path)
    assert predicate(
        SimpleNamespace(tool_call={"name": "read_file", "args": {"file_path": str(outside)}})
    )
    inside = isolated_workspace / "notes.md"
    assert not predicate(
        SimpleNamespace(tool_call={"name": "read_file", "args": {"file_path": str(inside)}})
    )


@pytest.mark.skipif(sys.platform != "win32", reason="virtual '/' paths are Windows-only")
def test_virtual_path_is_workspace_relative():
    assert not path_approval.requires_path_approval(
        "read_file", {"file_path": "/novacode_cli/main.py"}
    )


def test_filesystem_root_is_the_virtual_workspace_root():
    assert not path_approval.requires_path_approval("ls", {"path": "/"})


def test_real_graph_skips_inside_reads_and_pauses_outside(
    isolated_workspace: Path, tmp_path: Path
):
    from langchain.agents import create_agent
    from langchain.agents.middleware import HumanInTheLoopMiddleware
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import InMemorySaver

    executed: list[str] = []

    @tool
    def read_file(file_path: str) -> str:
        """Read a file from disk."""
        executed.append(file_path)
        return "contents"

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, _tools: list, **_kwargs: object) -> Model:
            return self

    def run(path: str, thread: str) -> dict:
        agent = create_agent(
            Model(
                responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {"name": "read_file", "args": {"file_path": path}, "id": "read"}
                        ],
                    ),
                    AIMessage(content="done"),
                ]
            ),
            tools=[read_file],
            middleware=[HumanInTheLoopMiddleware(interrupt_on=get_interrupt_configs())],
            checkpointer=InMemorySaver(),
        )
        return agent.invoke(
            {"messages": [("user", "read it")]},
            {"configurable": {"thread_id": thread}},
        )

    inside = str(isolated_workspace / "notes.md")
    run(inside, "inside")
    assert executed == [inside]

    outside = str(_outside(tmp_path))
    result = run(outside, "outside")
    assert "__interrupt__" in result
    requests = result["__interrupt__"][0].value["action_requests"]
    assert [request["name"] for request in requests] == ["read_file"]
    assert outside not in executed
