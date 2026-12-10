"""Persistent guests cannot be confused with temporary session computers."""
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from novacode_cli.computer.persistent import PersistentComputer
from novacode_cli.computer.runtime import ComputerError
from tests.test_computer import sdk  # noqa: F401 -- SDK boundary fixture.

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def retained_sdk(sdk: SimpleNamespace):
    class NotFoundError(Exception):
        pass

    sdk.CuaError = SimpleNamespace(NotFound=NotFoundError)

    async def get(_ref: str) -> SimpleNamespace:
        info = sdk.guest.info()
        info.status = SimpleNamespace(name="RUNNING")
        return info

    sdk.boxes.get = AsyncMock(side_effect=get)


async def test_stop_retains_guest_and_restart_reattaches(tmp_path: Path, sdk: SimpleNamespace):
    manifest = tmp_path / "computer.json"
    computer = PersistentComputer(manifest, "owner-one")
    sdk.guest.suspend = AsyncMock()
    sdk.guest.resume = AsyncMock()
    await computer.call("start")
    name = json.loads(manifest.read_text())["name"]
    sdk.guest.info = lambda: SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu")
    sdk.boxes.connect = AsyncMock(return_value=sdk.guest)
    await computer.call("stop")
    sdk.guest.suspend.assert_awaited_once()
    sdk.guest.delete.assert_not_awaited()
    assert manifest.exists()
    assert computer.close()
    restored = PersistentComputer(manifest, "owner-one")
    try:
        await restored.call("start")
        sdk.boxes.connect.assert_awaited_with("local:" + name)
        sdk.guest.resume.assert_awaited_once()
        assert (await restored.call("status"))["phase"] == "ready"
        await restored.call("delete")
        sdk.guest.delete.assert_awaited_once()
        assert not manifest.exists()
    finally:
        restored.close()


def test_foreign_manifest_is_rejected(tmp_path: Path):
    manifest = tmp_path / "computer.json"
    manifest.write_text(json.dumps({"owner": "other", "name": "nova-0123456789abcdef"}))
    with pytest.raises(ComputerError, match="owner"):
        PersistentComputer(manifest, "mine")


async def test_suspend_failure_retains_guest_and_ownership(tmp_path: Path, sdk: SimpleNamespace):
    manifest = tmp_path / "computer.json"
    computer = PersistentComputer(manifest, "mine")
    sdk.guest.suspend = AsyncMock(side_effect=RuntimeError("suspend failed"))
    await computer.call("start")
    name = json.loads(manifest.read_text())["name"]
    sdk.guest.info = lambda: SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu")
    with pytest.raises(RuntimeError, match="suspend failed"):
        await computer.call("stop")
    assert manifest.exists()
    sdk.guest.delete.assert_not_awaited()
    sdk.guest.suspend.side_effect = None
    await computer.call("delete")
    computer.close()


async def test_an_agent_tool_wakes_a_retained_computer_but_never_makes_one(
    tmp_path: Path, sdk: SimpleNamespace
):
    fresh = PersistentComputer(tmp_path / "none.json", "mine")
    try:
        with pytest.raises(ComputerError, match="No ready computer"):
            await fresh.call("screenshot")
        sdk.boxes.create.assert_not_awaited()
    finally:
        fresh.close()
    manifest = tmp_path / "computer.json"
    name = "nova-0123456789abcdef"
    manifest.write_text(json.dumps({"owner": "mine", "name": name}))
    sdk.guest.info = lambda: SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu")
    sdk.boxes.connect = AsyncMock(return_value=sdk.guest)
    sdk.guest.resume = AsyncMock()
    computer = PersistentComputer(manifest, "mine")
    try:
        await computer.call("screenshot")
        sdk.boxes.connect.assert_awaited_with("local:" + name)
        assert (await computer.call("status"))["phase"] == "ready"
    finally:
        computer.close()

async def test_a_slow_wake_answers_at_once_and_keeps_going(
    tmp_path: Path, sdk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    from novacode_cli.computer import persistent

    monkeypatch.setattr(persistent, "WAKE_WAIT_SECONDS", 0.05)
    manifest = tmp_path / "computer.json"
    name = "nova-0123456789abcdef"
    manifest.write_text(json.dumps({"owner": "mine", "name": name}))
    sdk.guest.info = lambda: SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu")
    sdk.guest.resume = AsyncMock()

    async def slow_connect(_ref: str) -> SimpleNamespace:
        await asyncio.sleep(0.3)
        return sdk.guest

    sdk.boxes.connect = AsyncMock(side_effect=slow_connect)
    computer = PersistentComputer(manifest, "mine")
    try:
        with pytest.raises(ComputerError, match="waking up"):
            await computer.call("screenshot")
        await asyncio.sleep(0.6)
        assert (await computer.call("status"))["phase"] == "ready"
        await computer.call("screenshot")
        sdk.boxes.connect.assert_awaited_once()
    finally:
        computer.close()

async def test_a_guest_killed_with_its_process_is_replaced(tmp_path: Path, sdk: SimpleNamespace):
    manifest = tmp_path / "computer.json"
    name = "nova-0123456789abcdef"
    manifest.write_text(json.dumps({"owner": "mine", "name": name}))
    info = SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu")
    info.status = SimpleNamespace(name="STOPPED")
    sdk.boxes.get = AsyncMock(return_value=info)
    computer = PersistentComputer(manifest, "mine")
    try:
        status = await computer.call("start")
        sdk.boxes.delete.assert_awaited_once_with("local:" + name)
        sdk.boxes.create.assert_awaited_once()
        assert json.loads(manifest.read_text())["name"] != name
        assert status["phase"] == "ready"
        assert "new computer" in status["stage"]
    finally:
        computer.close()

async def test_a_retained_start_reports_starting_before_its_slow_checks(
    tmp_path: Path, sdk: SimpleNamespace
):
    manifest = tmp_path / "computer.json"
    name = "nova-0123456789abcdef"
    manifest.write_text(json.dumps({"owner": "mine", "name": name}))
    info = SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu")
    info.status = SimpleNamespace(name="STOPPED")
    gate = threading.Event()  # the computer runs on its own loop thread

    async def slow_get(_ref: str) -> SimpleNamespace:
        await asyncio.to_thread(gate.wait, 5)
        return info

    sdk.boxes.get = slow_get
    computer = PersistentComputer(manifest, "mine")
    try:
        first = asyncio.ensure_future(computer.call("start"))
        for _ in range(50):
            if (await computer.call("status"))["phase"] == "starting":
                break
            await asyncio.sleep(0.01)
        assert (await computer.call("status"))["phase"] == "starting"
        with pytest.raises(ComputerError, match="already starting"):
            await computer.call("start")
        gate.set()
        assert (await first)["phase"] == "ready"
        sdk.boxes.create.assert_awaited_once()
    finally:
        computer.close()


async def test_cold_suspended_guest_uses_power_api_without_replacement(
    tmp_path: Path, sdk: SimpleNamespace
):
    manifest = tmp_path / "computer.json"
    name = "nova-0123456789abcdef"
    manifest.write_text(json.dumps({"owner": "mine", "name": name}))
    sdk.guest.info = lambda: SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu")
    info = sdk.guest.info()
    info.status = SimpleNamespace(name="SUSPENDED")
    sdk.boxes.get = AsyncMock(return_value=info)
    sdk.boxes.connect = AsyncMock(return_value=sdk.guest)
    sdk.guest.resume = AsyncMock()
    sdk.guest.suspend = AsyncMock()
    powers = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    sdk.embedded().spaces = lambda: powers
    computer = PersistentComputer(manifest, "mine")
    try:
        await computer.call("stop")
        sdk.boxes.connect.assert_not_awaited()
        powers.start.assert_not_awaited()
        await computer.call("start")
        powers.start.assert_awaited_once_with("local:" + name)
        sdk.boxes.create.assert_not_awaited()
        sdk.guest.delete.assert_not_awaited()
    finally:
        computer.close()


async def test_manual_control_gates_agent_scales_input_and_keeps_text_private(
    tmp_path: Path, sdk: SimpleNamespace
):
    computer = PersistentComputer(tmp_path / "computer.json", "mine")
    sdk.guest.suspend = AsyncMock()
    try:
        await computer.call("start")
        await computer.call("screenshot")
        await computer.call("takeover")
        with pytest.raises(ComputerError):
            await computer.call("action", action="click", screenshot_id="old", x=100, y=100)
        await computer.call(
            "manual_action", action="click", x=200, y=100, frame_width=800, frame_height=600
        )
        sdk.desktop.click.assert_awaited_once_with(100, 50)
        with pytest.raises(ComputerError, match="dimensions"):
            await computer.call(
                "manual_action", action="click", x=200, y=100, frame_width=1600, frame_height=1200
            )
        await computer.call("manual_action", action="type", text="private-password")
        assert "private-password" not in str(await computer.call("status"))
        assert computer._observation is None
        await computer.call("return_control")
        with pytest.raises(ComputerError, match="fresh"):
            await computer.call("action", action="click", screenshot_id="old", x=100, y=100)
    finally:
        computer.close()


async def test_delete_recovers_crash_after_guest_deleted_before_manifest_removed(
    tmp_path: Path, sdk: SimpleNamespace
):
    manifest = tmp_path / "computer.json"
    manifest.write_text(
        json.dumps(
            {
                "owner": "mine",
                "name": "nova-0123456789abcdef",
                "deleting": True,
            }
        )
    )
    sdk.boxes.get.side_effect = sdk.CuaError.NotFound()
    computer = PersistentComputer(manifest, "mine")
    try:
        with pytest.raises(ComputerError, match="deletion is incomplete"):
            await computer.call("start")
        await computer.call("delete")
        assert not manifest.exists()
        sdk.boxes.create.assert_not_awaited()
        sdk.boxes.delete.assert_not_awaited()
        # A finished delete leaves nothing in the way of a new computer (Reset).
        assert (await computer.call("status"))["error"] == ""
        await computer.call("start")
        sdk.boxes.create.assert_awaited_once()
    finally:
        computer.close()


async def test_a_name_whose_guest_was_never_created_starts_fresh(
    tmp_path: Path, sdk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    # A first start that failed before Cua made the guest (no disk space)
    # leaves the manifest naming nothing; the next start must not fail forever.
    manifest = tmp_path / "computer.json"
    stale = "nova-0123456789abcdef"
    manifest.write_text(json.dumps({"owner": "mine", "name": stale}))
    monkeypatch.setenv("CUA_HOME", str(tmp_path / "cua"))
    sdk.boxes.get = AsyncMock(side_effect=sdk.CuaError.NotFound())
    sdk.boxes.connect = AsyncMock(return_value=sdk.guest)
    sdk.guest.suspend = AsyncMock()
    computer = PersistentComputer(manifest, "mine")
    try:
        assert (await computer.call("start"))["phase"] == "ready"
        fresh = json.loads(manifest.read_text())["name"]
        assert fresh != stale
        sdk.boxes.connect.assert_not_awaited()
    finally:
        computer.close()


async def test_a_half_created_guest_is_cleaned_up_then_replaced(
    tmp_path: Path, sdk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    # Nova quit while Cua was creating the guest: Cua lists it but cannot start
    # it. It must be deleted, not leaked, before a new one is made.
    manifest = tmp_path / "computer.json"
    name = "nova-0123456789abcdef"
    manifest.write_text(json.dumps({"owner": "mine", "name": name}))
    monkeypatch.setenv("CUA_HOME", str(tmp_path / "cua"))
    (tmp_path / "cua" / "vmm" / "qemu" / name).mkdir(parents=True)
    info = SimpleNamespace(name=name, location="local", kind="vm", runtime="qemu",
                           status=SimpleNamespace(name="STOPPED"))
    sdk.boxes.get = AsyncMock(return_value=info)
    sdk.boxes.list = AsyncMock(return_value=[info])
    sdk.boxes.cancel_create = AsyncMock()
    sdk.boxes.delete = AsyncMock()
    powers = SimpleNamespace(start=AsyncMock(side_effect=sdk.CuaError.NotFound()), stop=AsyncMock())
    sdk.embedded().spaces = lambda: powers
    sdk.guest.suspend = AsyncMock()
    computer = PersistentComputer(manifest, "mine")
    try:
        assert (await computer.call("start"))["phase"] == "ready"
        sdk.boxes.delete.assert_awaited_once_with("local:" + name)
        assert json.loads(manifest.read_text())["name"] != name
        sdk.boxes.create.assert_awaited_once()
    finally:
        computer.close()
