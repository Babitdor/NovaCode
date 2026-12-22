"""One shared Linux guest for every NovaDesk bot; each bot gets its own user and screen.

A guest per bot idles at about 1 GB of host RAM each. Here the first bot to need a
computer makes the guest, later bots attach to it (any process can: the manifest and
Cua's registry are on disk), and each gets a Linux user and a private virtual display.
Isolation is Unix users plus separate X displays, not separate kernels.
"""

# ruff: noqa: ANN401, EM101, EM102, TRY003, D102
# D102: SeatDesktop's methods mirror Cua's desktop API, which Computer already documents.
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import io
import json
import os
import re
import secrets
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from PIL import Image

from novacode_cli.computer.persistent import PersistentComputer
from novacode_cli.computer.runtime import ComputerError
from novacode_cli.security.secret_files import write_secret_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

OWNER = "nova-shared"
#: A first start downloads the Linux image (about 20 minutes on a slow link).
LOCK_WAIT_SECONDS = 45 * 60

#: Make the user and a 1280x800 display with a desktop, or reuse them. Prints the display number.
SEAT_SCRIPT = r"""
set -e
u=$1
id "$u" >/dev/null 2>&1 || { sudo -n useradd -m -s /bin/bash "$u"; sudo -n chmod 700 "/home/$u"; }
d=$(sudo -n -H -u "$u" cat "/home/$u/.display" 2>/dev/null || true)
if [ -n "$d" ] && pgrep -u "$u" -x Xvfb >/dev/null; then echo "$d"; exit 0; fi
d=100
while [ -e "/tmp/.X$d-lock" ] || [ -S "/tmp/.X11-unix/X$d" ]; do d=$((d+1)); done
sudo -n -H -u "$u" bash -c "cd ~; echo $d > .display; setsid nohup Xvfb :$d -screen 0 1280x800x24 >/dev/null 2>&1 </dev/null &"
for _ in $(seq 1 50); do [ -S "/tmp/.X11-unix/X$d" ] && break; sleep 0.2; done
[ -S "/tmp/.X11-unix/X$d" ]
sudo -n -H -u "$u" bash -c "cd ~; export DISPLAY=:$d; setsid nohup dbus-run-session -- xfce4-session >session.log 2>&1 </dev/null &"
for _ in $(seq 1 100); do
  # The panel's window exists before it is painted; a row of its bar with many colours means drawn.
  [ "$(sudo -n -H -u "$u" env DISPLAY=:$d import -window root png:- | convert png:- -crop 1280x1+0+13 +repage -format %k info: 2>/dev/null)" -gt 2 ] 2>/dev/null && break
  sleep 0.3
done
echo "$d"
"""  # noqa: E501 - shell lines read better unwrapped

#: Drop the user (processes, display, home). Prints how many bot users the guest still has.
LEAVE_SCRIPT = r"""
sudo -n pkill -KILL -u "$1" || true
for _ in 1 2 3 4 5 6 7 8 9 10; do
  id "$1" >/dev/null 2>&1 || break
  sudo -n userdel -r "$1" >/dev/null 2>&1 || sleep 0.5
done
getent passwd | grep -c '^nb[0-9a-f]\{10\}:' || true
"""

#: Open a URL in Chromium (a new tab if it runs); wait up to 15 s for the page to have a title.
OPEN_URL_SCRIPT = r"""
setsid nohup chromium --start-maximized --no-first-run --no-default-browser-check \
  --password-store=basic "$1" >/dev/null 2>&1 </dev/null &
for _ in $(seq 1 50); do
  case "$(xdotool getactivewindow getwindowname 2>/dev/null)" in
    Untitled*|"New Tab"*) ;;
    *Chromium) exit 0 ;;
  esac
  sleep 0.3
done
"""

#: Put the text on the clipboard; xclip keeps serving it after this returns.
COPY_SCRIPT = 'printf %s "$1" | xclip -selection clipboard -i >/dev/null 2>&1'
#: Longer text is pasted rather than typed.
PASTE_OVER = 100

#: xdotool wants X keysyms; models say "enter" and "cmd".
KEYS = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete", "tab": "Tab",
    "space": "space", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "pageup": "Prior", "pagedown": "Next", "home": "Home", "end": "End",
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift",
    "cmd": "super", "meta": "super", "win": "super", "super": "super",
}  # fmt: skip


def _key(name: str) -> str:
    low = name.lower()
    return KEYS.get(low) or (low.upper() if re.fullmatch(r"f\d{1,2}", low) else name)


def _lock(path: Path) -> int:
    """Take the OS lock that serializes creating, attaching and deleting the shared guest.

    A dead process drops it, so a crash never leaves the guest locked.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR)
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise ComputerError("Another bot is still starting the shared computer.") from None
            time.sleep(0.5)
        else:
            return fd


class SeatDesktop:
    """The part of Cua's desktop API that `Computer` uses, aimed at one bot's own screen.

    Cua's own calls only reach the guest's primary display, so each action here is an
    `xdotool`/ImageMagick call run as the bot's user on the bot's display. Arguments go
    as an argument list, never through a shell string.
    """

    def __init__(self, desktop: Any, user: str, screen: str) -> None:
        """Bind the shared guest connection to one bot's user and display."""
        self._desktop, self._user, self._screen = desktop, user, screen

    async def _run(self, *argv: str) -> bytes:
        import cua

        # ponytail: one sudo + shell hop per call (about 0.1 s); a helper per bot if it matters.
        command = cua.SpacesdCommand(
            program="sudo",
            args=["-n", "-u", self._user, "-H", "env", f"DISPLAY=:{self._screen}",
                  "bash", "-c", 'cd ~ && exec "$@"', "_", *argv],
            timeout_ms=30_000,
        )  # fmt: skip
        out = await self._desktop.run(command)
        if out.exit.code != 0:
            detail = bytes(out.stderr)[:200].decode(errors="replace").strip()
            raise ComputerError(f"{argv[0]} failed in the bot's desktop: {detail}")
        return bytes(out.stdout)

    async def _xdo(self, *args: str) -> None:
        await self._run("xdotool", *args)

    #: Xvfb draws no pointer, so `Computer` marks the last pointer position itself.
    cursorless = True

    async def screenshot(self, _options: Any = None) -> SimpleNamespace:
        jpg = await self._run("import", "-window", "root", "-quality", "80", "jpg:-")
        try:
            with Image.open(io.BytesIO(jpg)) as image:
                width, height = image.size
        except OSError:
            width = height = 0  # Computer rejects it as an invalid screenshot.
        return SimpleNamespace(
            image=jpg, width=width, height=height, scale=1.0, screenshot_id=secrets.token_hex(8)
        )

    async def window_title(self) -> str:
        try:
            title = await self._run("xdotool", "getactivewindow", "getwindowname")
        except ComputerError:
            return ""  # Nothing focused: just the desktop.
        return title.decode(errors="replace").strip()[:200]

    async def open_url(self, url: str) -> None:
        """Open the page in Chromium, maximized, past its first-run prompts.

        The desktop's own web launcher points at a browser that is not installed,
        and Firefox opens no window here.
        """
        await self._run("bash", "-c", OPEN_URL_SCRIPT, "_", url)

    # No `--sync` on mousemove: a fresh display's pointer starts at the centre, and sync
    # waits (about 15 s) for a move that never happens when the target is where it already is.
    async def click(self, x: float, y: float) -> None:
        await self._xdo("mousemove", str(round(x)), str(round(y)), "click", "1")

    async def double_click(self, x: float, y: float) -> None:
        await self._xdo(
            "mousemove",
            str(round(x)),
            str(round(y)),
            "click",
            "--repeat",
            "2",
            "--delay",
            "80",
            "1",
        )

    async def right_click(self, x: float, y: float) -> None:
        await self._xdo("mousemove", str(round(x)), str(round(y)), "click", "3")

    async def move_to(self, x: float, y: float) -> None:
        await self._xdo("mousemove", str(round(x)), str(round(y)))

    async def drag(self, x: float, y: float, end_x: float, end_y: float) -> None:
        a, b, c, d = (str(round(v)) for v in (x, y, end_x, end_y))
        await self._xdo("mousemove", a, b, "mousedown", "1", "mousemove", c, d, "mouseup", "1")

    async def type_text(self, text: str) -> None:
        if len(text) <= PASTE_OVER and text.isascii():
            await self._xdo("type", "--delay", "8", "--clearmodifiers", "--", text)
            return
        # Typing is 8 ms a character (long text outruns the call's timeout) and
        # xdotool garbles some non-ASCII, so paste those instead.
        await self._run("bash", "-c", COPY_SCRIPT, "_", text)
        await self.hotkey(["ctrl", "v"])

    async def hotkey(self, keys: list[str]) -> None:
        await self._xdo("key", "--clearmodifiers", "+".join(_key(k) for k in keys))

    async def scroll(self, dx: int, dy: int) -> None:
        for button, count in ((5 if dy > 0 else 4, abs(dy)), (7 if dx > 0 else 6, abs(dx))):
            if count:
                await self._xdo(
                    "click", "--repeat", str(min(count, 100)), "--delay", "10", str(button)
                )

    async def stat(self, path: str) -> SimpleNamespace:
        kind, size = (
            (await self._run("stat", "-c", "%F|%s", "--", path)).decode().strip().rsplit("|", 1)
        )
        return SimpleNamespace(kind=kind, size=int(size))

    async def download(self, path: str) -> bytes:
        return await self._run("cat", "--", path)


class SeatComputer(PersistentComputer):
    """A bot's seat in the one shared guest (see the module docstring)."""

    CPUS = 4
    MEMORY_MB = 6144

    def __init__(self, manifest: Path, seat: str) -> None:
        """Bind the shared manifest; `seat` is the bot's NOVA_COMPUTER_ID."""
        super().__init__(manifest, OWNER)
        self.seat = seat
        # Linux user names are lowercase, at most 32 characters, and must not collide.
        self.user = "nb" + hashlib.sha256(seat.encode()).hexdigest()[:10]
        self._screen = ""
        self._mutex = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        """Hold the guest against other bots' starts and deletes, in this process and others."""
        async with self._mutex:
            fd = await asyncio.to_thread(_lock, self.manifest.with_name("shared.lock"))
            try:
                yield
            finally:
                os.close(fd)

    def _reload(self) -> None:
        """Another bot may have made, replaced or deleted the guest since this one looked."""
        try:
            record = json.loads(self.manifest.read_text(encoding="utf-8"))
        except FileNotFoundError:
            record = {}
        name = record.get("name")
        if name is not None and not re.fullmatch(r"nova-[0-9a-f]{16}", str(name)):
            raise ComputerError("Invalid shared computer identity")
        self._name, self._deleting = name, record.get("deleting") is True
        self._guest = self._desktop = None

    def _status(self) -> dict:
        return {**super()._status(), "shared": True, "seat": self.user}

    async def _run_script(self, desktop: Any, script: str) -> str:
        import cua

        out = await desktop.run(
            cua.SpacesdCommand(
                program="/bin/bash", args=["-c", script, "_", self.user], timeout_ms=120_000
            )
        )
        if out.exit.code != 0:
            detail = bytes(out.stderr)[:300].decode(errors="replace").strip()
            raise ComputerError(f"Could not set up this bot's desktop: {detail}")
        return bytes(out.stdout).decode(errors="replace").strip()

    async def _start(self) -> dict:
        if self._phase == "ready":
            return self._status()
        self._phase, self._stage, self._error = "starting", "Waiting for the shared computer", ""
        self._started_at = time.monotonic()
        # Held throughout: an action in the gap before this bot's screen exists would hit
        # the guest's primary display, which belongs to nobody.
        async with self._input_lock, self._exclusive():
            self._reload()
            await super()._start()
            try:
                self._stage = "Setting up this bot's desktop"
                real = self._desktop
                self._screen = (await self._run_script(real, SEAT_SCRIPT)).splitlines()[-1]
                self._desktop = SeatDesktop(real, self.user, self._screen)
                await self._capture(observe=False)
            except BaseException as exc:
                self._phase, self._desktop = "error", None
                self._error = str(exc) or "Desktop setup was cancelled."
                if isinstance(exc, ComputerError) or not isinstance(exc, Exception):
                    raise
                raise ComputerError(self._error) from exc
            self._phase, self._stage = "ready", "Desktop ready"
            return self._status()

    async def _stop(self) -> dict:
        # The guest is shared, so letting go of it must not suspend it under the other bots.
        # ponytail: the seat and its apps keep running; the next start finds them.
        self._paused = True
        self._observation = None
        if self._starting is not None:
            raise ComputerError("Computer is still starting; wait before stopping")
        async with self._input_lock:
            self._guest = self._desktop = None
            self._phase, self._stage = "suspended", "Computer retained; resume to continue"
            return self._status()

    async def _delete_owned(self) -> dict:
        """Remove this bot's user and screen; the last one out deletes the guest."""
        if self._starting is not None:
            raise ComputerError("Computer is still starting")
        async with self._input_lock, self._exclusive():
            self._paused = True
            self._reload()
            if self._name:
                self._sdk = importlib.import_module("cua")
                self._client = self._sdk.embedded()
                await self._leave()
            self._desktop = self._observation = None
            self._frame = b""
            self._phase, self._stage, self._error = "stopped", "Computer deleted", ""
            return self._status()

    async def _leave(self) -> None:
        try:
            info = await self._client.sandboxes().get("local:" + self._name)
        except self._sdk.CuaError.NotFound:
            self.manifest.unlink(missing_ok=True)  # No guest left: nothing of this bot remains.
            return
        self._verify_info(info)
        remaining = 0
        if getattr(info.status, "name", "") != "STOPPED":  # A stopped guest cannot boot again.
            guest = await self._connect_owned()
            remaining = int(
                (await self._run_script(await guest.spacesd(30_000), LEAVE_SCRIPT)) or 0
            )
            if remaining:
                return
        write_secret_json(self.manifest, {"owner": OWNER, "name": self._name, "deleting": True})
        await self._client.sandboxes().delete("local:" + self._name)
        self.manifest.unlink(missing_ok=True)
