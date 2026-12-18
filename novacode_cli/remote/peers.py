"""NovaCode sessions on one computer, sharing one phone connection.

The relay keeps one computer connection per identity, and every NovaCode on a
computer has the same identity: a second session with phone remote on would push
the first off the relay, and the two would take turns. So the first session is the
*leader*: it holds the relay connection and lists every session to the phone. Any
later one is a *follower*: it never touches the relay, answers the leader over a
loopback port, and shows up in the app's session list. If the leader exits, the
bridge watchdog restarts a follower, which finds no leader and becomes one.

Each process keeps one small file in ``~/.nova/mobile-peers`` while it runs. A file
whose process is gone is ignored, and removed the next time someone looks.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from novacode_cli.daemons.registry import is_alive, process_created_at

if TYPE_CHECKING:
    from collections.abc import Iterator

LEADER = "leader"
FOLLOWER = "follower"
LOCK_WAIT = 5.0
#: Creation times differ by float noise between reads of the same process.
SAME_PROCESS = 0.05
_ID = re.compile(r"(\d+):(.+)", re.DOTALL)


@dataclass
class Peer:
    """One running NovaCode with phone remote on."""

    pid: int
    created: float
    role: str
    name: str
    port: int = 0
    token: str = ""


def folder() -> Path:
    """Read the home each time: tests, and ``NOVA_HOME``, point it elsewhere."""
    from novacode_cli.config.config import HOME_DIR

    return Path(HOME_DIR) / "mobile-peers"


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """One writer at a time; a dead process drops its lock."""
    directory = folder()
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(directory / ".lock"), os.O_CREAT | os.O_RDWR)
    deadline = time.monotonic() + LOCK_WAIT
    try:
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
                    raise TimeoutError("The phone-remote registry is busy.") from None
                time.sleep(0.02)
            else:
                break
        yield
    finally:
        os.close(fd)  # closing releases the lock on both systems


def _alive(peer: Peer) -> bool:
    if not is_alive(peer.pid):
        return False
    actual = process_created_at(peer.pid)
    return actual is None or not peer.created or abs(actual - peer.created) <= SAME_PROCESS


def _entries() -> list[Peer]:
    """Every live process's entry; the dead ones' files are removed."""
    found = []
    for path in folder().glob("p*.json"):
        try:
            peer = Peer(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            path.unlink(missing_ok=True)
            continue
        if _alive(peer):
            found.append(peer)
        else:
            path.unlink(missing_ok=True)
    return found


def _write(peer: Peer) -> None:
    path = folder() / f"p{peer.pid}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(peer)), encoding="utf-8")
    with contextlib.suppress(OSError):
        tmp.chmod(0o600)  # the token lets a process call the follower's session
    tmp.replace(path)


def me(name: str, role: str, *, port: int = 0, token: str = "") -> Peer:
    """This process's entry."""
    pid = os.getpid()
    return Peer(pid, process_created_at(pid) or 0.0, role, name, port, token)


def claim(name: str) -> str:
    """Become the leader if no live process is, else a follower; the leader is written down.

    A follower writes its own entry once it knows its port (``register``).
    """
    with _locked():
        pid = os.getpid()
        if any(p.role == LEADER and p.pid != pid for p in _entries()):
            return FOLLOWER
        _write(me(name, LEADER))
        return LEADER


def register(peer: Peer) -> None:
    """Write (or rewrite) this process's entry."""
    with _locked():
        _write(peer)


def release() -> None:
    """Forget this process."""
    with contextlib.suppress(OSError):
        (folder() / f"p{os.getpid()}.json").unlink(missing_ok=True)


def leader_alive() -> bool:
    """Whether a process other than this one holds the relay."""
    pid = os.getpid()
    return any(p.role == LEADER and p.pid != pid for p in _entries())


def followers() -> list[Peer]:
    """The live followers, oldest first. Cheap when there are none."""
    if not folder().exists():
        return []
    pid = os.getpid()
    return sorted(
        (p for p in _entries() if p.role == FOLLOWER and p.pid != pid), key=lambda p: p.created
    )


def prefixed(pid: int, value: str) -> str:
    """A follower's id as the phone sees it: ``123:cli``."""
    return f"{pid}:{value}"


def split(value: object) -> tuple[int | None, str]:
    """``(123, "cli")`` for a follower's id, ``(None, value)`` for the leader's own."""
    if isinstance(value, str) and (match := _ID.fullmatch(value)):
        return int(match.group(1)), match.group(2)
    return None, value if isinstance(value, str) else ""


def label(name: str, taken: list[str]) -> str:
    """A name the phone can tell apart: ``app``, then ``app (2)``."""
    if name not in taken:
        return name
    n = 2
    while f"{name} ({n})" in taken:
        n += 1
    return f"{name} ({n})"
