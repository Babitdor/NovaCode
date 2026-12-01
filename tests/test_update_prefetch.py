"""/update downloads the release before the restart, without touching this installation."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from novacode_cli import updates


@pytest.fixture
def uv_tool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list:
    """A uv tool installation whose receipt asks for extras; records uv's command."""
    (tmp_path / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "novacode-cli", extras = ["voice", "bedrock"] }]\n'
        'python = "3.11"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(updates.shutil, "which", lambda _name: "uv")
    monkeypatch.setattr(
        updates, "detect_installation", lambda: SimpleNamespace(kind="uv-tool", revision="")
    )
    monkeypatch.setattr(updates, "_vcs_requirement", lambda: "")
    calls: list = []

    def run(command: list[str], *, timeout: float, env: dict) -> subprocess.CompletedProcess:
        calls.append((command, env))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("novacode_cli.utils.proc.run_bounded", run)
    return calls


def _release(version: str = "1.2.114") -> updates.UpdateStatus:
    return updates.UpdateStatus(True, "1.2.113", version, release_version=version)


def test_it_installs_the_same_extras_and_python_into_a_scratch_tool_folder(uv_tool: list):
    assert updates.prefetch_update(_release()) is True
    [(command, env)] = uv_tool
    assert command == [
        "uv",
        "tool",
        "install",
        "novacode-cli[voice,bedrock]==1.2.114",
        "--python",
        "3.11",
    ]
    # Never the real tool folder or launchers: the running Nova stays untouched.
    assert "nova-update-" in env["UV_TOOL_DIR"]
    assert "nova-update-" in env["UV_TOOL_BIN_DIR"]


def test_a_failed_download_says_why(uv_tool: list, monkeypatch: pytest.MonkeyPatch):
    def fail(command: list[str], *, timeout: float, env: dict) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, 2, "", "error: network unreachable\n")

    monkeypatch.setattr("novacode_cli.utils.proc.run_bounded", fail)
    with pytest.raises(OSError, match="network unreachable"):
        updates.prefetch_update(_release())


def test_a_download_that_hangs_is_reported(uv_tool: list, monkeypatch: pytest.MonkeyPatch):
    def hang(command: list[str], *, timeout: float, env: dict) -> subprocess.CompletedProcess:
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr("novacode_cli.utils.proc.run_bounded", hang)
    with pytest.raises(OSError, match="took longer"):
        updates.prefetch_update(_release())


@pytest.mark.parametrize("kind", ["source", "package", "git"])
def test_other_installations_download_at_the_restart(
    uv_tool: list, monkeypatch: pytest.MonkeyPatch, kind: str
):
    monkeypatch.setattr(
        updates, "detect_installation", lambda: SimpleNamespace(kind=kind, revision="")
    )
    assert updates.prefetch_update(_release()) is False
    assert uv_tool == []


def test_a_git_revision_is_not_a_version_to_pin(uv_tool: list):
    status = updates.UpdateStatus(True, "abc123", "def456")
    assert updates.prefetch_update(status) is False
    assert uv_tool == []
