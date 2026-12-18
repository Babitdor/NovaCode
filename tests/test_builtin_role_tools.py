"""A role that says it is read-only must lack the tools to write, not just the instruction."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from novacode_cli.agents import agent_file
from novacode_cli.agents.agent_file import FilesystemToolFilter, agent_tools, filesystem_allowlist
from novacode_cli.agents.async_agents import _specialist

BUILTIN = Path(agent_file.__file__).parent / "default_subagents" / "builtin"
WRITERS = {"write_file", "edit_file", "delete", "execute"}
CLAIMS_READ_ONLY = re.compile(
    r"read-only|do not (?:create|edit|modify|write)|never edit|only reads", re.IGNORECASE
)
EXPECTED_READ_ONLY = {
    "bug-investigation-agent",
    "performance-audit-agent",
    "plan-scout-agent",
    "security-audit-agent",
    "test-runner-agent",
}


def _read_only_roles() -> dict[str, str]:
    texts = {path.stem: path.read_text(encoding="utf-8") for path in sorted(BUILTIN.glob("*.md"))}
    return {name: text for name, text in texts.items() if CLAIMS_READ_ONLY.search(text)}


def test_the_roles_we_know_claim_read_only_are_found():
    assert set(_read_only_roles()) >= EXPECTED_READ_ONLY


@pytest.mark.parametrize("name", sorted(_read_only_roles()))
def test_a_role_that_claims_read_only_has_no_write_or_shell_tool(name: str):
    allowed = filesystem_allowlist(agent_tools(_read_only_roles()[name]))
    assert allowed is not None, f"{name} says read-only but keeps every file and shell tool"
    assert not allowed & WRITERS, f"{name} says read-only but can use {sorted(allowed & WRITERS)}"
    assert allowed >= {"read_file", "grep"}  # Read-only must not mean blind.


def test_a_background_specialist_gets_the_file_filter(monkeypatch: pytest.MonkeyPatch):
    seen: dict[str, list] = {}
    monkeypatch.setattr(
        _specialist.deepagents,
        "create_deep_agent",
        lambda **kwargs: seen.setdefault("middleware", kwargs["middleware"]),
    )
    monkeypatch.setattr(_specialist, "build_async_agent_model", object)
    monkeypatch.setattr(_specialist, "background_context_middleware", list)
    from novacode_cli.skills import libraries

    monkeypatch.setattr(libraries, "background_library", lambda *_a, **_k: object())
    tools = ["ls", "read_file", "glob", "grep"]
    _specialist.build_specialist_graph("auditor", {"prompt": "x", "tools": tools})
    filters = [m for m in seen["middleware"] if isinstance(m, FilesystemToolFilter)]
    assert len(filters) == 1
    # `task` is blocked too: its helper agent has every file tool.
    assert filters[0]._blocked >= {"write_file", "edit_file", "delete", "execute", "task"}

    seen.clear()
    _specialist.build_specialist_graph("general", {"prompt": "x", "tools": []})
    assert not any(isinstance(m, FilesystemToolFilter) for m in seen["middleware"])
