"""NovaDesk bots: one retained computer per bot, a pipe `/computer`, Library export."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from novacode_cli.commands import computer_handler
from novacode_cli.computer import runtime
from novacode_cli.computer.persistent import PersistentComputer
from novacode_cli.tools.computer_tools import build_computer_tools, library_name


@pytest.fixture(autouse=True)
def _fresh_registry(monkeypatch):
    monkeypatch.setattr(runtime, "_computers", {})


def test_bot_id_binds_one_retained_computer_across_sessions(monkeypatch, tmp_path):
    monkeypatch.setattr("novacode_cli.config.config.HOME_DIR", tmp_path)
    monkeypatch.setenv("NOVA_COMPUTER_ID", "bot-7")
    first = runtime.get_computer("session-a")
    assert isinstance(first, PersistentComputer)
    assert runtime.get_computer("session-b") is first
    assert first.manifest == tmp_path / "computers" / "bot-7.json"
    assert first.owner == "bot-7"


@pytest.mark.parametrize("bad", ["../x", "Bot", "a b", "x" * 65])
def test_bot_id_is_validated(monkeypatch, bad):
    monkeypatch.setenv("NOVA_COMPUTER_ID", bad)
    with pytest.raises(runtime.ComputerError):
        runtime.get_computer("s")


def test_without_bot_id_computers_stay_session_scoped(monkeypatch):
    monkeypatch.delenv("NOVA_COMPUTER_ID", raising=False)
    assert runtime.get_computer("a") is not runtime.get_computer("b")


class FakeComputer:
    def __init__(self):
        self.calls = []

    async def call(self, operation, **arguments):
        self.calls.append(operation)
        if operation == "read_file":
            return b"report"
        return {"phase": "starting" if "start" in self.calls else "stopped"}

    def preview_url(self):
        return "http://127.0.0.1:1/?token=t"


async def test_computer_command_reports_json_status_and_preview(monkeypatch):
    fake = FakeComputer()
    monkeypatch.setattr(runtime, "get_computer", lambda _sid: fake)
    assert await computer_handler.computer_command("status", "s") == {"phase": "stopped"}
    started = await computer_handler.computer_command("start", "s")
    assert started["preview_url"].startswith("http://127.0.0.1")
    assert "start" in fake.calls
    assert (await computer_handler.computer_command("return", "s"))["phase"]
    assert fake.calls[-1] == "return_control"
    assert "error" in await computer_handler.computer_command("reboot", "s")


async def test_computer_command_is_registered_for_pipe(monkeypatch):
    from novacode_cli.commands import build_command_registry

    fake = FakeComputer()
    monkeypatch.setattr(runtime, "get_computer", lambda _sid: fake)
    printed = []
    monkeypatch.setattr(
        "novacode_cli.config.config.console.print", lambda text, **_kw: printed.append(text)
    )
    handler = build_command_registry().get("computer")
    ctx = SimpleNamespace(cmd_args="status", sandbox_id=None, session_state=SimpleNamespace())
    assert await handler(ctx) is True
    assert json.loads(printed[-1]) == {"phase": "stopped"}


def test_library_names_never_escape_and_never_overwrite(tmp_path):
    assert library_name("/home/u/report.pdf", tmp_path) == tmp_path / "report.pdf"
    (tmp_path / "report.pdf").write_bytes(b"x")
    assert library_name("/tmp/report.pdf", tmp_path) == tmp_path / "report (2).pdf"
    assert library_name("/tmp/a:b?.txt", tmp_path).parent == tmp_path
    with pytest.raises(runtime.ComputerError):
        library_name("/tmp/..", tmp_path)


async def test_save_file_tool_only_with_a_library(monkeypatch, tmp_path):
    fake = FakeComputer()
    monkeypatch.setattr("novacode_cli.tools.computer_tools.get_computer", lambda _sid: fake)
    monkeypatch.delenv("NOVA_BOT_LIBRARY", raising=False)
    assert "computer_save_file" not in {t.name for t in build_computer_tools("s")}
    monkeypatch.setenv("NOVA_BOT_LIBRARY", str(tmp_path / "lib"))
    save = next(t for t in build_computer_tools("s") if t.name == "computer_save_file")
    result = await save.ainvoke({"path": "/home/u/out.txt"})
    assert "out.txt" in result
    assert (tmp_path / "lib" / "out.txt").read_bytes() == b"report"


def test_only_computer_commands_run_beside_a_turn():
    from novacode_cli.commands.computer_handler import concurrent_command

    assert concurrent_command("/computer takeover")
    assert concurrent_command("  /computer")
    assert not concurrent_command("/computers")
    assert not concurrent_command("/clear")


async def test_a_bot_may_start_its_own_computer(monkeypatch):
    class Startable:
        def __init__(self):
            self.phase, self.calls = "stopped", []

        async def call(self, operation, **_):
            self.calls.append(operation)
            if operation == "start":
                self.phase = "ready"
            return {"phase": self.phase}

    fake = Startable()
    monkeypatch.setattr("novacode_cli.tools.computer_tools.get_computer", lambda _sid: fake)
    monkeypatch.delenv("NOVA_COMPUTER_ID", raising=False)
    assert "computer_start" not in {t.name for t in build_computer_tools("s")}
    monkeypatch.setenv("NOVA_COMPUTER_ID", "bot-7")
    start = next(t for t in build_computer_tools("s") if t.name == "computer_start")
    assert json.loads(await start.ainvoke({}))["phase"] == "ready"
    assert fake.calls == ["status", "start"]
    # A running computer is left alone.
    assert json.loads(await start.ainvoke({}))["phase"] == "ready"
    assert fake.calls == ["status", "start", "status"]
    from novacode_cli.security.policy import get_policy

    assert get_policy().evaluate("computer_start", {}).tier == "allow"


def test_plan_mode_refuses_to_save_files_into_the_library(monkeypatch, tmp_path):
    """Saving writes into the host-side Library, so a read-only plan must not do it."""
    from novacode_cli.config.plan_mode import BLOCKED_TOOLS

    monkeypatch.setenv("NOVA_BOT_LIBRARY", str(tmp_path))
    names = {t.name for t in build_computer_tools("s")}
    assert "computer_save_file" in names
    assert "computer_save_file" in BLOCKED_TOOLS
