"""``nova rc``: this computer's Nova sessions, driven from the NovaConnect phone app.

There is no terminal interface here. This light process holds the phone bridge and runs
every session as its own ``--session-worker`` process, exactly as ``/session new`` tabs
do: the bridge's messages go down to the workers, their events and approval requests come
back up to the phone.

Two rules keep it safe to leave running. Approvals are never switched off: each prompt is
sent with auto-approve off, and an approval nobody answers is a rejection. And the phone
opens only folders that were already approved in NovaCode on this computer.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from novacode_cli.remote.approvals import RemoteApprovalBroker
from novacode_cli.remote.mobile_bridge import ROOT
from novacode_cli.sessions import protocol
from novacode_cli.sessions.supervisor import MAX_SESSIONS, SessionSupervisor

if TYPE_CHECKING:
    from novacode_cli.remote.bridge import RemoteBridgeManager, RemoteMessage
    from novacode_cli.remote.mobile_bridge import MobileBridge

PAIR_WAIT = 115.0  # under the relay host's own limit
#: Handled here, before a worker sees them; the rest of the menu is the worker's registry.
OWN_COMMANDS = ("stop", "redirect", "steer")
WORKER_COMMANDS = (
    *("goal", "clear", "context", "tokens"),
    *("claude-plan", "codex-plan", "codex-review"),
)
REFUSED = {
    "/auto-approve": "Approvals stay on while nova rc runs: each action is yours to allow.",
    "/remote": "nova rc already shares this computer's sessions with your phone.",
}


@dataclass
class _Turn:
    msg: RemoteMessage
    live: bool = False  # sent to join the running turn; it only runs alone if it came too late
    began: bool = False
    stopped: bool = False
    error: str = ""


@dataclass(eq=False)
class _Session:
    sid: str  # the phone's name for it
    name: str
    folder: Path
    worktree: bool = False  # still to be created; false again once it exists
    repo: Path | None = None  # set with `root` once the session has its own worktree
    root: Path | None = None
    key: str = ""  # the running worker, "" when there is none
    worker_id: str = ""  # the saved session the worker writes
    resume: str | None = None  # what a restarted worker continues
    reason: str = ""  # why the worker crashed
    turns: dict[str, _Turn] = field(default_factory=dict)
    question: asyncio.Future | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class RemoteControl:
    """Joins the phone bridge to the session processes."""

    def __init__(self, queue: asyncio.Queue, folder: Path, *, log=print, argv=None) -> None:
        """*argv* replaces the worker's command line (tests run a fake one)."""
        self.queue, self.log, self._argv = queue, log, argv
        self.supervisor = SessionSupervisor(self._on_frame)
        self.broker = RemoteApprovalBroker()
        self.bridge_of = lambda: None  # the live bridge: the watchdog may replace it
        self.sessions = {ROOT: _Session(ROOT, folder.name or str(folder), folder)}
        self._tasks: set[asyncio.Task] = set()
        self._asks: dict[str, asyncio.Future] = {}  # a worker's answer about its modes

    @property
    def bridge(self) -> MobileBridge:
        bridge = self.bridge_of()
        if bridge is None:
            raise ValueError("The phone connection is restarting; try again in a moment.")
        return bridge

    def _spawn(self, work) -> asyncio.Task:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- what the phone asks for (MobileBridge.launcher) -----------------------------------

    async def folders(self) -> list[dict]:
        """The folders approved in NovaCode, this one first."""
        from novacode_cli.sessions.launch import approved_projects
        from novacode_cli.sessions.worktree import has_commits, repo_root

        here = self.sessions[ROOT].folder

        def look() -> list[dict]:
            found = [here, *(p for p in approved_projects() if p != here)]
            rows = []
            for path in found[:50]:
                repo = repo_root(path)
                rows.append(
                    {
                        "root": str(path),
                        "name": path.name or str(path),
                        "worktree": repo is not None and has_commits(repo),
                    }
                )
            return rows

        return await asyncio.to_thread(look)

    async def create(self, name: str, folder: str, *, worktree: bool) -> str:
        """Open a session in an approved folder; its worker starts in the background."""
        from novacode_cli.sessions.launch import validate_approved_folder
        from novacode_cli.sessions.worktree import has_commits, repo_root

        if len(self.sessions) >= MAX_SESSIONS:
            raise ValueError(f"{MAX_SESSIONS} sessions are open already; close one first.")
        try:
            target = await asyncio.to_thread(
                validate_approved_folder, folder or self.sessions[ROOT].folder
            )
        except (OSError, ValueError):
            raise ValueError(
                "That folder is not approved in NovaCode. Open nova in it once on the computer."
            ) from None
        if worktree:
            repo = await asyncio.to_thread(repo_root, target)
            if repo is None or not await asyncio.to_thread(has_commits, repo):
                raise ValueError("A separate worktree needs a Git repository with a commit.")
        if len(self.sessions) >= MAX_SESSIONS:  # two requests at once
            raise ValueError(f"{MAX_SESSIONS} sessions are open already; close one first.")
        session = _Session(f"s-{uuid.uuid4().hex[:8]}", name or target.name, target, worktree)
        self.sessions[session.sid] = session
        await self.bridge.ensure_session_topic(
            session.sid, session.sid, session.name, group=target.name
        )
        self.log(f"New session from the phone: {session.name} · {target}")
        self._spawn(self._start_early(session))
        return session.sid

    async def close(self, sid: str) -> None:
        """End a session; its worktree goes too unless it holds work."""
        session = self.sessions.pop(sid, None)
        if session is not None:
            self._release(session)
            await self._drop_topic(sid)
            self._spawn(self._end(session))

    async def modes(self, sid: str) -> list[dict]:
        """The session's modes, as the phone's pill shows them."""
        from novacode_cli.remote.modes import listing

        values, running = await self._ask_modes(self._session(sid))
        return await asyncio.to_thread(listing, values, running=running)

    async def set_mode(self, sid: str, mode: object, value: object) -> list[dict]:
        """Change one mode: the computer's here, the session's in its own process."""
        from novacode_cli.remote.modes import (
            COMPUTER,
            choose,
            find,
            listing,
            refuse_approval,
            set_computer,
        )

        session = self._session(sid)
        values, running = await self._ask_modes(session)
        entry = choose(await asyncio.to_thread(listing, values, running=running), mode, value)
        approval = entry is not None and entry["id"] == "approval"
        if approval and (why := refuse_approval(entry["value"], str(value), running=running)):
            raise ValueError(why)
        if entry is not None and entry["id"] in COMPUTER:
            await set_computer(entry["id"], value)  # type: ignore[arg-type]
        elif entry is not None:
            await self._ask_modes(session, {"mode": entry["id"], "value": value})
        modes = await self.modes(sid)
        if entry is not None and find(modes, mode)["value"] != value:
            raise ValueError(f"{entry['label']} could not be changed.")
        return modes

    def _session(self, sid: str) -> _Session:
        session = self.sessions.get(sid)
        if session is None:
            raise ValueError("That session is closed.")
        return session

    async def _ask_modes(self, session: _Session, change: dict | None = None) -> tuple:
        """The worker's own modes and whether it is working; none while it is not running."""
        child = self.supervisor.get(session.key) if session.key else None
        if child is None or child.status == "starting":  # its modes show once it is up
            if change is not None:
                raise ValueError("This session is still starting. Try again in a moment.")
            return None, False
        ask = f"m-{uuid.uuid4().hex[:8]}"
        self._asks[ask] = answer = asyncio.get_running_loop().create_future()
        try:
            if not await self.supervisor._send(child, {"t": "modes", "id": ask, **(change or {})}):  # noqa: SLF001
                return None, False
            async with asyncio.timeout(15):
                frame = await answer
        except TimeoutError:
            raise ValueError("The session did not answer; try again.") from None
        finally:
            self._asks.pop(ask, None)
        if frame.get("error"):
            raise ValueError(str(frame["error"]))
        values = frame.get("values")
        return (values if isinstance(values, dict) else None), frame.get("running") is True

    async def _drop_topic(self, sid: str) -> None:
        with contextlib.suppress(ValueError):  # no bridge at this moment
            tid = next((t for t, s in self.bridge._topics.items() if s == sid), None)  # noqa: SLF001
            if tid is not None:
                await self.bridge.close_topic(tid)

    async def _end(self, session: _Session) -> None:
        from novacode_cli.sessions.worktree import remove_worktree

        async with session.lock:  # a start still under way finishes first, then is closed
            if session.key:
                await self.supervisor.close(session.key)
                session.key = ""
        outcome = ""
        if session.root is not None:  # only once the process has gone: Windows holds its folder
            outcome = await asyncio.to_thread(remove_worktree, session.root, repo=session.repo)
        self.log(f"Session closed: {session.name}" + (f" · worktree {outcome}" if outcome else ""))

    # -- workers ---------------------------------------------------------------------------

    async def _start_early(self, session: _Session) -> None:
        async with session.lock:
            try:
                await self._ensure(session)
            except Exception as exc:  # noqa: BLE001 - shown where the phone looks
                await self._post(session, f"✖ This session could not start: {exc}")

    async def _ensure(self, session: _Session) -> None:
        """Start the session's worker unless one runs. The caller holds its lock."""
        if session.key or (session.sid != ROOT and session.sid not in self.sessions):
            return
        if session.worktree:
            await self._make_worktree(session)
        key = f"s-{uuid.uuid4().hex[:8]}"
        session.key = key  # frames may arrive before spawn() returns
        try:
            await self.supervisor.spawn(
                session_id=key,
                name=session.name,
                worktree=session.folder,
                resume_id=session.resume,
                argv=self._argv,
            )
        except BaseException:
            session.key = ""
            raise

    async def _make_worktree(self, session: _Session) -> None:
        from novacode_cli.sessions.launch import trust_worktree
        from novacode_cli.sessions.worktree import create_worktree, repo_root

        repo = await asyncio.to_thread(repo_root, session.folder)
        if repo is None:
            raise ValueError("the folder is no longer a Git repository.")
        # The id keeps two sessions of one name apart: a worktree's name is also its branch.
        name = f"{session.name[:32]}-{session.sid[2:6]}"
        info = await asyncio.to_thread(create_worktree, name, repo=repo)
        # An approved subfolder opens as that subfolder, never as the whole repository.
        inside = info.path / session.folder.resolve().relative_to(repo.resolve())
        session.repo, session.root = repo, info.path
        if not inside.is_dir():
            raise ValueError("that folder is not committed yet, so the worktree has no copy of it.")
        await asyncio.to_thread(trust_worktree, inside)
        session.folder, session.worktree = inside, False
        for warning in info.warnings:
            await self._post(session, f"! {warning}")
        await self._post(session, f"Working in its own worktree, on branch `{info.branch}`.")

    async def _post(self, session: _Session, text: str) -> None:
        with contextlib.suppress(ValueError):
            await self.bridge.post(text, sid=session.sid)

    def start(self) -> None:
        """Have this folder's session ready before the first message."""
        self._spawn(self._start_early(self.sessions[ROOT]))

    # -- phone -> worker ---------------------------------------------------------------------

    async def run(self) -> None:
        """Serve the phone's messages until cancelled."""
        while True:
            msg = await self.queue.get()
            if not await self.broker.handle(msg):
                self._spawn(self._message(msg))

    async def _message(self, msg: RemoteMessage) -> None:
        session = self.sessions.get((msg.route or {}).get("sid", ROOT))
        if session is None:
            return  # closed while the message was on its way
        text, redirected = (msg.text or "").strip(), False
        word, _, rest = text.partition(" ")
        command = word.lower().replace("_", "-") if word.startswith("/") else ""
        if command in REFUSED:
            await self._say(msg, session, REFUSED[command])
            return
        if command in ("/stop", "/redirect"):
            running = bool(session.turns)
            await self._stop(session)
            if command == "/stop" or not rest.strip():
                if not running:
                    await self._say(msg, session, "Nothing is running.")
                return
            text, command, redirected = rest.strip(), "", True
        elif command == "/steer" and rest.strip():
            text, command = rest.strip(), ""
        elif session.question is not None and not session.question.done() and not command:
            session.question.set_result(text)
            return
        async with session.lock:
            if session.sid not in self.sessions:
                return
            live = bool(session.turns) and not msg.images and not command and not redirected
            turn, pid = _Turn(msg, live), f"rc-{uuid.uuid4().hex}"
            session.turns[pid] = turn
            try:
                await self._ensure(session)
                sent = await self.supervisor.send_prompt(
                    session.key,
                    text,
                    images=msg.images,
                    auto_approve=False,
                    prompt_id=pid,
                    steer=live,
                )
                if sent is None:
                    raise RuntimeError("its process has ended; send the message again.")  # noqa: TRY301
            except Exception as exc:  # noqa: BLE001 - shown where the phone looks
                if session.turns.pop(pid, None) is not None:
                    turn.error = f"This session could not take the message: {exc}"
                    await self._finish(session, turn, ok=False)

    async def _say(self, msg: RemoteMessage, session: _Session, text: str) -> None:
        await msg.reply_fn(text)
        if not session.turns and msg.edit_fn is not None:
            await msg.edit_fn("⏹", True)  # the bridge began a turn for a message that needs none

    def _release(self, session: _Session) -> None:
        """Nothing may stay open for a turn that was stopped: approvals reject, questions end."""
        self.broker.cancel(session.sid)
        if session.question is not None and not session.question.done():
            session.question.cancel()

    async def _stop(self, session: _Session) -> None:
        for turn in session.turns.values():
            turn.stopped = True
        self._release(session)
        if session.key:
            await self.supervisor.cancel(session.key)

    # -- worker -> phone ---------------------------------------------------------------------

    async def _on_frame(self, key: str, frame: dict) -> None:
        kind = frame.get("t")
        session = next((s for s in self.sessions.values() if s.key == key), None)
        if session is None:
            return
        if kind == "ready":
            session.worker_id = str(frame.get("session_id") or "")
        elif kind == "ev":
            self._event(session, frame)
        elif kind == "interrupt":
            self._spawn(self._interrupt(session, key, frame))
        elif kind == "modes":
            answer = self._asks.get(str(frame.get("id")))
            if answer is not None and not answer.done():
                answer.set_result(frame)
        elif kind == "turn_done":
            session.resume = session.worker_id or session.resume  # saved with every turn
            turn = session.turns.pop(str(frame.get("id")), None)
            if turn is None or frame.get("running"):
                return
            if not turn.live or turn.began:
                await self._finish(session, turn, ok=bool(frame.get("ok")))
            elif turn.error:  # it never joined: the turn it was for tells the rest
                await self._post(session, f"✖ {turn.error}")
        elif kind == "session_request":
            child = self.supervisor.get(key)
            if child is not None:
                await self.supervisor._send(  # noqa: SLF001
                    child,
                    {
                        "t": "session_reply",
                        "id": frame.get("id"),
                        "result": {"error": "Not available under nova rc."},
                    },
                )
        elif kind == "error" and not frame.get("fatal"):
            if session.turns:  # it is about the message just sent
                list(session.turns.values())[-1].error = str(frame.get("message") or "")
        elif kind == "error":
            lines = str(frame.get("message") or "").strip().splitlines()
            session.reason = lines[-1][:500] if lines else ""
        elif kind == "exited":
            await self._exited(session, crashed=bool(frame.get("crashed")))

    def _event(self, session: _Session, frame: dict) -> None:
        from novacode_cli import ui_events as ev

        event = protocol.decode_event(frame)
        turn = session.turns.get(str(frame.get("prompt_id"))) or next(
            iter(session.turns.values()), None
        )
        if event is None or turn is None:
            return
        turn.began = True
        if isinstance(event, ev.Error):
            turn.error = event.message
        with contextlib.suppress(ValueError, KeyError):
            # A queued message starts after the turn before it ended the phone's.
            feed = self.bridge._feeds[session.sid]  # noqa: SLF001
            if not feed.running:
                feed.begin_turn()
        sink = getattr(turn.msg.edit_fn, "events", None)
        if sink is not None:
            sink(event)

    async def _finish(self, session: _Session, turn: _Turn, *, ok: bool) -> None:
        """Settle the phone's turn: this is also what sends its notification."""
        if not ok and not turn.stopped:
            await self._post(session, f"✖ {turn.error or 'The turn did not finish.'}")
        mark = "✅" if ok else "⏹" if turn.stopped else "❌"
        with contextlib.suppress(Exception):  # the phone's link may be down right now
            await turn.msg.edit_fn(mark, True)

    async def _exited(self, session: _Session, *, crashed: bool) -> None:
        session.key = ""
        self._release(session)
        turns, session.turns = [t for t in session.turns.values() if not t.live], {}
        if crashed:
            self.log(f"Session stopped unexpectedly: {session.name} · {session.reason}")
        for turn in turns:
            turn.error = turn.error or session.reason or "The session's process ended."
            await self._finish(session, turn, ok=False)
        if crashed:
            why = "" if turns or not session.reason else f": {session.reason}"
            await self._post(
                session, f"This session stopped{why}. Your next message starts it again."
            )
            return
        session.resume = None  # /exit: the next one is a new conversation
        if session.sid != ROOT and self.sessions.get(session.sid) is session:
            await self.close(session.sid)

    async def _interrupt(self, session: _Session, key: str, frame: dict) -> None:
        kind, payload = str(frame.get("kind") or "tool"), frame.get("payload")
        turn = next(iter(session.turns.values()), None)
        result: Any = None  # no answer: the worker takes the safe default
        try:
            if turn is not None and kind in ("tool", "plan"):
                self.log(f"Waiting for your approval on the phone: {session.name}")
                result = await self.broker.request(turn.msg, kind, payload, label=session.sid)
            elif turn is not None and kind == "question" and isinstance(payload, dict):
                result = await self._question(session, turn, payload)
        finally:
            await self.supervisor.reply_interrupt(key, str(frame.get("id")), result)

    async def _question(self, session: _Session, turn: _Turn, payload: dict) -> dict | None:
        from novacode_cli.remote.questions import question_text, read_answer

        retract = await turn.msg.ask_fn(question_text(payload))
        session.question = future = asyncio.get_running_loop().create_future()
        try:
            return read_answer(await future, payload.get("options") or [])
        except asyncio.CancelledError:
            if not future.cancelled():
                raise
            return None
        finally:
            session.question = None
            await retract()

    async def shutdown(self) -> None:
        """Close every worker, then the worktrees that hold no work."""
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        sessions, self.sessions = list(self.sessions.values()), {}
        await asyncio.gather(*(self._end(s) for s in sessions), return_exceptions=True)


# -- the terminal side -----------------------------------------------------------------------


class _Keys:
    """Lines typed in the terminal: the answer to a pairing request, else a command."""

    def __init__(self) -> None:
        self.lines: asyncio.Queue[str | None] = asyncio.Queue()
        self.answer: asyncio.Future | None = None
        self.open = sys.stdin is not None and sys.stdin.isatty()

    def start(self) -> None:
        if self.open:
            loop = asyncio.get_running_loop()
            threading.Thread(target=self._read, args=(loop,), daemon=True).start()

    def _read(self, loop: asyncio.AbstractEventLoop) -> None:
        # os.read, not input(): a thread parked inside sys.stdin holds its lock, and the
        # interpreter then aborts at exit.
        with contextlib.suppress(OSError, RuntimeError):
            while data := os.read(0, 4096):
                for line in data.decode("utf-8", "replace").splitlines():
                    loop.call_soon_threadsafe(self._line, line.strip().lower())

    def _line(self, line: str) -> None:
        if self.answer is not None and not self.answer.done():
            if line:
                self.answer.set_result(line in ("y", "yes"))
            return
        self.lines.put_nowait(line)

    async def confirm(self, name: str, platform: str, code: str) -> bool:
        """Ask here before a phone is paired; no answer, or no terminal, is a no."""
        if not self.open:
            _say(f"{name} asked to pair. Run nova rc in a terminal to answer.")
            return False
        _say(
            f"\n{name} ({platform or 'phone'}) wants to control the Nova sessions on this "
            f"computer from anywhere.\nAllow it only if the phone shows the code  {code}\n"
            "Pair this phone? (y/n)"
        )
        self.answer = asyncio.get_running_loop().create_future()
        try:
            allowed = await asyncio.wait_for(self.answer, PAIR_WAIT)
        except TimeoutError:
            allowed = False
        finally:
            self.answer = None
        _say("Paired." if allowed else "Not paired.")
        return allowed


def _say(text: str) -> None:
    from novacode_cli.config.config import console

    console.print(text, markup=False, highlight=False)


def _show_code(bridge: MobileBridge) -> None:
    from novacode_cli.commands.mobile_remote import pairing_qr
    from novacode_cli.config.config import console

    link = bridge.pairing_link()
    if not link:
        _say("Another NovaCode on this computer holds the phone connection: pair phones there.")
        return
    _say(pairing_qr(link) or "Paste this pairing link into the NovaConnect app:")
    console.print("  " + link, markup=False, soft_wrap=True)


def _menu() -> list[dict[str, str]]:
    """The commands a session worker really runs, and the skills, for the phone's ``/`` list."""
    from novacode_cli.commands.commands import _get_registry
    from novacode_cli.remote.command_menu import build_command_menu
    from novacode_cli.server.catalog import CATALOG
    from novacode_cli.skills.load import installed_skill_names
    from novacode_cli.skills.skills_prefs import effective_disabled

    registry = _get_registry()
    known = [n for n in CATALOG if n in OWN_COMMANDS + WORKER_COMMANDS or registry.get(n)]
    disabled = effective_disabled()
    skills = [name for name in installed_skill_names() if name not in disabled]
    return build_command_menu(
        [(n, CATALOG[n].help) for n in known if f"/{n}" not in REFUSED], skills
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nova rc",
        description="Run this folder's Nova sessions and drive them from the NovaConnect phone app.",
    )
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--relay", metavar="URL", help="NovaConnect relay to use (remembered)")
    where.add_argument("--local", action="store_true", help="this network only, without a relay")
    parser.add_argument("--port", type=int, help="port for --local")
    parser.add_argument("--new-code", action="store_true", help="unpair every phone first")
    return parser


async def _serve(args: argparse.Namespace) -> int:
    from novacode_cli.commands.mobile_remote import _mobile_bridge, handle_mobile_remote
    from novacode_cli.config.config import console, settings
    from novacode_cli.path_approval import check_path_approval
    from novacode_cli.remote.bridge import RemoteBridgeManager

    if not settings.get_onboarding_status():
        _say("Nova is not set up yet. Run nova once in this folder first.")
        return 1
    folder = Path.cwd().resolve()
    if not await check_path_approval(folder):
        _say("nova rc needs access to this folder.")
        return 1

    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    manager: RemoteBridgeManager = RemoteBridgeManager(queue)
    control, keys = RemoteControl(queue, folder, log=_say), _Keys()
    control.bridge_of = lambda: _mobile_bridge(manager)
    keys.start()
    command = "start mobile"
    command += f" --relay {args.relay}" if args.relay else " --local" if args.local else ""
    command += f" --port {args.port}" if args.port else ""
    command += " --new-code" if args.new_code else ""

    serving = None
    try:
        await handle_mobile_remote(command, None, manager, console, confirm=keys.confirm)
        if _mobile_bridge(manager) is None:
            return 1  # it said why
        control.bridge.launcher = control
        serving = asyncio.create_task(control.run())
        control.start()
        _say(
            f"\nnova rc is running in {folder}. Keep this terminal open and the computer awake.\n"
            + ("Enter shows a new code for another phone, q quits." if keys.open else "")
        )
        menu = await asyncio.to_thread(_menu)
        with contextlib.suppress(ValueError):
            await control.bridge.sync_command_menu(menu)
        while True:
            line = await keys.lines.get()
            if line in ("q", "quit", "exit"):
                return 0
            if line == "":
                with contextlib.suppress(ValueError):
                    _show_code(control.bridge)
    finally:
        _say("Closing the sessions…")
        if serving is not None:
            serving.cancel()
        await control.shutdown()
        await manager.stop_all()


def main(argv: list[str]) -> int:
    """Run ``nova rc`` until q or Ctrl+C."""
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_serve(args))
    except KeyboardInterrupt:
        return 0
