"""One shared guest for NovaDesk bots: each bot's actions land on its own user and display."""

from __future__ import annotations

import os
import re
import time
from types import SimpleNamespace

import pytest

from novacode_cli.computer import runtime, shared
from novacode_cli.computer.persistent import PersistentComputer
from novacode_cli.computer.runtime import ComputerError
from novacode_cli.computer.shared import SeatComputer, SeatDesktop


class FakeGuest:
    """Records each command and answers with canned output."""

    def __init__(self, stdout: bytes = b"", code: int = 0, stderr: bytes = b"") -> None:
        self.commands, self.stdout, self.code, self.stderr = [], stdout, code, stderr

    async def run(self, command):
        self.commands.append(command)
        return SimpleNamespace(
            exit=SimpleNamespace(code=self.code), stdout=self.stdout, stderr=self.stderr
        )


def seat(guest: FakeGuest) -> SeatDesktop:
    return SeatDesktop(guest, "nb0123456789", "101")


def last(guest: FakeGuest) -> list[str]:
    """The command that ran, without the sudo/env/shell wrapper."""
    args = guest.commands[-1].args
    assert args[:6] == ["-n", "-u", "nb0123456789", "-H", "env", "DISPLAY=:101"]
    assert args[6:10] == ["bash", "-c", 'cd ~ && exec "$@"', "_"]
    assert guest.commands[-1].program == "sudo"
    return args[10:]


async def test_pointer_actions_use_xdotool_on_the_bots_display():
    guest = FakeGuest()
    desktop = seat(guest)
    await desktop.click(10.4, 20.6)
    assert last(guest) == ["xdotool", "mousemove", "10", "21", "click", "1"]
    await desktop.right_click(1, 2)
    assert last(guest)[-2:] == ["click", "3"]
    await desktop.double_click(1, 2)
    assert last(guest)[-5:] == ["--repeat", "2", "--delay", "80", "1"]
    await desktop.drag(1, 2, 30, 40)
    assert last(guest) == [
        *("xdotool", "mousemove", "1", "2", "mousedown", "1"),
        *("mousemove", "30", "40", "mouseup", "1"),
    ]


async def test_typed_text_is_one_argument_never_shell_parsed():
    guest = FakeGuest()
    await seat(guest).type_text("-rm -rf $(x); `y`")
    assert last(guest)[-2:] == ["--", "-rm -rf $(x); `y`"]


async def test_keys_scroll_and_names_map_to_x11():
    guest = FakeGuest()
    desktop = seat(guest)
    await desktop.hotkey(["Ctrl", "enter"])
    assert last(guest)[-1] == "ctrl+Return"
    await desktop.hotkey(["cmd", "f5"])
    assert last(guest)[-1] == "super+F5"
    await desktop.scroll(0, 3)
    assert last(guest)[-5:] == ["--repeat", "3", "--delay", "10", "5"]
    await desktop.scroll(0, -2)
    assert last(guest)[-1] == "4"
    before = len(guest.commands)
    await desktop.scroll(0, 0)
    assert len(guest.commands) == before


async def test_screenshot_is_a_jpeg_of_the_bots_screen():
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (1280, 800)).save(out, "JPEG")
    guest = FakeGuest(stdout=out.getvalue())
    shot = await seat(guest).screenshot()
    assert last(guest) == ["import", "-window", "root", "-quality", "80", "jpg:-"]
    assert (shot.width, shot.height, shot.scale) == (1280, 800, 1.0)
    assert shot.image == out.getvalue() and shot.screenshot_id


async def test_long_or_non_ascii_text_is_pasted_not_typed():
    guest = FakeGuest()
    await seat(guest).type_text("café")
    copy, paste = (c.args[10:] for c in guest.commands[-2:])
    assert copy == ["bash", "-c", shared.COPY_SCRIPT, "_", "café"]
    assert paste[-1] == "ctrl+v"


async def test_open_url_starts_chromium_with_the_url_as_one_argument():
    guest = FakeGuest()
    await seat(guest).open_url("https://a.example/?q=$(x)")
    assert last(guest) == ["bash", "-c", shared.OPEN_URL_SCRIPT, "_", "https://a.example/?q=$(x)"]
    assert "--start-maximized" in shared.OPEN_URL_SCRIPT


async def test_window_title_is_empty_when_nothing_has_focus():
    assert await seat(FakeGuest(code=1, stderr=b"XGetWindowProperty failed")).window_title() == ""
    assert await seat(FakeGuest(stdout=b"Example - Chromium\n")).window_title() == "Example - Chromium"


async def test_a_failed_tool_raises_with_its_error():
    with pytest.raises(ComputerError, match="xdotool failed.*no display"):
        await seat(FakeGuest(code=1, stderr=b"no display")).click(1, 1)


async def test_files_are_read_as_the_bot_not_the_guest_user():
    guest = FakeGuest(stdout=b"regular file|42\n")
    entry = await seat(guest).stat("notes.txt")
    assert (entry.kind, entry.size) == ("regular file", 42)
    assert last(guest) == ["stat", "-c", "%F|%s", "--", "notes.txt"]
    guest.stdout = b"report"
    assert await seat(guest).download("notes.txt") == b"report"
    assert last(guest) == ["cat", "--", "notes.txt"]


def test_each_bot_gets_a_valid_stable_linux_user(tmp_path):
    one = SeatComputer(tmp_path / "shared.json", "bot-7").user
    assert re.fullmatch(r"nb[0-9a-f]{10}", one)
    assert SeatComputer(tmp_path / "shared.json", "bot-7").user == one
    assert SeatComputer(tmp_path / "shared.json", "bot-8").user != one


def test_a_shared_host_seats_new_bots_but_keeps_a_bot_that_owns_a_vm(monkeypatch, tmp_path):
    monkeypatch.setattr("novacode_cli.config.config.HOME_DIR", tmp_path)
    monkeypatch.setattr(runtime, "_computers", {})
    monkeypatch.setenv("NOVA_COMPUTER_SHARED", "1")
    monkeypatch.setenv("NOVA_COMPUTER_ID", "bot-new")
    new = runtime.get_computer("s")
    assert isinstance(new, SeatComputer)
    assert new.manifest == tmp_path / "computers" / "shared.json"
    (tmp_path / "computers").mkdir()
    (tmp_path / "computers" / "bot-old.json").write_text(
        '{"owner": "bot-old", "name": "nova-0123456789abcdef"}'
    )
    monkeypatch.setenv("NOVA_COMPUTER_ID", "bot-old")
    old = runtime.get_computer("s")
    assert type(old) is PersistentComputer and old.owner == "bot-old"


def test_without_the_shared_flag_bots_keep_their_own_vm(monkeypatch, tmp_path):
    monkeypatch.setattr("novacode_cli.config.config.HOME_DIR", tmp_path)
    monkeypatch.setattr(runtime, "_computers", {})
    monkeypatch.delenv("NOVA_COMPUTER_SHARED", raising=False)
    monkeypatch.setenv("NOVA_COMPUTER_ID", "bot-1")
    assert type(runtime.get_computer("s")) is PersistentComputer


def test_the_lock_is_exclusive_and_released_on_close(monkeypatch, tmp_path):
    path = tmp_path / "shared.lock"
    first = shared._lock(path)
    monkeypatch.setattr(shared, "LOCK_WAIT_SECONDS", 0.3)
    with pytest.raises(ComputerError, match="still starting"):
        shared._lock(path)
    os.close(first)
    os.close(shared._lock(path))


def _age(path, seconds):
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def test_a_dead_image_download_is_cleared_but_a_live_one_is_not(monkeypatch, tmp_path):
    monkeypatch.setenv("CUA_HOME", str(tmp_path))
    blobs = tmp_path / "images" / "blobs" / "sha256"
    disk = tmp_path / "images" / "disks" / "abc"
    blobs.mkdir(parents=True)
    disk.mkdir(parents=True)
    partial, lock, disk_lock = blobs / "x.partial", blobs / "x.partial.lock", disk / ".lock"
    for path in (partial, lock, disk_lock):
        path.write_bytes(b"")
    # A partial written a moment ago is someone's live download.
    runtime._clear_stale_downloads()
    assert partial.exists() and lock.exists() and disk_lock.exists()
    for path in (partial, lock, disk_lock):
        _age(path, runtime.STALE_DOWNLOAD_SECONDS + 60)
    runtime._clear_stale_downloads()
    assert not partial.exists() and not lock.exists() and not disk.exists()


def test_a_finished_disk_is_never_touched(monkeypatch, tmp_path):
    monkeypatch.setenv("CUA_HOME", str(tmp_path))
    disk = tmp_path / "images" / "disks" / "abc"
    disk.mkdir(parents=True)
    (disk / "disk.qcow2").write_bytes(b"x")
    (disk / ".lock").write_bytes(b"")
    _age(disk / ".lock", 99999)
    runtime._clear_stale_downloads()
    assert (disk / "disk.qcow2").exists()
