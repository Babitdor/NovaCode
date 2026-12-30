"""/update downloads the release before the restart, without touching this installation."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from novacode_cli import updates
from novacode_cli.update_ui import CommandFailed

#: What uv 0.8 prints, piped, while it installs (sizes only for large packages).
UV_OUTPUT = [
    "Resolved 90 packages in 1.03s",
    "Downloading torch (300MiB)",
    "Downloading pygments (100MiB)",
    " Downloading pygments",
    " Downloaded torch",
    "Prepared 90 packages in 40s",
    "Installed 90 packages in 2s",
]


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

    def run(command: list[str], meter, *, timeout: float, env: dict) -> str:
        calls.append((command, env))
        for line in UV_OUTPUT:
            meter.line(line + chr(10))
        return ""

    monkeypatch.setattr(updates, "run_command", run)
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
        f"{sys.version_info[0]}.{sys.version_info[1]}",  # the Python Nova runs on
        "--refresh-package",
        "novacode-cli",  # a release minutes old is not in uv's cached version list
    ]
    # Never the real tool folder or launchers: the running Nova stays untouched.
    assert "nova-update-" in env["UV_TOOL_DIR"]
    assert "nova-update-" in env["UV_TOOL_BIN_DIR"]


def test_a_failed_download_says_why(uv_tool: list, monkeypatch: pytest.MonkeyPatch):
    def fail(command: list[str], meter, *, timeout: float, env: dict) -> str:
        raise CommandFailed(2, command, output="error: network unreachable\n")

    monkeypatch.setattr(updates, "run_command", fail)
    with pytest.raises(OSError, match="network unreachable"):
        updates.prefetch_update(_release())


def test_a_download_that_hangs_is_reported(uv_tool: list, monkeypatch: pytest.MonkeyPatch):
    def hang(command: list[str], meter, *, timeout: float, env: dict) -> str:
        raise CommandFailed(-9, command, output=f"Resolved 1 package{chr(10)}Timed out after {timeout:.0f}s")

    monkeypatch.setattr(updates, "run_command", hang)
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


def test_progress_follows_the_bytes_uv_announces():
    def at(count: int) -> tuple[float, str]:
        return updates.download_progress(UV_OUTPUT[:count])

    assert at(0) == (0.02, "Resolving packages")
    assert at(3) == (0.1, "Downloading 0.0 of 400.0 MB")
    assert at(4) == (0.1 + 0.85 / 4, "Downloading 100.0 of 400.0 MB")
    assert at(5)[0] == 0.95
    assert at(7) == (1.0, "Downloaded")


def test_the_caller_sees_each_step(uv_tool: list):
    seen: list[float] = []
    updates.prefetch_update(_release(), on_progress=lambda fraction, _label: seen.append(fraction))
    assert seen == sorted(seen) and seen[-1] == 1.0
