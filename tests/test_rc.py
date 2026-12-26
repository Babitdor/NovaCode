"""``nova rc``: the phone drives session processes, with no terminal interface between them."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from novacode_cli.path_approval import PathApprovalManager
from novacode_cli.remote import peers, rc
from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.mobile_bridge import MobileBridge
from tests.test_mobile_peers import free_port, rpc

pytestmark = pytest.mark.timeout(60)

# The worker's side of the protocol, without a model.
_WORKER = r"""
import json, os, sys
def out(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
def say(pid, text):
    out({"t": "ev", "prompt_id": pid, "c": "AssistantMessage", "d": {"text": text,
         "agent_name": "Nova", "agent_color": "cyan", "is_subagent": False}})
out({"t": "ready", "session_id": "saved-1", "thread_id": "t", "cwd": os.getcwd()})
running, held = None, []
modes = {"agent": "nova", "approval": "manual", "plan": False, "browser": False, "serena": False,
         "oracle": False, "prime": False, "passing": False}
for line in sys.stdin:
    m = json.loads(line)
    t, pid = m["t"], m.get("id")
    if t == "shutdown":
        break
    if t == "prompt":
        text = m["text"]
        if running and m.get("steer"):
            say(running, "steered: " + text)
            held.append(pid)
        elif text == "DIE":
            sys.stderr.write("boom\n"); sys.stderr.flush(); sys.exit(3)
        elif text == "TOOL":
            running = pid
            out({"t": "interrupt", "id": "i1", "kind": "tool", "payload":
                 {"action_requests": [{"name": "execute", "args": {"command": "ls"}}]}})
        elif text == "QUESTION":
            running = pid
            out({"t": "interrupt", "id": "i2", "kind": "question", "payload":
                 {"question": "Which db?", "options": ["sqlite", "postgres"]}})
        elif text == "SLOW":
            running = pid
            say(pid, "working")
        elif text == "/exit":
            out({"t": "turn_done", "id": pid, "ok": True})
            break
        else:
            say(pid, f"{text} auto={m.get('auto_approve')} in {os.getcwd()} resumed={sys.argv[1:]}")
            out({"t": "turn_done", "id": pid, "ok": True})
    elif t == "interrupt_reply":
        say(running, "decided: " + json.dumps(m["result"]))
        out({"t": "turn_done", "id": running, "ok": True})
        running = None
    elif t == "modes":
        reply = {"t": "modes", "id": pid, "running": running is not None}
        if m.get("mode") == "serena":
            reply["error"] = "Serena is not set up."
        elif "mode" in m:
            modes[m["mode"]] = m["value"]
        out({**reply, "values": modes})
    elif t == "cancel" and running:
        for p in [running, *held]:
            out({"t": "turn_done", "id": p, "ok": False})
        running, held = None, []
"""


@pytest.fixture
async def phone(tmp_path, monkeypatch):
    """A running ``RemoteControl`` behind a bridge, in an approved Git repository."""
    home, repo = tmp_path / "home", tmp_path / "shop"
    home.mkdir()
    repo.mkdir()
    monkeypatch.setattr("novacode_cli.config.config.HOME_DIR", home)
    for variable in ("HOME", "USERPROFILE"):  # where folder approvals are kept
        monkeypatch.setenv(variable, str(home))
    PathApprovalManager().approve_path(repo, recursive=True)
    queue: asyncio.Queue = asyncio.Queue()
    bridge = MobileBridge(BridgeConfig(RemotePlatform.MOBILE, "t" * 43, "0"), queue, port=0)
    bridge._connected = True
    control = rc.RemoteControl(
        queue, repo, log=lambda _text: None, argv=[sys.executable, "-c", _WORKER]
    )
    control.bridge_of = lambda: bridge
    bridge.launcher = control
    serving = asyncio.create_task(control.run())
    yield Phone(bridge, control, repo)
    serving.cancel()
    await control.shutdown()


class Phone:
    def __init__(self, bridge, control, repo):
        self.bridge, self.control, self.repo = bridge, control, repo

    async def call(self, name, **args):
        value, error = await rpc(self.bridge, name, args)
        assert not error, value
        return value

    async def refused(self, name, **args):
        value, error = await rpc(self.bridge, name, args)
        assert error, value
        return value

    async def read(self, task="cli"):
        return await self.call("read_task", taskId=task, since=0)

    async def until(self, found, task="cli"):
        """The transcript once *found* holds for it."""
        async with asyncio.timeout(30):
            while not found(page := await self.read(task)):
                await asyncio.sleep(0.02)
        return page

    async def say(self, text, task="cli"):
        await self.call("send_message", taskId=task, text=text)

    async def idle(self, wanted, task="cli"):
        return await self.until(
            lambda p: p["state"] == "idle" and wanted in words(p), task
        )


def words(page) -> str:
    return "\n".join(str(i.get("text", "")) for i in page["items"])


def git(repo, *args):
    subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
        cwd=repo, check=True, capture_output=True,
    )


async def test_prompts_approvals_and_questions_reach_the_phone(phone):
    await phone.say("hello")
    page = await phone.idle("hello auto=False")
    assert str(phone.repo) in words(page)

    await phone.say("TOOL")
    page = await phone.until(lambda p: p["approvals"])
    assert '"execute"' in page["approvals"][0]["text"]
    await phone.call("respond_approval", id=page["approvals"][0]["id"], approve=True)
    assert '"type": "approve"' in words(await phone.idle("decided"))

    await phone.say("QUESTION")
    page = await phone.until(lambda p: any(i.get("open") for i in p["items"]))
    assert page["items"][-1]["options"] == ["sqlite", "postgres"]
    await phone.say("2")
    page = await phone.idle('"postgres"')
    assert not any(i.get("open") for i in page["items"])


async def test_steer_stop_and_refused_commands(phone):
    await phone.say("SLOW")
    await phone.until(lambda p: "working" in words(p))
    await phone.say("also this")
    await phone.until(lambda p: "steered: also this" in words(p))
    await phone.say("/stop")
    page = await phone.idle("/stop")
    assert "✖" not in words(page), "a stopped turn is not a failure"
    await phone.say("/auto-approve on")
    await phone.idle("Approvals stay on")
    await phone.say("/stop")
    await phone.idle("Nothing is running")

    # Stopping a turn that waits for an approval rejects it.
    await phone.say("TOOL")
    await phone.until(lambda p: p["approvals"])
    await phone.say("/stop")
    page = await phone.until(lambda p: not p["approvals"])
    assert '"approve"' not in words(page)

    await phone.say("SLOW")
    await phone.until(lambda p: words(p).count("working") == 2)
    await phone.say("/redirect do that")
    await phone.idle("do that auto=False")


async def test_a_crashed_session_says_why_and_starts_again(phone):
    await phone.say("hello")
    await phone.idle("hello auto")
    await phone.say("DIE")
    await phone.idle("boom")
    assert phone.control.sessions[rc.ROOT].resume == "saved-1", "it continues the conversation"
    await phone.say("back")
    await phone.idle("back auto=False")


async def test_new_sessions_open_only_in_approved_folders(phone, tmp_path):
    (tmp_path / "secret").mkdir()
    listing = await phone.call("list_tasks")
    assert listing["launch"] == "rc" and not listing["tasks"][0]["closable"]
    folders = (await phone.call("launch_options", host="rc"))["folders"]
    assert [(f["name"], f["worktree"]) for f in folders] == [("shop", False)]

    for folder in (tmp_path / "secret", tmp_path / "missing", phone.repo / ".."):
        answer = await phone.refused("create_task", title="x", folder=str(folder))
        assert "not approved" in answer
    assert "Git" in await phone.refused(
        "create_task", title="x", folder=str(phone.repo), worktree=True
    )

    made = [
        (await phone.call("create_task", title=f"job {n}", folder=str(phone.repo)))["taskId"]
        for n in range(3)
    ]
    assert "close one" in await phone.refused("create_task", title="fifth")
    await phone.say("hi", made[0])
    await phone.idle("hi auto=False", made[0])

    # Closing one makes room; the main session cannot be closed; /exit closes too.
    assert "main session" in await phone.refused("close_task", taskId="cli")
    await phone.call("close_task", taskId=made[0])
    assert "closed" in await phone.refused("read_task", taskId=made[0])
    await phone.say("/exit", made[1])
    async with asyncio.timeout(20):
        while len((await phone.call("list_tasks"))["tasks"]) > 2:
            await asyncio.sleep(0.02)


async def test_a_worktree_session_is_separate_and_keeps_its_work(phone):
    (phone.repo / "app").mkdir()
    (phone.repo / "app" / "a.txt").write_text("a", encoding="utf-8")
    for args in (["init"], ["add", "."], ["commit", "-m", "first"]):
        git(phone.repo, *args)
    assert (await phone.call("launch_options"))["folders"][0]["worktree"] is True

    async def start(folder):
        task = (
            await phone.call("create_task", title="fix it", folder=str(folder), worktree=True)
        )["taskId"]
        await phone.say("where", task)
        page = await phone.idle("where auto=False", task)
        session = phone.control.sessions[task]
        assert str(session.folder) in words(page)
        return task, session

    (one, first), (two, second) = await start(phone.repo), await start(phone.repo / "app")
    assert first.root != second.root != phone.repo, "two sessions of one name do not share"
    assert second.folder == second.root / "app", "an approved subfolder opens as itself"
    approvals = PathApprovalManager()  # or the real worker would refuse to start there
    assert approvals.is_path_approved(first.folder) and approvals.is_path_approved(second.folder)
    assert not approvals.is_path_approved(second.root), "no more than the folder that was asked for"

    (second.folder / "new.txt").write_text("work", encoding="utf-8")
    for task in (one, two):
        await phone.call("close_task", taskId=task)
    async with asyncio.timeout(30):
        while first.root.exists() or phone.control._tasks:
            await asyncio.sleep(0.05)
    assert (second.folder / "new.txt").exists(), "work is never deleted"
    assert not PathApprovalManager().is_path_approved(first.folder)


async def test_the_phone_reaches_nova_rc_behind_another_novacode(phone, monkeypatch):
    """The phone talks to the NovaCode that holds the relay; nova rc may be the other one."""
    port, token = free_port(), "peer-token-" + "x" * 32
    phone.bridge._port, phone.bridge._peer_token = port, token
    phone.bridge._ready.clear()
    serving = asyncio.create_task(phone.bridge.run())
    assert await phone.bridge.wait_for_ready()
    leader = MobileBridge(
        BridgeConfig(RemotePlatform.MOBILE, "z" * 43, "0"), asyncio.Queue(), port=0
    )
    leader.role = peers.LEADER
    peer = peers.Peer(4343, 0.0, peers.FOLLOWER, phone.bridge._group, port=port, token=token)
    monkeypatch.setattr(peers, "followers", lambda: [peer])
    try:
        listing, _ = await rpc(leader, "list_tasks", {})
        assert listing["launch"] == "4343:rc"
        made, error = await rpc(
            leader, "create_task", {"host": listing["launch"], "title": "far", "folder": ""}
        )
        assert not error and made["taskId"].startswith("4343:s-")
        listing, _ = await rpc(leader, "list_tasks", {})
        far = next(t for t in listing["tasks"] if t["id"] == made["taskId"])
        assert far["closable"] and far["group"] == "shop"
        _, error = await rpc(leader, "close_task", {"taskId": made["taskId"]})
        assert not error

        monkeypatch.setattr(peers, "followers", list)
        listing, _ = await rpc(leader, "list_tasks", {})
        assert "launch" not in listing
        answer, error = await rpc(leader, "create_task", {"title": "x"})
        assert error and "nova rc" in answer
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)
        await leader.stop()


async def test_the_mode_pill_works_without_a_terminal(phone):
    from novacode_cli.config.nova_config import NovaConfig

    def by_id(answer):
        return {m["id"]: m for m in answer["modes"]}

    async def put(mode, value):
        return by_id(await phone.call("set_mode", taskId="cli", id=mode, value=value))

    assert "approval" not in by_id(await phone.call("read_modes", taskId="cli")), "no process yet"
    phone.control.start()  # as nova rc does when it starts
    async with asyncio.timeout(30):  # the session's own modes once its process is up
        while "approval" not in (modes := by_id(await phone.call("read_modes", taskId="cli"))):
            await asyncio.sleep(0.05)
    assert modes["agent"]["value"] == "nova" and {"lite", "code", "freehand"} <= set(modes)
    assert modes["approval"]["value"] == "manual"

    assert (await put("approval", "acceptEdits"))["approval"]["value"] == "acceptEdits"
    assert (await put("approval", "plan"))["approval"]["value"] == "plan", "the session's, in its process"
    assert (await put("agent", "nora"))["agent"]["value"] == "nora"
    assert (await put("code", False))["code"]["value"] is False, "the computer's, saved here"
    assert not NovaConfig().get_code_mode_enabled()
    assert (await put("lite", "ponytail"))["strength"]["value"] == "full"
    assert "Serena is not set up" in await phone.refused(
        "set_mode", taskId="cli", id="serena", value=True
    )
    assert "no such setting" in await phone.refused(
        "set_mode", taskId="cli", id="agent", value="mallory"
    )

    await phone.say("SLOW")
    await phone.until(lambda p: "working" in words(p))
    assert "Nova is working" in await phone.refused("set_mode", taskId="cli", id="approval", value="manual")
    assert (await put("oracle", True))["oracle"]["value"] is True, "this one waits for nothing"


async def test_a_session_process_switches_its_own_modes(monkeypatch):
    from novacode_cli.agents import serena_mode
    from novacode_cli.sessions.worker import SessionWorker
    from novacode_cli.states.Session import SessionState

    sent: list[dict] = []
    state = SessionState()
    worker = SessionWorker(agent=None, assistant_id=None, session_state=state, emit=sent.append)

    async def ask(**change):
        await worker._modes({"id": "m", **change})
        return sent.pop()

    assert (await ask())["values"]["agent"] == "nova"
    state.browser_mode_enabled = True
    values = (await ask(mode="agent", value="nora"))["values"]
    assert values["agent"] == "nora" and values["browser"] is False, "as the terminal's picker"
    for mode, flag in (("plan", "plan_mode_enabled"), ("prime", "prime_enabled"),
                       ("passing", "handoff_enabled"), ("oracle", "oracle_enabled")):
        assert (await ask(mode=mode, value=True))["values"][mode] is True, mode
        assert getattr(state, flag) is True
        assert (await ask(mode=mode, value=False))["values"][mode] is False, mode
    monkeypatch.setattr(serena_mode, "serena_mcp_ready", lambda: (False, "Serena is not set up."))
    assert (await ask(mode="serena", value=True))["error"] == "Serena is not set up."
    assert "not available" in (await ask(mode="auto_approve", value=True))["error"]
    assert not state.auto_approve
    assert (await ask(mode="approval", value="acceptEdits"))["values"]["approval"] == "acceptEdits"
    assert state.auto_approve is True
    assert (await ask(mode="approval", value="plan"))["values"]["approval"] == "plan"
    assert state.plan_mode_enabled is True and state.auto_approve is False
    assert (await ask(mode="approval", value="manual"))["values"]["approval"] == "manual"
    assert not state.plan_mode_enabled and not state.auto_approve


async def test_pairing_is_answered_in_the_terminal():
    keys = rc._Keys()
    keys.open = False
    assert await keys.confirm("Pixel", "android", "123456") is False, "nobody there to ask"
    keys.open = True
    for typed, allowed in (("y", True), ("n", False), ("what", False)):
        asking = asyncio.create_task(keys.confirm("Pixel", "android", "123456"))
        await asyncio.sleep(0)
        keys._line("")  # a stray Enter is not an answer
        assert not asking.done()
        keys._line(typed)
        assert await asking is allowed
    keys._line("q")
    assert keys.lines.get_nowait() == "q", "outside a request it is a command"


def test_rc_is_dispatched_without_the_agent(monkeypatch):
    from novacode_cli import entrypoint

    seen = []
    monkeypatch.setattr("novacode_cli.windows_launcher.supervise", lambda _args: None)
    monkeypatch.setattr(rc, "main", lambda argv: seen.append(argv) or 0)
    for name in ("rc", "remote-control"):
        monkeypatch.setattr(sys, "argv", ["nova", name, "--help"])
        with pytest.raises(SystemExit) as end:
            entrypoint.cli_main()
        assert end.value.code == 0
    assert seen == [["--help"], ["--help"]]


def test_the_menu_lists_what_a_worker_runs():
    names = {row["command"] for row in rc._menu()}
    assert {"stop", "redirect", "goal", "compact", "model"} <= names
    assert not {"remote", "auto_approve", "tabs"} & names
