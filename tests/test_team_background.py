"""Team mode in the background: the lead's turn ends, teammates work on, Nova wakes up."""

from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from novacode_cli import ui_events as ev
from novacode_cli.core.profile_workers import ProfileWorkers, TeamInboxMiddleware, summon_agent
from novacode_cli.states.Session import SessionState


def _graph(model):  # noqa: ANN001, ANN202
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    from novacode_cli.agents.profiles import AgentProfileMiddleware

    return create_agent(
        model,
        [summon_agent],
        middleware=[AgentProfileMiddleware("nova"), TeamInboxMiddleware()],
        checkpointer=InMemorySaver(),
    )


def _lead_model():  # noqa: ANN202
    """Turn 1: start Bambi and end the turn. Wake turn: answer Bambi's report."""
    from langchain_core.messages import ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from tests.test_prime import Model

    class Lead(Model):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN003, ARG002
            text = " ".join(str(m.content) for m in messages)
            if "Report from Bambi" in text:
                reply = AIMessage("Verified the fix. Final report: shared temp dir, now per-test.")
            elif isinstance(messages[-1], ToolMessage):
                reply = AIMessage("Bambi is on the flaky upload test. Ask me anything meanwhile.")
            else:
                reply = AIMessage(
                    "",
                    tool_calls=[{"id": "start", "name": "summon_agent",
                                 "args": {"agent": "bambi", "task": "Find the flake"}}],
                )
            return ChatResult(generations=[ChatGeneration(message=reply)])

    return Lead(responses=[])


@pytest.fixture
def bambi(monkeypatch):  # noqa: ANN001, ANN201
    """A Bambi worker that finishes only when released, reporting like the real one."""
    release = asyncio.Event()

    async def run(self, agent, task, row):  # noqa: ANN001, ANN202
        self.activity[agent] = time.monotonic()
        await release.wait()
        self.events.put_nowait(ev.TeamNote(agent, "team", "Root cause: shared temp dir.", "speech"))
        self.reports[row.task_id] = (agent, "Root cause: shared temp dir; fixed per-test.")
        return {"agent": agent.title(), "status": "done", "result": "Root cause found."}

    monkeypatch.setattr(ProfileWorkers, "run", run)
    return release


def _session(*, background: bool) -> SessionState:
    session = SessionState()
    session.agent_profile = "team"
    session.team_async = background
    return session


async def test_the_lead_hands_out_work_ends_its_turn_and_is_woken_with_the_report(bambi):
    from novacode_cli.core.agent_loop import iterate_agent_events
    from novacode_cli.tui.app import TEAM_WAKE_PROMPT

    graph, session = _graph(_lead_model()), _session(background=True)
    async with asyncio.timeout(20):
        first = [e async for e in iterate_agent_events("Fix the flaky upload test", graph, None, session)]
    assert any(
        isinstance(e, ev.AssistantMessage) and e.text.startswith("Bambi is on") for e in first
    ), "the turn ended while Bambi was still working"
    team = session._team_workers
    assert team is not None, "the team outlives the turn"
    assert team.working() == ["bambi"]
    assert team.keep_alive()
    assert any(isinstance(e, ev.TeamNote) and e.to == "bambi" for e in first), "the brief was shown"

    bambi.set()
    await asyncio.wait_for(team.running["bambi"], 5)
    between = [team.events.get_nowait() for _ in range(team.events.qsize())]
    assert any(isinstance(e, ev.TeamNote) and e.kind == "speech" for e in between), (
        "Bambi's reply waits for the UI between turns"
    )
    assert team.lead_mail()

    async with asyncio.timeout(20):
        woken = [e async for e in iterate_agent_events(TEAM_WAKE_PROMPT, graph, None, session)]
    assert any(
        isinstance(e, ev.AssistantMessage) and e.text.startswith("Verified the fix") for e in woken
    ), "Nova read the report and answered it"
    assert session._team_workers is None, "everyone reported and Nova integrated: the team ends"
    saved = await graph.aget_state({"configurable": {"thread_id": session.thread_id}})
    assert any("Report from Bambi" in str(m.content) for m in saved.values["messages"])


async def test_a_user_turn_meanwhile_is_the_same_team_and_keeps_it_working(bambi):
    from novacode_cli.core.agent_loop import iterate_agent_events

    graph, session = _graph(_lead_model()), _session(background=True)
    async with asyncio.timeout(20):
        [_ async for _ in iterate_agent_events("Fix the flaky upload test", graph, None, session)]
    team = session._team_workers
    async with asyncio.timeout(20):
        [_ async for _ in iterate_agent_events("What does upload.py do?", graph, None, session)]
    assert session._team_workers is team, "the same team, not a fresh one"
    assert team.working() == ["bambi"], "a chat turn does not stop the team"
    bambi.set()
    await team.close()


async def test_outside_the_tui_the_lead_still_keeps_the_floor(bambi):
    """Headless and the server run one turn and exit: never leave teammates behind."""
    from novacode_cli.core.agent_loop import iterate_agent_events

    graph, session = _graph(_lead_model()), _session(background=False)
    asyncio.get_running_loop().call_later(0.5, bambi.set)
    async with asyncio.timeout(20):
        events = [e async for e in iterate_agent_events("Fix the flaky upload test", graph, None, session)]
    texts = [e.text for e in events if isinstance(e, ev.AssistantMessage)]
    assert texts[-1].startswith("Verified the fix"), "the lead waited for the report in-turn"
    assert session._team_workers is None


async def test_a_drainer_between_turns_never_takes_a_turns_graph_chunks():
    workers = ProfileWorkers(object(), None, None, _session(background=True), None)

    async def graph():  # noqa: ANN202
        for n in range(20):
            await asyncio.sleep(0)
            yield ("chunk", n)

    stolen = []

    async def drain():  # noqa: ANN202 - a UI draining team events concurrently
        while True:
            stolen.append(await workers.events.get())

    drainer = asyncio.create_task(drain())
    workers.events.put_nowait(ev.TeamNote("bambi", "nova", "hi"))
    seen = [item async for item in workers.merge_stream(graph())]
    drainer.cancel()
    assert [x for x in seen if isinstance(x, tuple)] == [("chunk", n) for n in range(20)]
    assert all(not isinstance(x, tuple) for x in stolen), "no graph chunk left the turn"
    notes = [x for x in seen + stolen if isinstance(x, ev.TeamNote)]
    assert len(notes) == 1, "the team event reached exactly one consumer"
    assert workers.attached == 0


async def test_a_silent_teammate_is_given_up_on_and_nova_is_told(bambi):
    from novacode_cli.core import profile_workers as pw

    workers = ProfileWorkers(object(), None, None, _session(background=True), None)
    workers.running["bambi"] = asyncio.create_task(asyncio.sleep(30))
    workers.activity["bambi"] = time.monotonic() - pw.TEAM_IDLE_SECONDS - 1
    assert workers.keep_alive()
    assert workers.sweep_stalled() == ["bambi"]
    assert workers.working() == []
    assert workers.lead_mail(), "Nova hears about it"
    assert "Finish with what the team has" in workers.mailbox["nova"][0][1]
    workers.mailbox.clear()
    assert not workers.keep_alive(), "the team can end"
    future = asyncio.get_running_loop().create_future()
    workers.running["serena"] = asyncio.create_task(asyncio.sleep(30))
    workers.activity["serena"] = 0.0
    workers.asking["serena"] = future
    assert workers.sweep_stalled() == [], "waiting for your approval is not silence"
    await workers.close()
    for task in workers.running.values():
        task.cancel()


# -- the TUI side ----------------------------------------------------------------


def _app(session, **extra):  # noqa: ANN001, ANN003, ANN202
    from novacode_cli.tui.app import NovaApp

    rendered, woken = [], []

    async def render(event):  # noqa: ANN001, ANN202
        rendered.append(event)

    app = SimpleNamespace(
        session_state=session,
        _turn_active=False,
        _render=render,
        _schedule_team_wake=lambda: woken.append(True),
        notify=lambda *a, **k: None,
        **extra,
    )
    app._live_team = lambda: NovaApp._live_team(app)
    return app, rendered, woken


async def test_between_turns_the_tui_shows_the_team_and_wakes_nova_with_its_mail():
    from novacode_cli.tui.app import NovaApp

    session = _session(background=True)
    team = ProfileWorkers(object(), None, None, session, None)
    session._team_workers = team
    team.running["bambi"] = asyncio.create_task(asyncio.sleep(30))
    team.activity["bambi"] = time.monotonic()
    team.events.put_nowait(ev.TeamNote("bambi", "nova", "Found it"))
    team.mailbox["nova"] = [("bambi", "Found it")]
    app, rendered, woken = _app(session)
    watcher = asyncio.create_task(NovaApp._team_watch(app, team))
    for _ in range(40):
        await asyncio.sleep(0.05)
        if rendered and woken:
            break
    assert [e.text for e in rendered] == ["Found it"]
    assert woken, "Nova is woken while no turn is running"

    woken.clear()
    team.attached = 1  # a turn is streaming the team's events itself
    await asyncio.sleep(0.4)  # the watcher notices and steps aside
    team.events.put_nowait(ev.TeamNote("bambi", "nova", "Mid-turn"))
    await asyncio.sleep(0.4)
    assert [e.text for e in rendered] == ["Found it"], "the turn shows it, not the watcher"

    team.running["bambi"].cancel()
    team.mailbox.clear()
    team.reports.clear()
    await asyncio.wait_for(watcher, 3)
    assert app._team_watching is False, "the watcher ends with the team"


async def test_the_wake_turn_runs_as_the_lead_and_restores_your_agent():
    from novacode_cli.tui.app import TEAM_WAKE_PROMPT, NovaApp

    session = _session(background=True)
    session.agent_profile = "bambi"  # you switched to talk to Bambi alone
    seen = {}

    async def stream_prompt(text):  # noqa: ANN001, ANN202
        seen["profile"], seen["text"] = session.agent_profile, text
        return True

    notes = []

    async def show(note):  # noqa: ANN001, ANN202
        notes.append(note)

    app = SimpleNamespace(session_state=session, _stream_prompt=stream_prompt, _show_team_note=show)
    wake = getattr(NovaApp._team_wake_turn, "__wrapped__", NovaApp._team_wake_turn)
    await wake(app)
    assert seen == {"profile": "team", "text": TEAM_WAKE_PROMPT}
    assert session.agent_profile == "bambi"
    assert notes[0].text == "Reading the team's updates."
    assert TEAM_WAKE_PROMPT.startswith("[Team update]")


async def test_at_mentions_reach_a_background_teammate_and_clear_stops_the_team():
    from novacode_cli.tui.app import NovaApp

    session = _session(background=True)
    team = ProfileWorkers(object(), None, None, session, None)
    session._team_workers = team
    team.tasks["w1"] = team.running["bambi"] = asyncio.create_task(asyncio.sleep(30))
    watched = []
    app, _rendered, _woken = _app(session, _watch_team=lambda: watched.append(True))
    assert NovaApp._route_team_mention(app, "@Bambi: it only fails on CI")
    assert team.mailbox["bambi"] == [("you", "it only fails on CI")]
    assert watched, "the watcher shows your message between turns"
    assert not NovaApp._route_team_mention(app, "plain text goes to Nova")
    assert not NovaApp._route_team_mention(app, "@serena are you there?"), "not working: to Nova"

    await NovaApp._stop_team(app, "the conversation was cleared")
    assert session._team_workers is None
    await asyncio.sleep(0)
    assert team.running["bambi"].cancelled(), "teammates of a cleared conversation stop"


def test_the_leads_instructions_match_the_mode():
    from novacode_cli.agents.profiles import AgentProfileMiddleware
    from novacode_cli.config.plan_mode import active_plan_session
    from tests.test_agent_profiles import _prepare

    background = _session(background=True)
    token = active_plan_session.set(background)
    try:
        from langchain.agents.middleware.types import ModelRequest
        from langchain_core.messages import SystemMessage

        from tests.test_prime import Model

        request = ModelRequest(
            model=Model(responses=[]), tools=[summon_agent], messages=[],
            system_message=SystemMessage("Base"), state={},
        )
        prompt = AgentProfileMiddleware()._prepare(request).system_message.text
    finally:
        active_plan_session.reset(token)
    assert "end your turn" in prompt and "[Team update]" in prompt
    assert "Do not wait or poll for teammates." in prompt
    held = _prepare("team", tools=[summon_agent])[1].system_message.text
    assert "Your turn does not end while a teammate is still working" in held
    assert not re.search(r"\[Team update\]", held)
