"""Composer profiles preserve their tool boundary and worker identity."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import SystemMessage

from novacode_cli import ui_events as ev
from novacode_cli.agents.profiles import (
    AgentProfileMiddleware,
    autoresearch_playbook,
    current_profile,
)
from novacode_cli.config.plan_mode import active_plan_session
from novacode_cli.core.profile_workers import ProfileWorkers, current_workers, summon_agent
from novacode_cli.core.subagent_tasks import format_context, panel_body
from novacode_cli.mcp.generic import MCPInput, build_mcp_tool, resolve_target

PROFILES = ("nova", "serena", "ralph", "nora", "bambi")
PERSONALITY = {
    "nova": ("the integrator", "steady, warm and decisive"),
    "serena": ("the surgeon", "precise, composed and quietly exacting"),
    "ralph": ("the experimenter", "relentless, upbeat and scrappy"),
    "nora": ("the researcher", "curious, sceptical and patient"),
    "bambi": ("the ghost-bug hunter", "dry, nocturnal and obsessively focused"),
}


def _prepare(profile, *, planning=False, tools, default=None):
    from tests.test_prime import Model

    token = active_plan_session.set(
        SimpleNamespace(agent_profile=profile, plan_mode_enabled=planning)
    )
    request = ModelRequest(
        model=Model(responses=[]),
        tools=tools,
        messages=[],
        system_message=SystemMessage("Base instructions"),
        state={},
    )
    try:
        return request, AgentProfileMiddleware(default)._prepare(request)
    finally:
        active_plan_session.reset(token)


@pytest.mark.parametrize("profile", PROFILES)
def test_every_agent_gets_its_own_personality_and_the_same_tools(profile):
    """Agents differ in who they are and how they work, never in what they can call."""
    tools = [summon_agent, autoresearch_playbook]
    request, prepared = _prepare(profile, tools=tools)
    assert prepared.tools == request.tools == tools
    prompt = prepared.system_message.text
    assert "Base instructions" in prompt
    role, temperament = PERSONALITY[profile]
    assert f"You are {profile.title()}, {role}." in prompt
    assert temperament in prompt
    assert "Your personality: " in prompt
    for other in set(PROFILES) - {profile}:
        assert f"You are {other.title()}," not in prompt


def test_the_default_agent_is_nova_but_planners_and_custom_agents_get_no_personality():
    """No selection means Nova, for the main agent only."""
    _request, prepared = _prepare(None, tools=[], default="nova")
    assert "You are Nova, the integrator." in prepared.system_message.text
    _request, prepared = _prepare(None, tools=[])
    assert prepared.system_message.text == "Base instructions"
    # An explicit choice always wins over the default.
    _request, prepared = _prepare("serena", tools=[], default="nova")
    assert "You are Serena, the surgeon." in prepared.system_message.text
    assert "You are Nova," not in prepared.system_message.text


def test_the_personalities_and_approaches_are_distinct():
    prompts = {
        profile: _prepare(profile, tools=[])[1].system_message.text for profile in PROFILES
    }
    assert len(set(prompts.values())) == len(PROFILES)
    # Each approach is its own, not a reworded copy of the others.
    assert "Mapping before moving" in prompts["nova"]
    assert "Locating before reading" in prompts["serena"]
    assert "Framing it" in prompts["nora"]
    assert "Defining done as a measurement" in prompts["ralph"]
    assert "Making it happen on demand" in prompts["bambi"]
    assert "Killing one hypothesis at a time" in prompts["bambi"]


@pytest.mark.parametrize("profile", [None, *PROFILES])
@pytest.mark.parametrize(
    ("planning", "has_tool", "can_summon"),
    [(False, True, True), (True, True, False), (False, False, False)],
)
def test_handoff_guidance_follows_the_tool_and_mode_not_the_agent(
    profile, planning, has_tool, can_summon
):
    _request, prepared = _prepare(
        profile, planning=planning, tools=[summon_agent] if has_tool else []
    )
    prompt = prepared.system_message.text
    assert ("Use summon_agent" in prompt) == can_summon
    if can_summon:
        for name in ("Nova", "Serena", "Nora", "Ralph", "Bambi"):
            assert name in prompt
        assert "choose by approach, not capability" in prompt


@pytest.mark.parametrize("profile", PROFILES)
def test_no_agent_is_gated_by_connected_tools(profile, monkeypatch):
    """The same inventory is advertised, discoverable and callable for every agent."""
    from novacode_cli.agents.code_mode import _native_tools

    servers = [
        ("serena", "find_symbol"),
        ("obscura", "browser_navigate"),
        ("browser-use", "browser_exec"),
    ]
    tools = [
        SimpleNamespace(
            name=f"{server}_{raw}",
            metadata={"nova_mcp_server": server, "nova_mcp_tool": raw},
        )
        for server, raw in servers
    ]
    mcp = SimpleNamespace(
        tools=tools,
        _tools_cache=[
            {"server": server, "skill_alias": raw, "name": tool.name, "description": raw}
            for (server, raw), tool in zip(servers, tools, strict=True)
        ],
    )
    token = current_profile.set(profile)
    try:
        catalog = build_mcp_tool(mcp).invoke({"action": "list"})
        assert [entry["server_name"] for entry in catalog["tools"]] == [s for s, _ in servers]
        for tool, (server, raw) in zip(tools, servers, strict=True):
            assert resolve_target(mcp, MCPInput(server_name=server, tool_name=raw)) is tool
        native = [
            autoresearch_playbook,
            autoresearch_playbook.model_copy(update={"name": "read_file"}),
            autoresearch_playbook.model_copy(update={"name": "write_file"}),
            autoresearch_playbook.model_copy(update={"name": "task_create"}),
        ]
        request = SimpleNamespace(runtime=SimpleNamespace(tools=native))
        assert set(_native_tools(request)) == {
            "autoresearch_playbook",
            "read_file",
            "write_file",
            "task_create",
        }
        playbook = _native_tools(request)["autoresearch_playbook"].invoke({})
        assert "baseline" in playbook and "stopping condition" in playbook
    finally:
        current_profile.reset(token)


async def test_every_agent_can_summon_including_ralph(monkeypatch):
    from novacode_cli.states.Session import SessionState

    async def run(self, agent, task, row):
        return {"agent": agent.title(), "status": "done", "result": task}

    monkeypatch.setattr(ProfileWorkers, "run", run)
    session = SessionState()
    workers = ProfileWorkers(object(), None, None, session, None)
    worker_token = current_workers.set(workers)
    plan_token = active_plan_session.set(session)
    try:
        for profile, target in (("ralph", "nova"), ("nova", "ralph"), ("serena", "nora")):
            session.agent_profile = profile
            result = await summon_agent.coroutine(agent=target, task="Measure the baseline")
            assert result["status"] == "running", result
            done = await summon_agent.coroutine(worker_id=result["worker_id"])
            assert done["status"] == "done"
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)
        current_workers.reset(worker_token)


async def test_only_one_worker_per_agent_runs_at_a_time(monkeypatch):
    """One Nora, one Ralph, one Serena (and one Nova): a busy agent cannot be summoned again."""
    from novacode_cli.states.Session import SessionState

    release = asyncio.Event()

    async def run(self, agent, task, row):
        await release.wait()
        return {"agent": agent.title(), "status": "done", "result": task}

    monkeypatch.setattr(ProfileWorkers, "run", run)
    session = SessionState()
    workers = ProfileWorkers(object(), None, None, session, None)
    worker_token = current_workers.set(workers)
    plan_token = active_plan_session.set(session)
    try:
        started = {
            agent: await summon_agent.coroutine(agent=agent, task=f"{agent} job")
            for agent in ("nora", "serena", "ralph")
        }
        assert all(r["status"] == "running" for r in started.values()), started
        assert workers.budget == [1], "refused summons must not spend the delegation budget"

        for agent in ("nora", "serena", "ralph"):
            again = await summon_agent.coroutine(agent=agent, task="a second one")
            assert "already has a worker running" in again["error"], again
            assert started[agent]["worker_id"] in again["error"]
        assert workers.budget == [1] and len(workers.tasks) == 3

        # A nested worker shares the registry: it cannot start a second Nora either.
        nested = ProfileWorkers(object(), None, None, session, workers)
        nested_token = current_workers.set(nested)
        try:
            blocked = await summon_agent.coroutine(agent="nora", task="from below")
            assert "already has a worker running" in blocked["error"]
            assert started["nora"]["worker_id"] not in blocked["error"], "not this level's to collect"
        finally:
            current_workers.reset(nested_token)

        # Once a worker finishes, that agent can be summoned again.
        release.set()
        done = await summon_agent.coroutine(worker_id=started["nora"]["worker_id"])
        assert done["status"] == "done"
        release.clear()
        again = await summon_agent.coroutine(agent="nora", task="round two")
        assert again["status"] == "running", again
        release.set()
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)
        current_workers.reset(worker_token)


async def test_worker_runs_concurrently_and_reports_its_context(monkeypatch):
    from novacode_cli.states.Session import SessionState

    session = SessionState()
    session.token_tracker = SimpleNamespace(context_window_size=1_000_000)
    released = asyncio.Event()
    started = asyncio.Event()

    async def stream(prompt, _agent, _assistant, child, **_kwargs):
        assert prompt == "Read the docs"
        assert child.agent_profile == "nora"
        assert child.thread_id != session.thread_id
        yield ev.ToolCall("fetch_url", "Read the official docs", "", call_id="fetch")
        yield ev.ToolResult("200 OK", call_id="fetch")
        started.set()
        await released.wait()
        yield ev.ContextUsage(129000)
        yield ev.AssistantMessage("Evidence", agent_name="Nora", agent_color=None)
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    workers = ProfileWorkers(object(), None, None, session, None)
    worker_token = current_workers.set(workers)
    plan_token = active_plan_session.set(session)
    try:
        for profile in (None, "nora", "serena"):
            session.agent_profile = profile
            rejected = await summon_agent.coroutine(agent=profile or "nova", task="Duplicate")
            assert "cannot summon itself" in rejected["error"]
        assert not workers.tasks and workers.events.empty() and workers.budget == [4]
        session.agent_profile = None
        result = await summon_agent.coroutine(agent="nora", task="Read the docs")
        await asyncio.wait_for(started.wait(), 2)
        assert result["status"] == "running"
        assert not workers.tasks[result["worker_id"]].done()
        events = [workers.events.get_nowait() for _ in range(workers.events.qsize())]
        previews = [event for event in events if isinstance(event, ev.SubagentPreview)]
        assert [(p.task_id, p.kind, p.call_id) for p in previews] == [
            (result["worker_id"], "status", ""),
            (result["worker_id"], "tool", "fetch"),
            (result["worker_id"], "result", "fetch"),
        ]
        released.set()
        result = await summon_agent.coroutine(worker_id=result["worker_id"])
        assert result == {"agent": "Nora", "status": "done", "result": "Evidence"}
        row = [workers.events.get_nowait() for _ in range(workers.events.qsize())][-1]
        assert row.status == "done"
        expected = "ctx 129k/1.0M · 13% · 87% left"
        assert format_context(row.context_used, row.context_window) == expected
        assert any(expected in line.plain for line in panel_body([row], width=100, now=0).lines)
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)
        current_workers.reset(worker_token)


async def test_summon_tool_and_profile_persist_through_graph(monkeypatch):
    import json

    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from novacode_cli.core.agent_loop import iterate_agent_events
    from novacode_cli.core.profile_workers import _RESULT_PAGE_CHARS
    from novacode_cli.states.Session import SessionState
    from tests.test_prime import Model

    worker_reply = "Start of evidence\n" + ("x" * _RESULT_PAGE_CHARS) + "\nEnd of evidence"

    class AgentModel(Model):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            from langchain_core.outputs import ChatGeneration, ChatResult

            if messages[-1].text == "Check the documentation":
                reply = AIMessage(worker_reply)
            elif isinstance(messages[-1], ToolMessage) and messages[-1].tool_call_id == "start":
                worker_id = json.loads(messages[-1].text)["worker_id"]
                reply = AIMessage(
                    "",
                    tool_calls=[
                        {
                            "id": "wait",
                            "name": "summon_agent",
                            "args": {"worker_id": worker_id},
                        }
                    ],
                )
            elif isinstance(messages[-1], ToolMessage) and messages[-1].tool_call_id == "wait":
                result = json.loads(messages[-1].text)
                assert result["result"] == worker_reply[:_RESULT_PAGE_CHARS]
                assert result["next_offset"] == _RESULT_PAGE_CHARS
                start = next(
                    m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "start"
                )
                reply = AIMessage(
                    "",
                    tool_calls=[
                        {
                            "id": "next-page",
                            "name": "summon_agent",
                            "args": {
                                "worker_id": json.loads(start.text)["worker_id"],
                                "result_offset": result["next_offset"],
                            },
                        }
                    ],
                )
            elif isinstance(messages[-1], ToolMessage):
                result = json.loads(messages[-1].text)
                assert result["result"] == worker_reply[_RESULT_PAGE_CHARS:]
                assert "next_offset" not in result
                reply = AIMessage("Collected evidence")
            else:
                reply = AIMessage(
                    "",
                    tool_calls=[
                        {
                            "id": "start",
                            "name": "summon_agent",
                            "args": {"agent": "nora", "task": "Check the documentation"},
                        }
                    ],
                )
            return ChatResult(generations=[ChatGeneration(message=reply)])

    graph = create_agent(
        AgentModel(responses=[]),
        [summon_agent],
        middleware=[AgentProfileMiddleware()],
        checkpointer=InMemorySaver(),
    )
    session = SessionState()
    session.agent_profile = "nova"
    events = [event async for event in iterate_agent_events("Delegate", graph, None, session)]
    assert [(e.status, e.subagent_type) for e in events if isinstance(e, ev.SubagentTask)] == [
        ("running", "Nora"),
        ("done", "Nora"),
    ]
    assert any(
        e.text == "Collected evidence" and e.agent_name == "Nova"
        for e in events
        if isinstance(e, ev.AssistantMessage)
    )
    saved = await graph.aget_state({"configurable": {"thread_id": session.thread_id}})
    assert saved.values["messages"][-1].additional_kwargs["nova_agent_profile"] == "nova"


async def test_worker_approval_survives_parent_graph_resume(monkeypatch):
    import json

    from langchain.agents import create_agent
    from langchain.agents.middleware import HumanInTheLoopMiddleware
    from langchain.tools import tool
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langgraph.checkpoint.memory import InMemorySaver

    from novacode_cli.core.agent_loop import iterate_agent_events
    from novacode_cli.states.Session import SessionState
    from tests.test_prime import Model

    released = asyncio.Event()
    actions = []

    @tool("write_todos")
    async def parent_step() -> str:
        """Release the worker after the parent approval."""
        released.set()
        return "Released"

    @tool
    async def wait_for_parent() -> str:
        """Wait for the parent graph to resume."""
        await released.wait()
        return "Parent resumed"

    @tool
    async def checked_action() -> str:
        """Perform the worker action once after approval."""
        actions.append("ran")
        return "Worker approved"

    def call(name, args=None):
        return AIMessage("", tool_calls=[{"id": name, "name": name, "args": args or {}}])

    class AgentModel(Model):
        def _generate(self, messages, stop=None, run_manager=None, **_kwargs):
            last = messages[-1]
            if last.text == "Delegated task":
                reply = call("wait_for_parent")
            elif isinstance(last, ToolMessage):
                if last.name == "wait_for_parent":
                    reply = call("checked_action")
                elif last.name == "checked_action":
                    reply = AIMessage(last.text)
                elif last.name == "write_todos":
                    launch = next(
                        m for m in messages
                        if isinstance(m, ToolMessage) and m.name == "summon_agent"
                    )
                    worker_id = json.loads(launch.text)["worker_id"]
                    reply = call("summon_agent", {"worker_id": worker_id})
                    reply.tool_calls[0]["id"] = "collect"
                elif last.tool_call_id == "summon_agent":
                    reply = call("write_todos")
                else:
                    assert json.loads(last.text)["result"] == "Worker approved"
                    reply = AIMessage("Collected the approved result")
            else:
                reply = call("summon_agent", {"agent": "nova", "task": "Delegated task"})
            return ChatResult(generations=[ChatGeneration(message=reply)])

    agent = create_agent(
        AgentModel(responses=[]),
        [summon_agent, parent_step, wait_for_parent, checked_action],
        middleware=[
            AgentProfileMiddleware(),
            HumanInTheLoopMiddleware(interrupt_on={"write_todos": True, "checked_action": True}),
        ],
        checkpointer=InMemorySaver(),
    )
    session = SessionState()
    session.agent_profile = "serena"
    approvals = []
    events = []
    async with asyncio.timeout(30):
        async for event in iterate_agent_events("Delegate", agent, None, session):
            events.append(event)
            if isinstance(event, ev.InterruptRequest):
                approvals.extend(ar["name"] for ar in event.payload["action_requests"])
                assert not actions
                event.future.set_result({"decisions": [{"type": "approve"}]})
    assert approvals == ["write_todos", "checked_action"]
    assert actions == ["ran"]
    assert any(
        isinstance(event, ev.AssistantMessage) and event.text == "Collected the approved result"
        for event in events
    )


async def test_composer_agent_picker_keeps_draft_and_selects_any_agent():
    from textual.widgets import Button

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.agent_select import AgentSelectScreen
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.ui.ui_elements import TokenTracker
    from tests.test_tui_app import _SS, _FakeAgent, _wait_until

    state = _SS()
    app = NovaApp(
        agent=_FakeAgent(),
        session_state=state,
        assistant_id="nova-agent",
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="test-model",
    )
    async with app.run_test(size=(100, 40)) as pilot:
        prompt = app.query_one("#prompt", PromptInput)
        prompt.text = "Unsent draft"
        button = app.query_one("#agent-toggle", Button)
        button.press()
        assert await _wait_until(pilot, lambda: isinstance(app.screen, AgentSelectScreen))
        await pilot.press("right", "enter")
        assert await _wait_until(pilot, lambda: getattr(state, "agent_profile", None) == "serena")
        assert prompt.text == "Unsent draft"

        button.press()
        assert await _wait_until(pilot, lambda: isinstance(app.screen, AgentSelectScreen))
        await pilot.press("end", "left", "enter")
        assert await _wait_until(pilot, lambda: getattr(state, "agent_profile", None) == "bambi")
        assert "Bambi" in str(button.label)
        assert prompt.text == "Unsent draft"

        button.press()
        assert await _wait_until(pilot, lambda: isinstance(app.screen, AgentSelectScreen))
        await pilot.press("end", "enter")
        assert await _wait_until(pilot, lambda: getattr(state, "agent_profile", None) == "team")
        assert "Team" in str(button.label)
        assert prompt.text == "Unsent draft"


# --- Team mode -------------------------------------------------------------


def test_team_is_a_fifth_picker_entry_and_never_a_summon_target():
    from novacode_cli.agents.profiles import AGENT_COLORS, AGENT_SUMMARIES, profile_identity

    assert list(AGENT_COLORS) == ["nova", "serena", "ralph", "nora", "bambi", "team"]
    assert set(AGENT_SUMMARIES) == set(AGENT_COLORS)
    assert profile_identity("team")[0] == "Team"
    schema = summon_agent.args_schema.model_json_schema()
    assert "team" not in str(schema["properties"]["agent"])


def test_the_team_lead_is_nova_with_the_team_protocol():
    _request, prepared = _prepare("team", tools=[summon_agent])
    prompt = prepared.system_message.text
    assert "You are Nova, the integrator." in prompt
    assert "You are leading Team mode." in prompt
    assert "only for approvals and doubts" in prompt
    assert "Use summon_agent to hand a well-scoped task" not in prompt


def test_the_team_lead_does_not_run_a_team_while_planning():
    _request, prepared = _prepare("team", planning=True, tools=[summon_agent])
    prompt = prepared.system_message.text
    assert "You are Nova, the integrator." in prompt
    assert "You are leading Team mode." not in prompt


@pytest.mark.parametrize("profile", ["serena", "nora", "ralph", "bambi"])
def test_a_teammate_keeps_its_personality_and_learns_the_team_rules(profile):
    from tests.test_prime import Model

    session = SimpleNamespace(agent_profile=profile, plan_mode_enabled=False, team_member=True)
    token = active_plan_session.set(session)
    request = ModelRequest(
        model=Model(responses=[]),
        tools=[summon_agent],
        messages=[],
        system_message=SystemMessage("Base instructions"),
        state={},
    )
    try:
        prompt = AgentProfileMiddleware()._prepare(request).system_message.text
    finally:
        active_plan_session.reset(token)
    role, _temperament = PERSONALITY[profile]
    assert f"You are {profile.title()}, {role}." in prompt
    assert "You are working in Team mode." in prompt
    assert "Do not ask the user anything yourself." in prompt
    assert "Use summon_agent to hand a well-scoped task" not in prompt


def _team(session, monkeypatch=None, *, profile="team"):
    session.agent_profile = profile
    return ProfileWorkers(object(), None, None, session, None)


async def _as(profile, workers, call):
    """Run ``call`` as the given agent inside the team's worker context."""
    worker_token = current_workers.set(workers)
    profile_token = current_profile.set(profile)
    try:
        return await call()
    finally:
        current_profile.reset(profile_token)
        current_workers.reset(worker_token)


async def test_team_message_reaches_a_running_teammate_and_follows_the_rules(monkeypatch):
    from novacode_cli.core.profile_workers import team_message
    from novacode_cli.states.Session import SessionState

    release = asyncio.Event()

    async def run(self, agent, task, row):
        await release.wait()
        return {"agent": agent.title(), "status": "done", "result": task}

    monkeypatch.setattr(ProfileWorkers, "run", run)
    session = SessionState()
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    try:
        assert workers.team
        started = await _as("team", workers, lambda: summon_agent.coroutine(agent="nora", task="x"))
        assert started["status"] == "running"

        # The lead messages a running teammate; the teammate answers the lead.
        sent = await _as("team", workers, lambda: team_message.coroutine(to="nora", message="Use v2"))
        assert sent == {"delivered": True, "to": "Nora"}
        reply = await _as("nora", workers, lambda: team_message.coroutine(to="nova", message="Done"))
        assert reply["delivered"] is True
        assert workers.mailbox == {"nora": [("nova", "Use v2")], "nova": [("nora", "Done")]}

        # Teammates cannot reach an agent that is not running, themselves, or the lead's name via 'team'.
        missing = await _as("nora", workers, lambda: team_message.coroutine(to="serena", message="Hi"))
        assert "not running" in missing["error"]
        itself = await _as("nora", workers, lambda: team_message.coroutine(to="nora", message="Hi"))
        assert "yourself" in itself["error"]
        # The lead cannot summon Nova: the lead is Nova.
        lead_self = await _as("team", workers, lambda: summon_agent.coroutine(agent="nova", task="x"))
        assert "cannot summon itself" in lead_self["error"]
        release.set()
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)


async def test_team_message_is_unavailable_outside_team_mode():
    from novacode_cli.core.profile_workers import team_message
    from novacode_cli.states.Session import SessionState

    workers = _team(SessionState(), profile="nova")
    assert not workers.team
    result = await _as("nova", workers, lambda: team_message.coroutine(to="nora", message="Hi"))
    assert "only available in Team mode" in result["error"]


async def test_inbox_delivers_each_message_once_into_the_conversation():
    from novacode_cli.core.profile_workers import TeamInboxMiddleware
    from novacode_cli.states.Session import SessionState

    workers = _team(SessionState())
    workers.mailbox["serena"] = [("nora", "The API changed in v3"), ("nova", "Rebase first")]
    nested = ProfileWorkers(object(), None, None, SessionState(), workers)
    assert nested.team and nested.mailbox is workers.mailbox, "nested workers share the team"
    middleware = TeamInboxMiddleware()

    update = await _as("serena", nested, lambda: middleware.abefore_model({}, None))
    text = update["messages"][0].content
    assert "From Nora: The API changed in v3" in text and "From Nova: Rebase first" in text
    assert update["messages"][0].additional_kwargs["lc_source"] == "team_message"
    assert await _as("serena", nested, lambda: middleware.abefore_model({}, None)) is None
    # Nothing is delivered to an agent with no mail, or outside Team mode.
    assert await _as("nora", nested, lambda: middleware.abefore_model({}, None)) is None
    plain = _team(SessionState(), profile="nova")
    plain.mailbox["serena"] = [("nova", "ignored")]
    assert await _as("serena", plain, lambda: middleware.abefore_model({}, None)) is None


async def test_workers_started_by_the_team_lead_are_marked_as_team_members(monkeypatch):
    from novacode_cli.states.Session import SessionState

    seen = {}

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        seen["member"] = state.team_member
        seen["profile"] = state.agent_profile
        yield ev.AssistantMessage("ok", agent_name="Serena", agent_color=None)
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    worker_token = current_workers.set(workers)
    try:
        started = await summon_agent.coroutine(agent="serena", task="Trace the symbol")
        done = await summon_agent.coroutine(worker_id=started["worker_id"])
        assert done["status"] == "done" and done["result"] == "ok"
        assert seen == {"member": True, "profile": "serena"}
    finally:
        await workers.close()
        current_workers.reset(worker_token)
        active_plan_session.reset(plan_token)


async def test_team_messages_reach_a_real_agent_graph_and_persist_in_its_history():
    """The inbox hook works inside a compiled agent: seen by the model, kept in state."""
    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage, HumanMessage

    from novacode_cli.core.profile_workers import TeamInboxMiddleware
    from novacode_cli.states.Session import SessionState
    from tests.test_prime import Model

    seen = []

    class Recording(Model):
        def _generate(self, messages, *args, **kwargs):
            seen.append([m.content for m in messages if isinstance(m, HumanMessage)])
            return super()._generate(messages, *args, **kwargs)

    workers = _team(SessionState(), profile="team")
    workers.mailbox["nova"] = [("serena", "Found two callers to update")]
    agent = create_agent(
        Recording(responses=[AIMessage("noted")]), tools=[], middleware=[TeamInboxMiddleware()]
    )

    async def turn():
        return await agent.ainvoke({"messages": [HumanMessage("Refactor it")]})

    result = await _as("team", workers, turn)
    humans = [m.content for m in result["messages"] if isinstance(m, HumanMessage)]
    assert humans[0] == "Refactor it"
    assert "From Serena: Found two callers to update" in humans[1], humans
    assert any("Found two callers" in text for text in sum(seen, [])), "the model never saw it"
    assert not workers.mailbox.get("nova"), "delivered mail is consumed"


# --- Team notes: teammates' voices in the transcript ------------------------


def _drain(workers):
    return [workers.events.get_nowait() for _ in range(workers.events.qsize())]


async def test_a_team_message_and_a_teammates_report_become_team_notes(monkeypatch):
    from novacode_cli.core.profile_workers import team_message
    from novacode_cli.states.Session import SessionState

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        yield ev.AssistantMessage("Two callers found.", agent_name="Serena", agent_color=None)
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    worker_token = current_workers.set(workers)
    try:
        started = await summon_agent.coroutine(agent="serena", task="Trace the symbol")
        await _as("team", workers, lambda: team_message.coroutine(to="serena", message="Use v3"))
        done = await summon_agent.coroutine(worker_id=started["worker_id"])
        assert done["result"] == "Two callers found."
        notes = [e for e in _drain(workers) if isinstance(e, ev.TeamNote)]
        # The brief, the lead's message, then Serena speaking for herself in the chat.
        assert [(n.sender, n.to, n.kind, n.text) for n in notes] == [
            ("nova", "serena", "message", "Trace the symbol"),
            ("nova", "serena", "message", "Use v3"),
            ("serena", "team", "speech", "Two callers found."),
        ]
        assert workers.reports == {}, "a report the lead collected is not delivered again"
    finally:
        await workers.close()
        current_workers.reset(worker_token)
        active_plan_session.reset(plan_token)


async def test_outside_team_mode_workers_add_no_team_notes(monkeypatch):
    from novacode_cli.states.Session import SessionState

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        yield ev.AssistantMessage("Evidence", agent_name="Nora", agent_color=None)
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    workers = _team(session, profile="nova")
    plan_token = active_plan_session.set(session)
    worker_token = current_workers.set(workers)
    try:
        started = await summon_agent.coroutine(agent="nora", task="Read the docs")
        await summon_agent.coroutine(worker_id=started["worker_id"])
        assert not [e for e in _drain(workers) if isinstance(e, ev.TeamNote)]
    finally:
        await workers.close()
        current_workers.reset(worker_token)
        active_plan_session.reset(plan_token)


async def test_the_transcript_shows_team_notes_as_labelled_rows():
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.widgets import ChatMessage
    from novacode_cli.ui.ui_elements import TokenTracker
    from tests.test_tui_app import _SS, _FakeAgent

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await app._render(ev.TeamNote("serena", "nora", "The API moved to **v3**"))
        quiet = app._transcript().children[-1]
        assert isinstance(quiet, ChatMessage) and quiet.has_class("team")
        label = str(quiet.query_one(".role").render())
        assert "Serena" in label and "Nora" in label and "→" in label
        assert "v3" in quiet.raw_text and not quiet._collapsed

        reply = "\n".join(f"finding {i}" for i in range(12))
        await app._render(ev.TeamNote("nora", "team", reply, "speech"))
        row = app._transcript().children[-1]
        label = str(row.query_one(".role").render())
        assert row.has_class("nova") and not row.has_class("team")
        assert label.strip().startswith("Nora") and "→" not in label, "a teammate speaks as itself"
        assert not row._collapsed, "an ordinary reply reads inline"
        assert "finding 11" in row.raw_text

        essay = "\n".join(f"line {i}" for i in range(60))
        await app._render(ev.TeamNote("ralph", "team", essay, "speech"))
        assert app._transcript().children[-1]._collapsed, "a very long one starts folded"

        from textual.widgets import Static

        await app._render(ev.TeamNote("nova", "team", "Waiting for Nora.", "status"))
        line = app._transcript().children[-1]
        assert type(line) is Static and "Waiting for Nora." in str(line.render())


def test_headless_streams_describe_team_notes():
    from novacode_cli.headless.output import HeadlessOutput

    line = HeadlessOutput._map_event(ev.TeamNote("nora", "nova", "Done", "report"))
    assert line == {
        "type": "team_note",
        "from": "nora",
        "to": "nova",
        "kind": "report",
        "text": "Done",
    }


def test_summoning_is_taught_as_a_direct_tool_call_never_a_code_mode_call():
    """A real run had Nova start generic `task` subagents inside eval instead.

    summon_agent is direct-only (Code Mode cannot reach it), so the guidance must
    say to call it directly and must not point at tools.call or task.
    """
    from novacode_cli.agents.code_mode import DIRECT_ONLY_TOOLS
    from novacode_cli.prompts import render_template

    assert "summon_agent" in DIRECT_ONLY_TOOLS
    for name in ("agent_profile_handoff.jinja", "agent_profile_team.jinja"):
        text = render_template(name)
        assert "tools.call('summon_agent'" not in text, name
        assert "never inside eval" in text and "task" in text, name
    member = render_template("agent_profile_team_member.jinja")
    assert "team_message tool directly (not inside eval)" in member


def test_teammate_messages_never_need_an_approval_prompt():
    """A real run had every team_message rejected for approval: no one is there to answer.

    The tool only writes a note to this turn's in-memory mailbox, so its default tier is allow.
    """
    from novacode_cli.hitl.interrupts import get_interrupt_configs
    from novacode_cli.security.policy import get_policy

    assert get_policy().tool_default("team_message") == "allow"
    from novacode_cli.core.profile_workers import team_message

    assert "team_message" not in get_interrupt_configs(extra_tools=[team_message])


async def test_workers_inherit_the_headless_allowed_tools_grant(monkeypatch):
    """--allowed-tools names the tools approved for the whole run, delegated agents included."""
    from novacode_cli.states.Session import SessionState

    seen = {}

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        seen["allowed"] = state.headless_allowed_tools
        yield ev.AssistantMessage("ok", agent_name="Nora", agent_color=None)
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    session.headless_allowed_tools = frozenset({"read_file", "team_message"})
    workers = ProfileWorkers(object(), None, None, session, None)
    plan_token = active_plan_session.set(session)
    worker_token = current_workers.set(workers)
    try:
        started = await summon_agent.coroutine(agent="nora", task="Look")
        await summon_agent.coroutine(worker_id=started["worker_id"])
        assert seen["allowed"] == frozenset({"read_file", "team_message"})
    finally:
        await workers.close()
        current_workers.reset(worker_token)
        active_plan_session.reset(plan_token)


# --- Team mode as a group chat: the lead keeps the floor ------------------------


async def test_the_lead_keeps_the_floor_until_teammates_report_in_a_real_graph():
    """The lead tries to finish while Nora works; it waits, gets her report and answers it."""
    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage, HumanMessage

    from novacode_cli.core.profile_workers import TeamInboxMiddleware
    from novacode_cli.states.Session import SessionState
    from tests.test_prime import Model

    workers = _team(SessionState(), profile="team")

    async def nora():
        await asyncio.sleep(0.3)
        workers.reports["w1"] = ("nora", "Textual forwards dirty regions to the top screen.")
        return {"agent": "Nora", "status": "done", "result": "ok"}

    agent = create_agent(
        Model(responses=[AIMessage("Nora is checking; over to her."), AIMessage("Confirmed. Done.")]),
        tools=[],
        middleware=[TeamInboxMiddleware()],
    )

    async def turn():
        workers.running["nora"] = asyncio.create_task(nora())
        return await agent.ainvoke({"messages": [HumanMessage("Is the fix safe?")]})

    result = await _as("team", workers, turn)
    contents = [m.content for m in result["messages"]]
    assert contents[-1] == "Confirmed. Done.", "the lead answered the report, not just stopped"
    assert any("Report from Nora" in str(c) and "dirty regions" in str(c) for c in contents)
    notes = [e for e in _drain(workers) if isinstance(e, ev.TeamNote)]
    assert [(n.sender, n.kind, n.text) for n in notes] == [("nova", "status", "Waiting for Nora.")]
    assert workers.reports == {}


async def test_only_the_lead_holds_the_floor():
    from langchain_core.messages import AIMessage

    from novacode_cli.core.profile_workers import TeamInboxMiddleware
    from novacode_cli.states.Session import SessionState

    workers = _team(SessionState(), profile="team")
    workers.running["nora"] = asyncio.create_task(asyncio.sleep(5))
    try:
        state = {"messages": [AIMessage("my part is done")]}
        hook = TeamInboxMiddleware().aafter_model
        assert await _as("serena", workers, lambda: hook(state, None)) is None
        # Outside Team mode the lead's turn ends as usual.
        plain = _team(SessionState(), profile="nova")
        plain.running["nora"] = workers.running["nora"]
        assert await _as("nova", plain, lambda: hook(state, None)) is None
    finally:
        workers.running["nora"].cancel()


async def test_a_teammate_that_fails_says_so_and_still_reports_to_the_lead(monkeypatch):
    from novacode_cli.states.Session import SessionState

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        yield ev.Error("model unavailable")

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    try:
        started = await _as("team", workers, lambda: summon_agent.coroutine(agent="serena", task="Trace it"))
        await workers.tasks[started["worker_id"]]
        notes = [e for e in _drain(workers) if isinstance(e, ev.TeamNote)]
        assert ("serena", "status") in [(n.sender, n.kind) for n in notes]
        assert any("Stopped (failed): model unavailable" in n.text for n in notes)
        agent, report = workers.reports[started["worker_id"]]
        assert agent == "serena" and "no reply; failed: model unavailable" in report
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)


async def test_in_team_mode_only_the_lead_starts_teammates():
    from novacode_cli.states.Session import SessionState

    session = SessionState()
    lead = _team(session)
    member = ProfileWorkers(object(), None, None, SessionState(), lead)
    plan_token = active_plan_session.set(session)
    try:
        result = await _as("serena", member, lambda: summon_agent.coroutine(agent="nova", task="x"))
        assert "only Nova starts teammates" in result["error"]
        assert lead.budget == [4]
    finally:
        active_plan_session.reset(plan_token)


def test_the_team_lead_speaks_as_nova_in_the_chat():
    from novacode_cli.agents.profiles import profile_identity, speaker_identity

    assert speaker_identity("team")[0] == "Nova"
    assert profile_identity("team")[0] == "Team", "the composer toggle still says Team"
    assert speaker_identity("serena") == profile_identity("serena")


async def test_stray_tool_markup_is_not_shown_as_a_teammate_reply(monkeypatch):
    """A real run showed a model emitting '</parameter></parameter>' as its whole reply."""
    from novacode_cli.states.Session import SessionState

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        yield ev.AssistantMessage("</parameter></parameter>", agent_name="Nora", agent_color=None)
        yield ev.AssistantMessage("Found it.", agent_name="Nora", agent_color=None)
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    try:
        started = await _as("team", workers, lambda: summon_agent.coroutine(agent="nora", task="Look"))
        await workers.tasks[started["worker_id"]]
        speech = [e.text for e in _drain(workers) if isinstance(e, ev.TeamNote) and e.kind == "speech"]
        assert speech == ["Found it."]
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)


# --- Team mode: talk to teammates, stalls, approvals, resume -------------------


def _forever():
    return asyncio.create_task(asyncio.sleep(3600))


async def test_the_user_can_message_a_working_teammate_mid_turn():
    from novacode_cli.core.profile_workers import deliver_from_user
    from novacode_cli.states.Session import SessionState

    session = SessionState()
    workers = _team(session)
    session._team_workers = workers
    workers.running["serena"] = _forever()
    try:
        assert deliver_from_user(session, "serena", "  use the v3 API ")
        assert workers.mailbox["serena"] == [("you", "use the v3 API")]
        note = _drain(workers)[-1]
        assert (note.sender, note.to, note.kind, note.text) == ("you", "serena", "message", "use the v3 API")
        # Not running, not a teammate, empty, or no team: the caller sends it to Nova instead.
        assert not deliver_from_user(session, "nora", "hi")
        assert not deliver_from_user(session, "nova", "hi")
        assert not deliver_from_user(session, "serena", "   ")
        session._team_workers = None
        assert not deliver_from_user(session, "serena", "hi")
    finally:
        workers.running["serena"].cancel()


async def test_the_lead_stops_waiting_for_a_silent_teammate(monkeypatch):
    from langchain_core.messages import AIMessage

    from novacode_cli.core import profile_workers as pw
    from novacode_cli.states.Session import SessionState

    monkeypatch.setattr(pw, "TEAM_IDLE_SECONDS", 0.2)
    workers = _team(SessionState())
    workers.running["ralph"] = _forever()
    workers.activity["ralph"] = 0.0  # silent since long ago
    hook = pw.TeamInboxMiddleware().aafter_model
    state = {"messages": [AIMessage("waiting on Ralph")]}
    try:
        update = await asyncio.wait_for(_as("team", workers, lambda: hook(state, None)), 5)
        assert update["jump_to"] == "model"
        assert "No activity from Ralph" in update["messages"][0].content
        assert "ralph" in workers.stalled
        assert any("no longer waiting" in n.text for n in _drain(workers) if isinstance(n, ev.TeamNote))
        # Once stalled it no longer holds the floor: the turn can end.
        assert await asyncio.wait_for(_as("team", workers, lambda: hook(state, None)), 5) is None
    finally:
        workers.running["ralph"].cancel()


async def test_a_teammate_waiting_for_approval_is_not_counted_as_silent(monkeypatch):
    from langchain_core.messages import AIMessage

    from novacode_cli.core import profile_workers as pw
    from novacode_cli.states.Session import SessionState

    monkeypatch.setattr(pw, "TEAM_IDLE_SECONDS", 0.05)
    workers = _team(SessionState())

    async def nora():
        await asyncio.sleep(0.4)
        workers.reports["w"] = ("nora", "approved and done")

    workers.running["nora"] = asyncio.create_task(nora())
    workers.activity["nora"] = 0.0
    workers.asking["nora"] = asyncio.get_running_loop().create_future()  # the user is deciding
    update = await asyncio.wait_for(
        _as("team", workers, lambda: pw.TeamInboxMiddleware().aafter_model(
            {"messages": [AIMessage("waiting")]}, None)), 5
    )
    assert "nora" not in workers.stalled
    assert "approved and done" in update["messages"][0].content


async def test_a_teammate_says_who_is_asking_before_an_approval_prompt(monkeypatch):
    from novacode_cli.states.Session import SessionState

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        future = asyncio.get_running_loop().create_future()
        future.set_result({"decisions": [{"type": "approve"}]})
        yield ev.InterruptRequest(
            "tool", {"action_requests": [{"name": "write_file", "args": {}}]}, future
        )
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    try:
        started = await _as("team", workers, lambda: summon_agent.coroutine(agent="serena", task="Edit"))
        await workers.tasks[started["worker_id"]]
        events = _drain(workers)
        ask = [e for e in events if isinstance(e, ev.TeamNote) and e.kind == "status"]
        assert ask and ask[0].sender == "serena" and ask[0].text == "Needs your approval: write_file"
        kinds = [type(e).__name__ for e in events]
        assert kinds.index("InterruptRequest") > kinds.index("TeamNote"), "the line comes first"
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)


def test_team_mode_without_team_tools_says_so_instead_of_pretending():
    from novacode_cli.agents.profiles import TEAM_UNAVAILABLE

    _request, prepared = _prepare("team", tools=[])
    assert TEAM_UNAVAILABLE in prepared.system_message.text
    _request, planning = _prepare("team", planning=True, tools=[])
    assert TEAM_UNAVAILABLE not in planning.system_message.text


async def test_the_team_chat_survives_a_resume_and_mentions_reach_teammates():
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.widgets import ChatMessage
    from novacode_cli.ui.ui_elements import TokenTracker
    from tests.test_tui_app import _SS, _FakeAgent

    state = _SS()
    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=state, backend=None,
        token_tracker=TokenTracker(), image_tracker=None, model_name="m",
    )
    journal = []
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._journal = journal.append
        await app._render(ev.TeamNote("serena", "nora", "Found it at screens.py:6690"))
        assert journal == [{
            "k": "team", "from": "serena", "to": "nora", "kind": "message",
            "text": "Found it at screens.py:6690",
        }]
        before = len(app._transcript().children)
        await app._replay_journal_entry(journal[0])
        row = app._transcript().children[-1]
        assert len(app._transcript().children) == before + 1 and isinstance(row, ChatMessage)
        assert "screens.py:6690" in row.raw_text

        from novacode_cli.states.Session import SessionState

        session = SessionState()
        workers = _team(session)
        workers.running["serena"] = _forever()
        state._team_workers = workers
        state.steering_instructions = []
        try:
            app._add_live_steer("@Serena: check the callers too")
            assert workers.mailbox["serena"] == [("you", "check the callers too")]
            assert state.steering_instructions == [], "it went to Serena, not to Nova"
            app._add_live_steer("@nora are you there?")  # Nora is not working
            assert [s.instruction for s in state.steering_instructions] == ["@nora are you there?"]
            workers.running["bambi"] = _forever()
            app._add_live_steer("@bambi the leak only shows after an hour")
            assert workers.mailbox["bambi"] == [("you", "the leak only shows after an hour")]
            workers.running["bambi"].cancel()
        finally:
            workers.running["serena"].cancel()


def test_team_tools_stay_direct_when_code_mode_is_on():
    """Code Mode hid team_message from the direct surface while the guidance said call it directly."""
    from novacode_cli.agents.code_mode import _native_tools, code_mode_surface
    from novacode_cli.core.profile_workers import team_message

    surface = {t.name for t in code_mode_surface([summon_agent, team_message, autoresearch_playbook])}
    assert {"summon_agent", "team_message"} <= surface
    request = SimpleNamespace(runtime=SimpleNamespace(tools=[summon_agent, team_message]))
    assert not set(_native_tools(request)), "neither is offered inside eval, matching the guidance"


async def test_a_worker_is_its_own_run_so_its_words_never_stream_as_the_lead(monkeypatch):
    """A real Team run showed teammates' sentences inside Nova's messages.

    The worker task inherited the lead's LangChain run context from the tool call
    that started it, so its model output joined the lead's message stream.
    """
    from langchain_core.runnables.config import var_child_runnable_config

    from novacode_cli.states.Session import SessionState

    seen = {}

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        seen["config"] = var_child_runnable_config.get()
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    config_token = var_child_runnable_config.set({"callbacks": ["the lead's stream"]})
    try:
        started = await _as("team", workers, lambda: summon_agent.coroutine(agent="nora", task="Look"))
        await workers.tasks[started["worker_id"]]
        assert seen["config"] is None
        assert var_child_runnable_config.get() == {"callbacks": ["the lead's stream"]}, "owner untouched"
    finally:
        var_child_runnable_config.reset(config_token)
        await workers.close()
        active_plan_session.reset(plan_token)


async def test_workers_share_the_owners_session_approvals(monkeypatch):
    """A real Team run asked for 66 approvals: each teammate kept its own session grants.

    "Allow for this session" is the user's session, so a worker carries its owner's
    approval session and a grant given on any prompt covers the whole team.
    """
    from novacode_cli.states.Session import SessionState

    seen = {}

    async def stream(prompt, _agent, _assistant_id, state, **_kwargs):
        seen["approval"] = state._approval_session
        yield ev.Done()

    monkeypatch.setattr("novacode_cli.core.agent_loop.iterate_agent_events", stream)
    session = SessionState()
    session._approval_session_effective = "the-users-session"
    workers = _team(session)
    plan_token = active_plan_session.set(session)
    try:
        started = await _as("team", workers, lambda: summon_agent.coroutine(agent="serena", task="Look"))
        await workers.tasks[started["worker_id"]]
        assert seen["approval"] == "the-users-session"
    finally:
        await workers.close()
        active_plan_session.reset(plan_token)


def test_bambi_is_a_full_member_of_the_arsenal():
    """A new agent is one entry: picker, summon target, @mention, team prompts, specialist."""
    from novacode_cli.agents.profiles import AGENT_COLORS, AGENT_SUMMARIES, TEAMMATES

    assert TEAMMATES == ("serena", "ralph", "nora", "bambi")
    assert AGENT_COLORS["bambi"]
    assert AGENT_SUMMARIES["bambi"].startswith("Ghost-bug hunter · ")
    assert "Bambi" in AGENT_SUMMARIES["team"]
    schema = summon_agent.args_schema.model_json_schema()
    assert "bambi" in str(schema["properties"]["agent"])
    assert "For Bambi" in summon_agent.description
    lead = _prepare("team", tools=[summon_agent])[1].system_message.text
    assert "Serena, Nora, Ralph and Bambi" in lead
    assert "five of you" in lead
    prompt = _prepare("bambi", tools=[])[1].system_message.text
    assert "Built At Midnight By Insomniacs" in prompt
    assert "I'm already awake. Show me the cursed logs." in prompt
    assert "Say it once at most" in prompt, "the catchphrase is not filler"
    assert "never declare a heisenbug fixed" in prompt.lower()


@pytest.mark.parametrize(
    ("profile", "member", "expected"),
    [
        ("team", False, "start Serena, Nora,\nRalph or Bambi with the summon_agent tool"),
        ("nova", True, "Message the lead and your teammates\nwith the team_message tool"),
        ("nova", False, None),
        ("serena", False, None),
    ],
)
def test_code_mode_keeps_the_team_on_its_direct_tools(profile, member, expected):
    """Code Mode's "eval first, task for agents" guidance must not pull a Team lead
    away from summon_agent: the Team addendum comes after it and wins."""
    from novacode_cli.agents.code_mode import CodeModeMiddleware
    from novacode_cli.core.profile_workers import team_message
    from tests.test_prime import Model

    mode = CodeModeMiddleware()
    tools = [*mode.tools, summon_agent, team_message, autoresearch_playbook]
    session = SimpleNamespace(agent_profile=profile, plan_mode_enabled=False, team_member=member)
    token = active_plan_session.set(session)
    try:
        request = ModelRequest(
            model=Model(responses=[]), tools=tools, messages=[],
            system_message=SystemMessage("Base instructions"), state={},
        )
        prepared = mode._model_request(request, enabled=True)
    finally:
        active_plan_session.reset(token)
    names = {t.name if hasattr(t, "name") else t.get("name") for t in prepared.tools}
    assert {"eval", "summon_agent", "team_message"} <= names, "team tools stay direct"
    prompt = prepared.system_message.text
    assert "primary control surface" in prompt
    if expected is None:
        assert "Code Mode in Team mode" not in prompt
    else:
        assert expected in prompt
        assert prompt.index("Code Mode in Team mode") > prompt.index("primary control surface")


@pytest.mark.parametrize("profile", ["serena", "ralph", "nora", "bambi"])
def test_a_selected_agent_is_not_told_it_is_nova_first(profile):
    """The base prompt opened "You are **Nova**", so a selected Nora answered as Nova."""
    from novacode_cli.agents.profiles import _BASE_IDENTITY, _renamed
    from novacode_cli.prompts import render_template

    assert _BASE_IDENTITY in render_template("nova_standing_instructions.jinja")
    token = active_plan_session.set(SimpleNamespace(agent_profile=profile, plan_mode_enabled=False))
    base = f"{_BASE_IDENTITY} a concise engineering partner."
    try:
        for message in (SystemMessage(base), SystemMessage([{"type": "text", "text": base}])):
            request = ModelRequest(
                model=None, tools=[], messages=[], system_message=message, state={}
            )
            prompt = AgentProfileMiddleware("nova")._prepare(request).system_message.text
            assert prompt.startswith(f"You are **{profile.title()}**,")
            assert "**Nova**" not in prompt
    finally:
        active_plan_session.reset(token)
    # Nova, and Team mode's Nova lead, keep the base identity.
    assert _renamed(SystemMessage(base), "Nova").text == base
