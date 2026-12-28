"""Headless smoke test for the Phase-1 Textual TUI.

Boots ``NovaApp`` with a mocked agent via Textual's test pilot and verifies the
input -> worker -> run_agent_stream -> rendered-transcript loop runs without a
real terminal or API. Skipped if ``textual`` isn't installed.

Runnable directly (``python tests/test_tui_app.py``) or via pytest.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from novacode_cli.ui import status_phrases

try:
    import textual  # noqa: F401

    _HAS_TEXTUAL = True
except ImportError:  # pragma: no cover
    _HAS_TEXTUAL = False


@pytest.fixture(autouse=True)
def _disable_live_update_checks(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """TUI tests never contact update services or write the real user cache."""
    monkeypatch.setenv("NOVA_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    import novacode_cli.config.config as config_module
    monkeypatch.setattr(config_module, "HOME_DIR", tmp_path / ".nova")
    from novacode_cli.config.nova_config import NovaConfig

    def isolated_config(config):
        config.config_dir = tmp_path / ".nova"
        config.config_path = config.config_dir / "Nova.config.json"
        config._config = {}
        config._loaded = {}
        config._load()

    monkeypatch.setattr(NovaConfig, "__init__", isolated_config)
    if _HAS_TEXTUAL:
        from unittest.mock import AsyncMock

        from novacode_cli.hermes.verifier import InlineVerifier, VerifierVerdict
        from novacode_cli.tui.app import NovaApp

        # UI tests use fake agents; their auxiliary grader must also stay offline.
        monkeypatch.setattr(
            InlineVerifier, "grade",
            AsyncMock(return_value=VerifierVerdict(passed=True, score=1, feedback="Offline test")),
        )

        async def no_voice_warmup() -> None:
            pass

        monkeypatch.setattr(NovaApp, "_eager_voice_warmup", lambda self: no_voice_warmup())


class _Chunk:
    def __init__(self, mid, blocks):
        self.id = mid
        self._blocks = blocks
        self.usage_metadata = {"input_tokens": 20, "output_tokens": 8}

    @property
    def content_blocks(self):
        return self._blocks


class _StateVal:
    def __init__(self, msgs):
        self.values = {"messages": msgs}


class _FakeAgent:
    async def aget_state(self, config):
        return _StateVal([])

    async def astream(self, inp, **kw):
        yield ((), "messages", (_Chunk("m1", [{"type": "text", "text": "Hi from Nova"}]), {}))
        yield (
            (),
            "messages",
            (
                _Chunk(
                    "m2",
                    [
                        {
                            "type": "tool_call_chunk",
                            "name": "shell",
                            "id": "t1",
                            "args": {"command": "ls"},
                            "index": 0,
                        }
                    ],
                ),
                {},
            ),
        )

    async def aupdate_state(self, **kw):
        pass


class _SS:
    thread_id = "t1"
    auto_approve = True
    plan_mode_enabled = False
    todos: list = []
    steering_instructions: list = []

    def reset_conversation(self):
        """Mirror SessionState.reset_conversation for /clear tests."""
        import uuid

        self.thread_id = str(uuid.uuid4())
        self.session_id = str(uuid.uuid4())
        self.is_continued = False
        self.todos = None
        self.steering_instructions = []
        self.plan_mode_enabled = False


async def _wait_until(pilot, predicate, *, timeout: float = 3.0) -> bool:
    """Pump the event loop until *predicate* is true (or time runs out).

    Widgets are mounted and populated asynchronously, so asserting on the frame
    right after an action races the UI. Exceptions from *predicate* count as
    "not yet" — the widget may not exist at all until a later frame.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001 — widget not mounted yet
            pass
        await pilot.pause()
        await asyncio.sleep(0.02)
    return False


async def _wait_for_status(app, pilot, needle: str, *, present: bool = True, timeout: float = 3.0):
    """Poll the status bar until *needle* is (or is no longer) displayed.

    ``_build_status_tail`` caches its result for 0.25s, so a ``_refresh_status()``
    issued immediately after a state change can re-render the *previous* tail and
    miss a badge that is about to appear. Whether the cache has expired depends on
    how long app startup took, which made single-frame assertions flaky. Drop the
    cache and poll instead, then assert on what this returns.
    """
    from textual.widgets import Static as _Static

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    text = ""
    while loop.time() < deadline:
        text = str(app.query_one("#prompt-hint-bar", _Static).render())
        if (needle in text) is present:
            return text
        app._status_tail = None  # drop the 0.25s TTL cache, force a rebuild
        app._refresh_status()
        await pilot.pause()
        await asyncio.sleep(0.02)
    return text


async def _wait_for_screen(app, pilot, expected_type, timeout: float = 20.0) -> None:
    """Pump the event loop until the pushed screen is ``expected_type``.

    Screen pushes run through an async dispatch worker, and some screens load
    data from disk before mounting — so a single ``pilot.pause()`` races the
    push and made these assertions flaky in a full-suite run (fine alone, failing
    under load). Waits on the condition instead of a fixed number of pauses.

    The timeout is generous on purpose. ``pilot.pause()`` alone was measured at
    46-69 ms per call on this project, so a 3 s budget bought only ~40 polls —
    enough when the machine is idle, not enough under a full-suite run, which is
    exactly when this failed. A long timeout costs nothing on the passing path
    (the loop exits as soon as the screen appears) and removes the race.
    """
    loop = asyncio.get_running_loop()
    # Progress the event loop through the *pilot*, not `asyncio.sleep`: a bare
    # sleep wakes this task but leaves the app's own loop untouched, so a screen
    # push driven by a worker never advances. Alternate the two: `asyncio.sleep(0)`
    # lets pending callbacks run, then the pause drains the app's message queue.
    deadline = loop.time() + timeout
    while loop.time() < deadline and not isinstance(app.screen, expected_type):
        await asyncio.sleep(0)
        await pilot.pause()


async def _drive():
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    tt = TokenTracker()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=tt,
        image_tracker=None,
        model_name="test-model",
    )
    async with app.run_test() as pilot:
        inp = app.query_one("#prompt")
        inp.value = "hello"
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(app.query_one("#transcript").children) > 0


async def _drive_routing():
    """Exercise input routing: slash commands, !bash, normal prompt, /clear."""
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    async def submit(pilot, text):
        inp = app.query_one("#prompt")
        inp.value = text
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    async with app.run_test() as pilot:
        tr = app.query_one("#transcript")
        await submit(pilot, "/help")
        from novacode_cli.tui.reference_screens import HelpScreen

        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await pilot.pause()
        await submit(pilot, "hello there")  # -> agent
        await submit(pilot, "!echo hi")  # -> bash
        await submit(pilot, "/tokens")
        before = len(tr.children)
        await submit(pilot, "/clear")
        assert len(tr.children) < before
        await submit(pilot, "/bogus")  # unknown -> notice, no crash


async def _drive_passthrough_sync() -> None:
    """Regression: a passthrough slash command must not crash on the agent sync.

    /cron, /webhook and /prompt route through ``_passthrough_command``, whose
    post-run sync reads ``session_state._agent`` / ``_backend`` — SessionState
    exposes *those* names, not ``.agent`` / ``.backend``. That path was dead
    code until these commands were added to ``_PASSTHROUGH_SLASH``, so the
    wrong-attribute bug only surfaced then. ``handle_command`` is patched so the
    test stays hermetic (no real durable store / background scheduler).
    """
    from unittest.mock import patch

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    sentinel_agent = object()
    ss = _SS()
    ss._agent = sentinel_agent
    ss._backend = object()

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    async def _fake_handle_command(text, *_a, **_k):
        from novacode_cli.config.config import console

        console.print(f"ran {text}")
        return None

    async def submit(pilot, text):
        inp = app.query_one("#prompt")
        inp.value = text
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    with patch("novacode_cli.commands.commands.handle_command", _fake_handle_command):
        async with app.run_test() as pilot:
            await submit(pilot, "/cron list")
            # The sync block ran and read `_agent` (the bug read `.agent` and
            # raised, leaving app.agent unchanged). Proves the fix end-to-end.
            assert app.agent is sentinel_agent
            await submit(pilot, "/prompt status")
            assert app.agent is sentinel_agent


async def _drive_save_on_quit():
    """/quit should persist the session via the session manager."""
    from langchain_core.messages import AIMessage, HumanMessage

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _StateWithMsgs:
        def __init__(self):
            self.values = {
                "messages": [HumanMessage("hello", id="a"), AIMessage("hi", id="b")],
                "todos": [],
            }

    class _AgentWithState(_FakeAgent):
        async def aget_state(self, config):
            return _StateWithMsgs()

    class _SSId(_SS):
        session_id = "s1"

    saved = {}

    class _FakeSM:
        def save_session(self, **kw):
            saved.update(kw)

    app = NovaApp(
        agent=_AgentWithState(),
        assistant_id="nova-agent",
        session_state=_SSId(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=_FakeSM(),
    )
    async with app.run_test() as pilot:
        inp = app.query_one("#prompt")
        inp.value = "/quit"
        inp.focus()
        await pilot.press("enter")
        await pilot.pause()
    assert saved.get("session_id") == "s1", saved
    assert len(saved.get("messages", [])) == 2, saved


def test_tui_headless_run():
    if not _HAS_TEXTUAL:
        return  # textual not installed in this environment — skip
    asyncio.run(_drive())


async def _drive_sessions_screen():
    """/sessions opens a screen listing saved sessions."""
    from textual.widgets import Button, OptionList

    from novacode_cli.tui.app import NovaApp, NovaStatusBar, SessionsScreen
    from novacode_cli.tui.screens import PickScreen
    from novacode_cli.ui.ui_elements import TokenTracker

    class _Meta:
        def __init__(self, sid):
            self.session_id = sid
            self.last_active = "2026-06-01T00:00:00+00:00"
            self.project_root = None
            self.model_name = "m"
            self.message_count = 3

    class _SM:
        def list_sessions(self, limit=20):
            return [_Meta("cur12345"), _Meta("old99999")]

        def delete_session(self, sid):
            return True

    class _SSId(_SS):
        session_id = "cur12345"

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SSId(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=_SM(),
    )
    async with app.run_test() as pilot:
        inp = app.query_one("#prompt")
        inp.value = "/sessions"
        inp.focus()
        await pilot.press("enter")
        for _ in range(120):
            await pilot.pause()
            if isinstance(app.screen, PickScreen):
                break
        assert isinstance(app.screen, PickScreen)
        assert app.screen.query_one("#pick-list", OptionList).option_count == 2
        await pilot.press("enter")  # choose Nova saved sessions
        for _ in range(120):
            await pilot.pause()
            if isinstance(app.screen, SessionsScreen):
                break
        assert isinstance(app.screen, SessionsScreen), type(app.screen).__name__
        assert app.screen.query_one("#sessions", OptionList).option_count == 2
        app.screen.query_one("#close", Button).press()
        await pilot.pause()


def test_tui_saves_on_quit():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_save_on_quit())


async def _drive_mcp_screen():
    """/mcp opens a screen (lists configured servers or a placeholder)."""
    from textual.widgets import Button, OptionList

    from novacode_cli.tui.app import McpScreen, NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        inp = app.query_one("#prompt")
        inp.value = "/mcp"
        inp.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, McpScreen), type(app.screen).__name__
        # >=1: real servers, or the "(no MCP servers configured)" placeholder.
        assert app.screen.query_one("#mcp-configured", OptionList).option_count >= 1
        app.screen.query_one("#close", Button).press()
        await pilot.pause()


def test_tui_sessions_screen():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_sessions_screen())


async def _drive_autocomplete():
    """Typing '/mo' shows a filtered command palette; Enter accepts '/model '."""
    from textual.widgets import Input, OptionList
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        app.query_one("#prompt", PromptInput).focus()
        pal = app.query_one("#cmdpalette", OptionList)
        await pilot.press("/")
        await pilot.press("m")
        await pilot.press("o")

        # The palette is filled by a background worker (group="palette"). Waiting
        # only for "populated" was not enough: the STALE unfiltered list (from
        # the bare "/") is also populated, so Enter could accept whatever was
        # highlighted there — the flake showed up as "/help" landing in the
        # prompt instead of "/model". Wait for the list to actually be filtered.
        def _filtered():
            return (
                pal.display
                and pal.option_count >= 1
                and all(
                    str(pal.get_option_at_index(i).prompt).startswith("/mo")
                    for i in range(pal.option_count)
                )
            )

        await _wait_until(pilot, _filtered)
        assert _filtered(), [
            str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)
        ]
        opts = [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
        assert "/model" in opts, opts
        await pilot.press("enter")
        await _wait_until(
            pilot, lambda: app.query_one("#prompt", PromptInput).value.strip() == "/model"
        )
        assert app.query_one("#prompt", PromptInput).value.strip() == "/model"
        assert not pal.display


async def _drive_agents_skills():
    """/agents, /skills, /servers, and /hooks open interactive list screens."""
    from textual.widgets import Button, Input
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import (
        AgentsScreen,
        HooksScreen,
        NovaApp,
        ServersScreen,
        SkillsScreen,
        WikiScreen,
    )
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # /wiki is deliberately NOT in this loop: it builds a real WikiManager,
        # which resolves a project root and creates .nova/wiki/** on disk as a
        # side effect, and whose screen then depends on ambient repo state (it
        # passed only when an earlier test had already set that up). WikiScreen
        # has dedicated, fully-stubbed coverage in test_tui_wiki_screen.
        for cmd in ("/agents", "/skills", "/servers", "/hooks"):
            inp = app.query_one("#prompt", PromptInput)
            inp.value = cmd
            inp.focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            if cmd == "/agents":
                expected_type = AgentsScreen
            elif cmd == "/skills":
                expected_type = SkillsScreen
            elif cmd == "/servers":
                expected_type = ServersScreen
            else:
                expected_type = HooksScreen
            await _wait_for_screen(app, pilot, expected_type)
            assert isinstance(app.screen, expected_type), (cmd, type(app.screen).__name__)
            app.screen.query_one("#close", Button).press()
            await pilot.pause()


def test_tui_mcp_screen():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_mcp_screen())


def test_tui_autocomplete():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_autocomplete())


async def _drive_skill_agent_autocomplete():
    """'/skill:' lists skills and '@' lists agents in the palette."""
    from textual.widgets import Input, OptionList
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    app._skill_names_cache = ["api-testing", "code-review", "graphify"]
    app._agent_names_cache = ["researcher", "critic"]
    async with app.run_test() as pilot:
        inp = app.query_one("#prompt", PromptInput)
        inp.focus()
        pal = app.query_one("#cmdpalette", OptionList)

        inp.value = "/skill:"
        await pilot.pause()
        await app.workers.wait_for_complete()
        skills = [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
        assert pal.display and "/skill:api-testing" in skills, skills

        inp.value = "/skill:co"
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)] == [
            "/skill:code-review"
        ]

        # @ mentions are token-aware: type so the cursor tracks the fragment
        # (setting .value directly leaves the cursor stale).
        inp.value = ""
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.press("@")
        await pilot.pause()
        await app.workers.wait_for_complete()
        agents = [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
        assert pal.display and "@researcher" in agents and "@critic" in agents, agents

        await pilot.press("c", "r")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert [
            p
            for p in [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
            if p in {"@researcher", "@critic"}
        ] == ["@critic"]

        # @ mid-message also triggers completion (the bug this fixes).
        inp.value = ""
        await pilot.pause()
        await app.workers.wait_for_complete()
        for ch in "fix the @cr":
            await pilot.press("space" if ch == " " else ch)
            await pilot.pause()
            await app.workers.wait_for_complete()
        assert pal.display
        assert [
            p
            for p in [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
            if p in {"@researcher", "@critic"}
        ] == ["@critic"], "mid-message @ should complete the token at the cursor"

        # Accepting replaces only the @token, preserving the rest of the line.
        await pilot.press("enter")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert inp.value == "fix the @critic ", inp.value
        assert not pal.display

        # /ingest autocomplete
        from novacode_cli.wiki.ingest import IngestEngine

        old_list = IngestEngine.list_raw_sources
        IngestEngine.list_raw_sources = lambda self: [
            "Clippings/langgraph.md",
            "raw/articles/crewai.md",
        ]
        try:
            inp.value = "/ingest "
            await pilot.pause()
            await app.workers.wait_for_complete()
            opts = [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
            assert pal.display and "/ingest Clippings/langgraph.md" in opts, opts

            inp.value = "/ingest crew"
            await pilot.pause()
            await app.workers.wait_for_complete()
            opts = [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
            assert opts == ["/ingest raw/articles/crewai.md"], opts
        finally:
            IngestEngine.list_raw_sources = old_list

        # /file autocomplete
        inp.value = "/file "
        await pilot.pause()
        await app.workers.wait_for_complete()
        opts = [str(pal.get_option_at_index(i).prompt) for i in range(pal.option_count)]
        assert "/file technologies/" in opts and "/file comparisons/" in opts, opts


def test_tui_agents_skills_screens():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_agents_skills())


async def _drive_create_agent_and_skill(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Never write test agents into the user's real ~/.nova/agents.
    from novacode_cli.config.config import settings

    monkeypatch.setattr(settings, "get_agents_root_dir", lambda: tmp_path / "agents")
    monkeypatch.setattr(settings, "get_project_agents_dir", lambda: None)
    _skills = tmp_path / "skills"
    _skills.mkdir()
    monkeypatch.setattr(settings, "ensure_user_skills_dir", lambda *a, **k: _skills)
    from textual.widgets import Button, Input
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.tui.app import (
        NovaApp,
        AgentsScreen,
        AgentCreateModal,
        SkillsScreen,
        SkillCreateModal,
    )
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # Mock _generate_agent_system_prompt and _generate_skill
        import novacode_cli.commands.agents_commands as ac
        import novacode_cli.skills.skill_creation as sc

        async def mock_gen_prompt(name, desc):
            return "Mock prompt"

        async def mock_gen_skill(name, base_dir, description):
            import os

            os.makedirs(base_dir / name, exist_ok=True)
            skill_file = base_dir / name / "SKILL.md"
            with open(skill_file, "w", encoding="utf-8") as f:
                f.write("---\ndescription: test\n---\nMock content")
            return "Mock skill content"

        monkeypatch.setattr(ac, "_generate_agent_system_prompt", mock_gen_prompt)
        monkeypatch.setattr(sc, "_generate_skill", mock_gen_skill)

        # 1. Test Agent creation
        inp = app.query_one("#prompt", PromptInput)
        inp.value = "/agents"
        inp.focus()
        await pilot.press("enter")
        for _ in range(4):
            await pilot.pause(0.05)
        assert isinstance(app.screen, AgentsScreen)

        # Click Create
        app.screen.query_one("#create", Button).press()
        for _ in range(4):
            await pilot.pause(0.05)
        assert isinstance(app.screen, AgentCreateModal)

        # Fill inputs
        app.screen.query_one("#agent-name", Input).value = "test-reviewer"
        app.screen.query_one("#agent-desc", Input).value = "Reviews code"
        app.screen.query_one("#do-create", Button).press()
        for _ in range(4):
            await pilot.pause(0.05)
        # Modal should be dismissed, back to AgentsScreen
        assert isinstance(app.screen, AgentsScreen)
        # New agents are flat <name>.md files, Claude Code's form.
        created = tmp_path / "agents" / "test-reviewer.md"
        for _ in range(20):
            if created.exists():
                break
            await pilot.pause(0.05)
        assert created.exists()
        assert not (tmp_path / "agents" / "test-reviewer").exists()

        # Close AgentsScreen
        app.screen.query_one("#close", Button).press()
        for _ in range(4):
            await pilot.pause(0.05)
        assert app.screen == app.screen_stack[0]  # back to main screen

        # 2. Test Skill creation
        inp = app.query_one("#prompt", PromptInput)
        inp.value = "/skills"
        inp.focus()
        await pilot.press("enter")
        for _ in range(4):
            await pilot.pause(0.05)
        assert isinstance(app.screen, SkillsScreen)

        # Click Create
        app.screen.query_one("#create", Button).press()
        for _ in range(4):
            await pilot.pause(0.05)
        assert isinstance(app.screen, SkillCreateModal)

        # Fill inputs
        app.screen.query_one("#skill-name", Input).value = "test-skill"
        app.screen.query_one("#skill-desc", Input).value = "Does testing"
        app.screen.query_one("#do-create", Button).press()
        for _ in range(4):
            await pilot.pause(0.05)
        # Modal dismissed, back to SkillsScreen
        assert isinstance(app.screen, SkillsScreen)

        # Close SkillsScreen
        app.screen.query_one("#close", Button).press()
        for _ in range(4):
            await pilot.pause(0.05)
        assert app.screen == app.screen_stack[0]


def test_tui_create_agent_and_skill(tmp_path, monkeypatch):
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_create_agent_and_skill(tmp_path, monkeypatch))


async def _drive_remote_render():
    """A remote message renders in the transcript and is replied to."""
    from langchain_core.messages import AIMessage

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _StateMsgs:
        def __init__(self, msgs):
            self.values = {"messages": msgs, "todos": []}

    class _AgentRecording:
        def __init__(self):
            self._msgs = []

        async def aget_state(self, config):
            return _StateMsgs(list(self._msgs))

        async def astream(self, inp, **kw):
            assert ss.auto_approve is False, "remote input must not bypass tool approval"
            yield ((), "messages", (_Chunk("r1", [{"type": "text", "text": "Reply!"}]), {}))
            self._msgs.append(AIMessage(content="Reply!", id="r1"))

        async def aupdate_state(self, **kw):
            pass

    replies = []

    class _Platform:
        value = "discord"

    class _RemoteMsg:
        text = "hi from discord"
        user_name = "alice"
        platform = _Platform()
        typing_fn = None

        async def reply_fn(self, t):
            replies.append(t)

    class _SSRemote:
        thread_id = "t1"
        session_id = "s1"
        auto_approve = False
        plan_mode_enabled = False
        todos: list = []

        def __init__(self):
            self._remote_message_queue = asyncio.Queue()
            self._remote_message_lock = asyncio.Lock()
            self._remote_bridge_manager = None

    ss = _SSRemote()
    app = NovaApp(
        agent=_AgentRecording(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await ss._remote_message_queue.put(_RemoteMsg())
        for _ in range(30):
            await pilot.pause()
            if replies:
                break
        assert replies and "Reply!" in replies[0], replies
        assert len(app.query_one("#transcript").children) > 0
        assert ss.auto_approve is False  # restored after the remote turn


def test_tui_skill_agent_autocomplete():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_skill_agent_autocomplete())


async def _drive_live_render():
    """Reasoning + answer stream into ChatMessage widgets; tool sets status; commit clears."""
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await app._render(ev.ReasoningDelta("thinking hard"))
        assert app._reason_msg is not None
        assert "thinking hard" in app._reasoning_buf
        assert len(app.query("ChatMessage.reason")) == 1
        await app._render(ev.ToolCall(name="web_search", display_str="web_search(ls)", icon="+"))
        assert app._activity == "running web_search…", app._activity
        panel = app._last_tool[0]
        assert panel.collapsed
        await app._render(
            ev.ToolResult(preview="1 result", is_error=False, full_output="line1\nline2")
        )
        assert panel.heading.render().plain == "Ran web_search(ls)"
        assert panel.preview.render().plain == "└ line1\n  line2"
        assert len(app.query("Collapsible.tool")) == 1
        await app._render(ev.TextDelta("hi"))
        # prose starts → the tool group is closed so ordering stays correct
        assert app._tool_group is None
        assert app._activity == f"Nova {status_phrases.sticky('responding')}"
        assert app._stream_msg is not None and app._live_buf == "hi"
        await app._render(ev.AssistantMessage(text="done", agent_name="Nova", agent_color="cyan"))
        assert app._stream_msg is None and app._live_buf == ""
        assert app._reason_msg is None
        assert len(app.query("ChatMessage.nova")) >= 1


def test_tui_remote_render():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_remote_render())


async def _drive_status_rotates_per_turn_but_is_stable_within_one():
    """The status line must vary between turns yet stay put inside a turn.

    _render refreshes the status on every streamed token and guards the rebuild
    with ``if self._activity != <phrase>``. If the phrase re-rolled per call the
    guard would never hold and the status line would rebuild once per token.
    """
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    import novacode_cli.ui_events as ev

    status_phrases.reset()
    status_phrases._cursor.clear()

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # Two consecutive turns (each _start_turn resets the held phrases).
        seen_lines = []
        for _ in range(2):
            status_phrases.reset()
            app._turn_active = True
            app._turn_start = time.monotonic()
            app._set_status(status_phrases.status_line("thinking", sticky_phrase=True))
            seen_lines.append(app._activity)

        assert seen_lines[0] != seen_lines[1], (
            f"both turns showed the same status: {seen_lines[0]!r}"
        )

        # Within one turn, repeated reasoning deltas must NOT change the line.
        before = app._activity
        for _ in range(30):
            await app._render(ev.ReasoningDelta("more thinking"))
        assert app._activity == before, (
            f"status changed within a turn: {before!r} -> {app._activity!r}"
        )


def test_tui_status_rotates_per_turn_but_is_stable_within_one():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_status_rotates_per_turn_but_is_stable_within_one())


async def _drive_remote_streaming():
    """A remote turn: the answer is a normal chat message; a SEPARATE compact
    status line edits in place to show activity.

    Assertions:
    - the answer is delivered via reply_fn (a fresh message),
    - edit_fn is used only for the status line (never carries the answer),
    - lifecycle reactions fire (🤔 on dequeue, ✅ on done),
    - auto_approve is restored after the turn.
    """
    from langchain_core.messages import AIMessage

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _StateMsgs:
        def __init__(self, msgs):
            self.values = {"messages": msgs, "todos": []}

    class _AgentRecording:
        def __init__(self):
            self._msgs = []

        async def aget_state(self, config):
            return _StateMsgs(list(self._msgs))

        async def astream(self, inp, **kw):
            assert ss.auto_approve is False, "remote input must not bypass tool approval"
            yield (
                (),
                "messages",
                (_Chunk("r1", [{"type": "text", "text": "Streamed answer"}]), {}),
            )
            self._msgs.append(AIMessage(content="Streamed answer", id="r1"))

        async def aupdate_state(self, **kw):
            pass

    replies: list[str] = []
    edits: list[tuple[str, bool]] = []
    reactions: list[str] = []

    class _Platform:
        value = "discord"

    class _RemoteMsg:
        text = "hi"
        user_name = "alice"
        platform = _Platform()
        typing_fn = None

        async def reply_fn(self, t):
            replies.append(t)

        async def edit_fn(self, text, final=False):
            edits.append((text, final))

        async def react_fn(self, emoji):
            reactions.append(emoji)

    class _SSRemote:
        thread_id = "t1"
        session_id = "s1"
        auto_approve = False
        plan_mode_enabled = False
        todos: list = []

        def __init__(self):
            self._remote_message_queue = asyncio.Queue()
            self._remote_message_lock = asyncio.Lock()
            self._remote_bridge_manager = None

    ss = _SSRemote()
    app = NovaApp(
        agent=_AgentRecording(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await ss._remote_message_queue.put(_RemoteMsg())
        for _ in range(40):
            await pilot.pause()
            if replies:
                break

        # The answer was sent as a normal chat message (reply_fn)...
        assert any("Streamed answer" in r for r in replies), replies
        # ...while a SEPARATE compact status line edited in place — and that
        # status message never carries the answer text.
        assert edits, edits
        assert not any("Streamed answer" in text for text, _final in edits), edits
        # Lifecycle reactions fired (🤔 on dequeue, ✅ on done).
        assert "🤔" in reactions and "✅" in reactions, reactions
        assert ss.auto_approve is False  # restored


def test_tui_remote_streaming():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_remote_streaming())


async def _drive_home_banner():
    """The home banner composites the config ASCII logo over the Matrix rain."""
    from novacode_cli.config.config import get_responsive_ascii
    from novacode_cli.tui.app import MatrixRain, NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    # The wide banner contains the block-letter wordmark; it need not contain
    # the literal string NOVA, which is spelled visually by the glyphs.
    assert "█" in get_responsive_ascii(width=80)

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(80, 40)) as pilot:  # tall enough for the lockup
        await pilot.pause()
        rain = app._home_banner
        # The single rain widget IS the banner — logo is composited into it.
        assert isinstance(rain, MatrixRain)
        assert len(app.query(MatrixRain)) == 1
        # The ASCII art is embedded in the rain widget (rain behind, logo on top).
        assert rain._art_lines
        # The logo style tracks the active theme (bold <theme primary color>).
        style = rain._art_style()
        assert style.startswith("bold ")
        # A frame renders without error and includes art glyphs over the rain.
        rain._tick()
        out = rain.render()
        frame = out.plain if hasattr(out, "plain") else str(out)
        assert "█" in frame  # Dashboard's compact header keeps the NOVA wordmark.

        # Responsive: reflow grows the grid on a wider terminal and shrinks +
        # swaps the art variant on a narrow one.
        before = rain._col_count
        rain.reflow(get_responsive_ascii(width=200), 200)
        assert rain._col_count > before
        # Narrow: the grid tracks the content width exactly. It used to have a
        # 60-column floor, which made it *wider* than the content area (46
        # columns at this width) so every row wrapped.
        rain.reflow(get_responsive_ascii(width=50), 50)
        assert rain._col_count == 50 - 4
        # reflow is a no-op when the width is unchanged.
        cols = rain._col_count
        rain.reflow(get_responsive_ascii(width=50), 50)
        assert rain._col_count == cols

        # The app's on_resize handler drives the reflow from a Resize event.
        class _Size:
            width = 140
            height = 30

        class _Resize:
            size = _Size()

        app.on_resize(_Resize())
        # Only the transcript's horizontal padding (2 cells each side) is
        # subtracted; the scrollbar no longer reserves a column. No ceiling
        # either -- the 200-column cap left a blank band on wide terminals.
        assert rain._col_count == 140 - 4

        # Rain continues when the terminal loses OS focus.
        app._set_matrix_rain_enabled(True)
        timer = rain._timer
        assert timer is not None
        active = getattr(timer, "_active", None)  # Textual Timer's run flag
        app.on_app_blur()
        if active is not None:
            assert active.is_set()
        app.on_app_focus()
        if active is not None:
            assert active.is_set()


def test_tui_home_banner():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_home_banner())


def test_tui_home_dashboard_layout_and_actions(monkeypatch: pytest.MonkeyPatch):
    """The wide dashboard has live panels and yields the space to a chat."""
    from types import SimpleNamespace

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.home import SystemSampler
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.ui.ui_elements import TokenTracker

    monkeypatch.setattr(SystemSampler, "sample", lambda _sampler: None)
    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
        backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="test-model",
    )

    async def drive() -> None:
        async with app.run_test(size=(170, 50)) as pilot:
            await pilot.pause()
            assert app.screen.has_class("home")
            assert app.query_one("#home-header").size.height > 0
            assert app.query_one("#home-left").size.width > 0
            assert app.query_one("#home-right").size.width > 0
            assert app.query_one("#conversation-column").size.width > 0
            composer_dock = app.query_one("#prompt-dock")
            assert composer_dock.region.x == 0
            assert composer_dock.size.width == app.size.width
            assert app.query_one("#home-nav-codebase").styles.text_align == "left"

            await pilot.click("#home-action-debug")
            prompt = app.query_one("#prompt", PromptInput)
            assert prompt.value == "Investigate and fix this issue: "
            assert prompt.has_focus
            app._set_home_visible(visible=False)
            await pilot.pause()
            assert app.query_one("#home-header").size.height == 0
            assert app.query_one("#home-left").size.width == 0
            assert app.query_one("#home-right").size.width == 0
            app._show_home_banner()
            await pilot.pause()
            assert app.screen.has_class("home")

            app.on_resize(SimpleNamespace(size=SimpleNamespace(width=100, height=30)))
            await pilot.pause()
            assert app.screen.has_class("dashboard-narrow")
            assert app.screen.has_class("dashboard-low")
            assert app.query_one("#home-right").size.width == 0
            assert app.query_one("#home-header").size.height == 0

            commands = []
            monkeypatch.setattr(app, "_dispatch", commands.append)
            app.query_one("#home-nav-codebase").focus()
            await pilot.press("enter")
            await pilot.pause()
            assert commands == ["/files"]
            assert not app.screen.has_class("home")

    asyncio.run(drive())


async def test_tui_home_dashboard_matches_theme(monkeypatch: pytest.MonkeyPatch):
    from textual.color import Color
    from textual.style import Style

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.home import SystemSampler, SystemSnapshot
    from novacode_cli.ui.ui_elements import TokenTracker

    monkeypatch.setattr(SystemSampler, "sample", lambda _sampler: None)
    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
        backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="test-model",
    )
    async with app.run_test(size=(170, 50)) as pilot:
        for theme in ("flexoki", "matrix"):
            app.theme = theme
            await pilot.pause()
            app._refresh_home_dashboard()
            app._show_home_system(SystemSnapshot(12, 67, 22000, 100000))
            accent = app.get_theme(theme).accent.lower()
            for selector in ("#home-system", "#home-model", "#home-tasks", "#home-context"):
                rendered = app.query_one(selector).render()
                styles = [
                    Style.parse(span.style) if isinstance(span.style, str) else span.style
                    for span in rendered.spans
                ]
                assert any(style.foreground == Color.parse(accent) for style in styles), (
                    theme, selector, styles
                )


async def test_goal_commands_keep_status_and_resume_in_tui(monkeypatch: pytest.MonkeyPatch):
    """The TUI must route goal lifecycle controls through the shared handler."""
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    session = _SS()
    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=session,
        backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="m",
    )
    kickoff: list[str] = []

    async def capture(prompt: str) -> None:
        kickoff.append(prompt)

    monkeypatch.setattr(app, "_stream_prompt", capture)
    async with app.run_test() as pilot:
        await app._run_goal("/goal Fix parser with tests")
        assert session.goal_status == "active"
        app._turn_active = True
        prompt = app.query_one("#prompt")
        prompt.value = "/goal pause"
        prompt.focus()
        await pilot.press("enter")
        assert await _wait_until(pilot, lambda: session.goal_status == "paused")
        assert app._deferred_commands == []
        app._turn_active = False
        assert session.goal_status == "paused"
        await app._run_goal("/goal")
        await app._run_goal("/goal resume")
        assert session.goal_status == "active"
        assert len(kickoff) == 2
        await app._run_goal("/goal clear")
        assert session.active_goal is None


async def _drive_user_input_sanitization():
    """Hidden Unicode in user input is stripped (warn + sanitize) before dispatch."""
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        # ZERO WIDTH SPACE (U+200B) smuggled into the input is removed.
        cleaned = app._sanitize_user_text("hel​lo")  # noqa: SLF001
        assert cleaned == "hello", repr(cleaned)
        # Clean text is returned untouched.
        assert app._sanitize_user_text("plain text") == "plain text"


def test_tui_user_input_sanitization():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_user_input_sanitization())


async def _drive_remote_slash():
    """Slash commands from a remote chat route through _remote_slash."""
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSRemote(_SS):
        workspace_root = None

        def __init__(self):
            self._verbose = False

        def toggle_verbose(self):
            self._verbose = not self._verbose
            return self._verbose

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SSRemote(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="test-model",
    )
    async with app.run_test():
        # /help → direct text reply, no agent turn
        reply, stream = await app._remote_slash("/help")
        assert stream is None and "Remote commands" in reply

        # /context → token usage text, no agent turn
        reply, stream = await app._remote_slash("/context")
        assert stream is None and isinstance(reply, str)

        # /model → normal command handler, with remote panel controls
        reply, stream = await app._remote_slash("/model")
        assert reply is None and callable(stream)

        # /verbose → toggles and reports state
        reply, stream = await app._remote_slash("/verbose")
        assert stream is None and "Verbose mode on" in reply

        # Interactive commands are usable through the remote panel adapter.
        reply, stream = await app._remote_slash("/sessions")
        assert reply is None and callable(stream)

        # unknown / non-skill → safe non-crashing reply, no stream
        reply, stream = await app._remote_slash("/definitelynotacommand")
        assert stream is None and isinstance(reply, str)

        # /steer → adds a live steer the agent picks up; no agent turn
        reply, stream = await app._remote_slash("/steer focus on tests")
        assert stream is None and "Steering added" in reply
        assert any(
            "focus on tests" in si.instruction for si in app.session_state.steering_instructions
        )
        # /steer clear → clears, no agent turn
        reply, stream = await app._remote_slash("/steer clear")
        assert stream is None and "cleared" in reply.lower()


def test_tui_remote_slash():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_remote_slash())


async def _drive_remote_steer_drain():
    """A message arriving mid-turn is applied as a live steer, not a new turn."""
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSRemote(_SS):
        def __init__(self):
            pass

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SSRemote(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test():
        queue: asyncio.Queue = asyncio.Queue()

        class _Msg:
            text = "also handle null inputs"
            reacted = None

            async def react_fn(self, emoji):
                self.reacted = emoji

        await queue.put(_Msg())
        drain = asyncio.create_task(app._remote_steer_drain(queue))
        for _ in range(20):
            await asyncio.sleep(0.01)
            if getattr(app.session_state, "steering_instructions", None):
                break
        drain.cancel()
        try:
            await drain
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

        assert any(
            "null inputs" in si.instruction for si in app.session_state.steering_instructions
        )


def test_tui_remote_steer_drain():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_remote_steer_drain())


async def _drive_remote_steer_subcommands():
    """Mid-turn remote /steer routes through the TUI-native _run_steer: a bare
    "/steer rule" is a STANDING instruction (not a one-shot live steer), and
    "/steer clear" mid-turn discards live steers without requeueing them."""
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSRemote(_SS):
        def __init__(self):
            # Instance state: _SS carries class-level lists that other steer
            # tests mutate, which would leak across tests.
            self.steering_instructions = []

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SSRemote(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    class _Msg:
        def __init__(self, text):
            self.text = text
            self.reacted = []
            self.replies = []

        async def react_fn(self, emoji):
            self.reacted.append(emoji)

        async def reply_fn(self, txt):
            self.replies.append(txt)

    async with app.run_test():
        queue: asyncio.Queue = asyncio.Queue()
        drain = asyncio.create_task(app._remote_steer_drain(queue))

        async def _until(predicate, limit=200):
            for _ in range(limit):
                if predicate():
                    return True
                await asyncio.sleep(0.01)
            return False

        # A bare "/steer some rule" mid-turn adds a STANDING instruction.
        add = _Msg("/steer always run the full test suite")
        await queue.put(add)
        assert await _until(
            lambda: any(
                "full test suite" in si.instruction
                for si in app.session_state.steering_instructions
            )
        )
        standing = [
            si
            for si in app.session_state.steering_instructions
            if "full test suite" in si.instruction
        ]
        assert standing and not standing[0].live
        assert add.reacted == ["↗"]

        # Non-/steer text is still a one-shot live steer.
        live = _Msg("also handle null inputs")
        await queue.put(live)
        assert await _until(lambda: bool(app._live_steers))
        assert any("null inputs" in si.instruction for si in app._live_steers)

        # A queued turn must NOT be resurrected by the clear.
        app._deferred_prompts.append("a queued turn")
        clear = _Msg("/steer clear")
        await queue.put(clear)
        assert await _until(lambda: not app.session_state.steering_instructions)
        await _until(lambda: not app._live_steers)
        assert not app._live_steers
        assert app._deferred_prompts == ["a queued turn"], (
            "explicit clear must discard live steers, not requeue them"
        )

        drain.cancel()
        try:
            await drain
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


def test_tui_remote_steer_subcommands():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_remote_steer_subcommands())


async def _drive_remote_question():
    """A question asked during a remote turn is replied to via remote bridge,
    intercepting the answer from the queue, and resuming the agent loop.
    """
    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSRemote(_SS):
        def __init__(self):
            self._remote_message_queue = asyncio.Queue()
            self._remote_message_lock = asyncio.Lock()
            self._remote_bridge_manager = None
            self.auto_approve = False
            self.thread_id = "test-thread"

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SSRemote(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    app._remote_consumer = lambda: None
    async with app.run_test() as pilot:
        # Simulate active remote message
        replied_text = []
        reacted_emoji = []

        class _Msg:
            text = "test remote prompt"
            user_name = "User"
            platform = type("Enum", (), {"value": "discord"})
            typing_fn = None
            react_fn = None

            async def reply_fn(self, txt):
                replied_text.append(txt)

            async def react_fn_val(self, emoji):
                reacted_emoji.append(emoji)

        m = _Msg()
        m.react_fn = m.react_fn_val
        app._remote_msg = m

        # Start the steer drain task
        drain = asyncio.create_task(
            app._remote_steer_drain(app.session_state._remote_message_queue)
        )

        # Ask a structured question
        payload = {
            "question": "Choose an option?",
            "question_type": "structured",
            "options": ["First Option", "Second Option"],
            "context": "Need detail",
        }

        # Start the question task
        ask_task = asyncio.create_task(app._ask_remote_question(payload))

        # Wait briefly for the message to be sent and future to be set up
        for _ in range(5):
            await pilot.pause()

        assert len(replied_text) == 1
        assert "Choose an option?" in replied_text[0]
        assert "1. First Option" in replied_text[0]

        # Simulate user typing "2" as the answer
        class _AnswerMsg:
            text = "2"
            reacted = None

            async def react_fn(self, emoji):
                self.reacted = emoji
                reacted_emoji.append(emoji)

        await app.session_state._remote_message_queue.put(_AnswerMsg())

        # Wait for the steer drain to pick it up and resolve the future
        for _ in range(5):
            await pilot.pause()

        # Await the question resolution
        res = await ask_task
        assert res["response"]["answer"] == "Second Option"
        assert res["response"]["selected_index"] == 1
        assert "📥" in reacted_emoji

        # Clean up
        drain.cancel()
        try:
            await drain
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


def test_tui_remote_question():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_remote_question())


async def _drive_markup_safe():
    """Tool titles + question options containing '[' must not crash markup render."""
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp, NovaStatusBar, QuestionModal
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # Brackets in args/preview previously raised "Expected markup value".
        await app._render(
            ev.ToolCall(name="shell", display_str="grep('[abc]?)')", icon="+", call_id="c1")
        )
        await app._render(
            ev.ToolResult(preview="found [1] ?)", is_error=False, full_output="x", call_id="c1")
        )
        assert len(app.query("Collapsible.tool")) == 1

        # QuestionModal with bracketed question/options must render cleanly.
        await app.push_screen(
            QuestionModal({"question": "pick [a] or [b]?", "options": ["use [x]", "use [y]"]})
        )
        await pilot.pause()
        assert isinstance(app.screen, QuestionModal), type(app.screen).__name__
        app.pop_screen()
        await pilot.pause()


def test_tui_markup_safe():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_markup_safe())


async def _drive_context_warning():
    """_check_context warns once at the warning line and re-arms below it."""
    from novacode_cli.tui.app import NovaApp, NovaStatusBar

    class _BD:
        def __init__(self, pct, warn, crit):
            self.usage_percentage = pct
            self.is_warning = warn
            self.is_critical = crit

    class _TT:
        def __init__(self):
            self._bd = None

        def get_breakdown(self):
            return self._bd

    tt = _TT()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=tt,
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )
    app._auto_compact = False  # don't invoke the model in the test
    from unittest.mock import Mock

    notifications = Mock(wraps=app.notify)
    app.notify = notifications
    async with app.run_test() as pilot:
        tt._bd = _BD(80.0, True, False)
        await app._check_context()
        assert app._ctx_warned is True
        # Critical (no auto-compact) -> strong warning notified.
        tt._bd = _BD(96.0, True, True)
        await app._check_context()
        # Toast notices are coalesced on a 0.5s timer; let the flush fire.
        await pilot.pause(delay=0.6)
        txt = " ".join(call.args[0] for call in notifications.call_args_list)
        assert "critical" in txt.lower(), txt
        # Back below the warning line -> re-arm so the next rise warns again.
        tt._bd = _BD(40.0, False, False)
        await app._check_context()
        assert app._ctx_warned is False


def test_tui_context_warning():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_context_warning())


async def _drive_live_steering():
    """Typing while the agent works injects a transient steer, cleared after."""
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    ss = _SS()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )
    from unittest.mock import Mock

    notifications = Mock(wraps=app.notify)
    app.notify = notifications
    async with app.run_test() as pilot:
        app._turn_active = True  # simulate an in-flight turn
        inp = app.query_one("#prompt", PromptInput)
        inp.value = "focus on error handling"
        inp.focus()
        await pilot.press("enter")
        await pilot.pause()
        # Toast notices are coalesced on a 0.5s timer; let the flush fire.
        await pilot.pause(delay=0.6)
        # Injected as a steering instruction (not dispatched as a new turn).
        instrs = ss.steering_instructions
        assert any(si.instruction == "focus on error handling" for si in instrs), instrs
        assert len(app._live_steers) == 1
        assert app._live_steers[0].live, "a queued message, recorded in the chat when picked up"
        txt = " ".join(call.args[0] for call in notifications.call_args_list)
        assert "Queued" in txt, txt
        # Turn-end cleanup removes the transient steer (one-turn lifetime).
        app._turn_active = False
        app._clear_live_steers()
        assert len(app._live_steers) == 0
        assert not any(
            si.instruction == "focus on error handling" for si in ss.steering_instructions
        )


def test_tui_live_steering():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_live_steering())


async def _drive_stream_coalescing():
    """A burst of TextDeltas schedules exactly ONE coalesced flush; the buffer is
    intact and _flush_stream paints it; AssistantMessage finalizes + cancels."""
    import novacode_cli.ui_events as ev
    from textual.widgets import Static

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # Stub set_timer so the coalesced flush never auto-fires — we drive it.
        timer_calls = {"n": 0}
        def count_stream_timer(delay, fn, *a, **k):
            if getattr(fn, "__name__", "") == "_flush_stream":
                timer_calls["n"] += 1
        app.set_timer = count_stream_timer
        for part in ("Hel", "lo ", "wor", "ld"):
            await app._render(ev.TextDelta(part))
        # Widget mounted once; the 4 deltas coalesced into a single scheduled flush.
        assert app._stream_msg is not None
        assert app._live_buf == "Hello world"
        assert app._stream_flush_scheduled is True
        assert timer_calls["n"] == 1, timer_calls
        # The repaint reflects the full buffer and clears the pending flag.
        app._flush_stream()
        assert app._stream_flush_scheduled is False
        assert "Hello world" in app._stream_msg.raw_text
        # Finalize: markdown commit clears buffers and cancels any pending flush.
        await app._render(
            ev.AssistantMessage(text="Hello world", agent_name="Nova", agent_color="cyan")
        )
        assert app._stream_msg is None and app._live_buf == ""
        assert app._stream_flush_scheduled is False


def test_tui_stream_coalescing():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_stream_coalescing())


async def _drive_stream_leading_edge() -> None:
    """The FIRST delta of a stream paints immediately; later ones do not.

    Without the leading edge the first fragment waits out the whole coalescing
    interval, so a reply appears up to 100ms after the model started talking.
    Timers are stubbed, so anything painted here was painted eagerly.
    """
    import novacode_cli.ui_events as ev
    from textual.widgets import Static

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        timers = {"n": 0}
        def count_stream_timer(delay, fn, *a, **k):
            if getattr(fn, "__name__", "") == "_flush_stream":
                timers["n"] += 1
        app.set_timer = count_stream_timer

        await app._render(ev.TextDelta("first "))
        assert app._stream_msg is not None
        assert "first" in app._stream_msg.raw_text, (
            "leading edge missing: the first fragment was not painted before "
            "the coalescing timer could fire"
        )
        assert timers["n"] == 1, timers

        # A later delta must be BATCHED, not painted eagerly, and must not arm
        # a second timer (that would defeat the coalescing contract).
        await app._render(ev.TextDelta("second"))
        assert "second" not in app._stream_msg.raw_text, (
            "a later delta painted eagerly; the coalescing batch is broken"
        )
        assert app._live_buf == "first second"
        assert timers["n"] == 1, "a later delta armed a second timer"
        await pilot.pause()


def test_tui_stream_leading_edge():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_stream_leading_edge())


async def _drive_live_buf_is_a_rope() -> None:
    """The streamed-text buffers are ropes, and stay str-in / str-out.

    `+=` on an attribute is quadratic (measured 0.37 -> 2.76 ms per 1k deltas as
    the buffer grows), so appends go to a list and the join is deferred to a
    read. The str-in/str-out contract matters too: SessionPane.save_from and
    load_into getattr/setattr over STATEFUL_ATTRS, which must see a plain str.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        app.set_timer = lambda delay, fn, *a, **k: None

        for part in ("a", "b", "c"):
            await app._render(ev.TextDelta(part))
        # Appends accumulated fragments instead of re-copying a growing string.
        assert app._live_buf_parts == ["a", "b", "c"], app._live_buf_parts
        # A read joins AND collapses, so later reads are O(1).
        assert app._live_buf == "abc"
        assert app._live_buf_parts == ["abc"], app._live_buf_parts

        # Writes go through the setter and normalise (pane save/restore path).
        app._live_buf = ""
        assert app._live_buf == "" and app._live_buf_parts == []
        app._live_buf = "round trip"
        assert app._live_buf == "round trip"
        assert app._live_buf_parts == ["round trip"]

        # The reasoning buffer follows the same contract.
        await app._render(ev.ReasoningDelta("r1"))
        await app._render(ev.ReasoningDelta("r2"))
        assert app._reasoning_buf_parts == ["r1", "r2"], app._reasoning_buf_parts
        assert app._reasoning_buf == "r1r2"
        await pilot.pause()


def test_tui_live_buf_is_a_rope():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_live_buf_is_a_rope())


async def _drive_stream_accumulation_is_linear() -> None:
    """Regression guard for the quadratic streamed-text append.

    `self._buf += fragment` on an ATTRIBUTE copies the whole buffer on every
    delta (CPython's in-place-resize optimisation only applies to a local with a
    refcount of 1), so the per-delta cost grows with the stream length. With the
    rope it is flat. Measured end-to-end through the real `_render` path:

        deltas    before     after
         2,000     4.7 ms    1.9 ms
         8,000    44.9 ms    8.4 ms
        20,000   172.7 ms   19.4 ms

    Asserts a RATIO rather than an absolute, so it means the same thing on any
    machine: a linear implementation grows ~8x for an 8x longer stream, a
    quadratic one ~64x. The 16x span keeps the fixed per-burst overhead from
    diluting the signal. Measured here: rope ~8x, pre-rope append 19.7x, so the
    12.0 threshold sits well clear of both.
    """
    import time

    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        app.set_timer = lambda delay, fn, *a, **k: None
        chunk = ev.TextDelta("word " * 2)

        async def burst(n: int) -> float:
            """Best-of-3 seconds to feed n deltas through _render."""
            best = float("inf")
            for _ in range(3):
                app._live_buf = ""
                started = time.perf_counter()
                for _ in range(n):
                    await app._render(chunk)
                best = min(best, time.perf_counter() - started)
            return best

        small = await burst(2_000)
        large = await burst(16_000)
        ratio = large / small
        assert ratio < 12.0, (
            f"streamed-text accumulation looks super-linear: 8x the deltas cost "
            f"{ratio:.1f}x the time (linear ~8x, quadratic ~64x). "
            f"small={small * 1000:.2f}ms large={large * 1000:.2f}ms"
        )
        await pilot.pause()


def test_tui_stream_accumulation_is_linear():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_stream_accumulation_is_linear())


async def _drive_custom_agent_stream_and_color():
    """Verify that a custom assistant (e.g. 'ralph') streams and commits with correct name and color."""
    import novacode_cli.ui_events as ev
    from textual.widgets import Static
    from rich.text import Text

    from novacode_cli.tui.app import NovaApp, ChatMessage
    from novacode_cli.ui.ui_elements import TokenTracker
    from novacode_cli.config.config import set_agent_color

    set_agent_color("ralph", "#ff007f")

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="ralph",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # 1. TextDelta streams
        await app._render(ev.TextDelta("Hello from Ralph"))
        assert app._stream_msg is not None

        # Verify the streaming card has correct headers and borders
        role_static = app._stream_msg.query_one(".role", Static)
        assert "Ralph" in str(role_static.render())
        assert app._stream_msg._custom_color == "#ff007f"

        # 2. AssistantMessage commits
        await app._render(
            ev.AssistantMessage(text="Hello from Ralph", agent_name="Ralph", agent_color="#ff007f")
        )
        assert app._stream_msg is None

        # Verify the committed message exists in transcript with correct color and name
        last_msg = app._transcript().children[-1]
        assert isinstance(last_msg, ChatMessage)
        role_static = last_msg.query_one(".role", Static)
        assert "Ralph" in str(role_static.render())
        assert last_msg._custom_color == "#ff007f"


def test_tui_custom_agent_stream_and_color():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_custom_agent_stream_and_color())


async def _drive_effort_command():
    """Verify that the /effort command changes reasoning effort configuration and switches models."""
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker
    from novacode_cli.config.nova_config import NovaConfig

    # Start fresh
    nova_config = NovaConfig()
    nova_config.delete("reasoning_effort")

    class _SSTest(_SS):
        async def switch_model(self, new_model):
            pass

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SSTest(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # Check default effort
        await app._passthrough_command("/effort")
        nova_config._load()
        assert nova_config.get("reasoning_effort") is None

        # Set effort to high
        await app._passthrough_command("/effort high")
        nova_config._load()
        assert nova_config.get("reasoning_effort") == "high"

        # Disable reasoning effort
        await app._passthrough_command("/effort off")
        nova_config._load()
        assert nova_config.get("reasoning_effort") == "off"


def test_tui_effort_command():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_effort_command())


async def _drive_transcript_cap():
    """The transcript is pruned from the top past the cap; tracked in-progress
    widgets survive even when they're the oldest."""
    from textual.widgets import Static

    import novacode_cli.tui.app as appmod
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    hi, lo = appmod._MAX_TRANSCRIPT_WIDGETS, appmod._TRANSCRIPT_LOW_WATER
    appmod._MAX_TRANSCRIPT_WIDGETS = 10
    appmod._TRANSCRIPT_LOW_WATER = 6
    try:
        app = NovaApp(
            agent=_FakeAgent(),
            assistant_id="nova-agent",
            session_state=_SS(),
            backend=None,
            token_tracker=TokenTracker(),
            image_tracker=None,
            model_name="m",
        )
        async with app.run_test() as pilot:
            # Mark an (old) widget as in-progress so pruning must spare it.
            # Use _stream_msg: _init_widget was removed from the app (/init is
            # log-only now), so assigning it protected nothing and the widget was
            # correctly pruned — the test was pinning a dead reference.
            protected = Static("PROTECTED")
            await app._mount(protected)
            app._stream_msg = protected
            for i in range(30):
                await app._mount(Static(f"line {i}"))
            await pilot.pause()
            tr = app._transcript()
            assert len(tr.children) <= appmod._MAX_TRANSCRIPT_WIDGETS, len(tr.children)
            assert protected in tr.children  # tracked widget survived pruning
    finally:
        appmod._MAX_TRANSCRIPT_WIDGETS = hi
        appmod._TRANSCRIPT_LOW_WATER = lo


def test_tui_transcript_cap():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_transcript_cap())


def _flat_strips(app) -> list:  # noqa: ANN001 — test helper, mirrors the file's style
    """The composed frame as [(text, fg_hex, bg_hex), ...] per segment."""
    out = []
    for strip in app.screen._compositor.render_strips():
        row = []
        for seg in strip:
            st = seg.style
            fg = bg = None
            if st is not None:
                if st.color is not None:
                    tc = st.color.get_truecolor()
                    fg = f"#{tc.red:02x}{tc.green:02x}{tc.blue:02x}"
                if st.bgcolor is not None:
                    tc = st.bgcolor.get_truecolor()
                    bg = f"#{tc.red:02x}{tc.green:02x}{tc.blue:02x}"
            row.append((seg.text, fg, bg))
        out.append(row)
    return out


async def _drive_context_gauge_two_tone():
    """The context meter must paint filled and empty cells DIFFERENTLY.

    Regression: _ctx_gauge returned a bare string that the caller styled with a
    single colour, so the empty ``░`` cells were as bright as the filled ``█``
    ones. At 6% the bar therefore looked full while the number read 6%.
    """
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    tt = TokenTracker()
    tt.set_baseline(int(128_000 * 0.06))  # a small, mostly-empty context
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=tt,
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(150, 40)) as pilot:
        await pilot.pause()
        app._status_tail = None
        app._refresh_status()
        await pilot.pause()

        rows = _flat_strips(app)
        gauge_rows = [
            row
            for row in rows
            if any("CTX" in seg[0] for seg in row) and any("\u2501" in seg[0] for seg in row)
        ]
        assert gauge_rows, "no context meter found in the rendered frame"
        row = gauge_rows[0]

        # The fill and the track share the ━ glyph; only colour tells them apart.
        line_colors = [fg for text, fg, _bg in row if "\u2501" in text or "\u2578" in text]
        fill_colors, track_colors = set(line_colors[:1]), set(line_colors[-1:])
        assert fill_colors, "meter has no filled cell at 6%"
        assert track_colors, "meter has no empty track at 6%"
        assert fill_colors.isdisjoint(track_colors), (
            f"filled and empty meter cells share a colour: fill={fill_colors} track={track_colors}"
        )


def test_tui_context_gauge_two_tone():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_context_gauge_two_tone())


async def test_tui_token_usage_and_compacted_context(monkeypatch: pytest.MonkeyPatch):
    from langchain_core.messages import HumanMessage

    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    class CompactedAgent(_FakeAgent):
        async def aget_state(self, config):
            state = _StateVal([HumanMessage(content="x" * 40000), HumanMessage(content="tail")])
            state.values["_summarization_event"] = {
                "cutoff_index": 1,
                "summary_message": HumanMessage(content="summary"),
            }
            return state

    tracker = TokenTracker()
    tracker.set_model("gpt-4o")
    app = NovaApp(
        agent=CompactedAgent(), assistant_id="nova-agent", session_state=_SS(),
        backend=None, token_tracker=tracker, image_tracker=None, model_name="gpt-4o",
    )
    async with app.run_test(size=(150, 40)):
        await app._render(ev.ContextUsage(input_tokens=2000))
        assert tracker.current_context == 2000, "the gauge moves during the turn"
        await app._render(
            ev.UsageUpdate(
                input_tokens=500, output_tokens=40, session_tokens=2570,
                cache_read_tokens=1500, session_input_tokens=2500,
            )
        )
        assert tracker.current_context == 500
        # 1,500 cached of 2,500 sent over the turn's two calls, not of the last 500.
        assert tracker.cache_hit_percentage == 60
        assert tracker.session_total_tokens == 2570
        await app._render(ev.CompactionNotice())
        assert tracker.session_total_tokens == 2570
        assert tracker.get_breakdown().total_tokens < 1000
        app._refresh_quota()
        # The cumulative figure is a COUNT, not a percentage of a budget: the
        # old "N% of 1.0M budget" meter divided by a hardcoded 1M that nothing
        # read or enforced, and since the count is monotonic it was guaranteed
        # to read past 100% in a long session (observed at 1087%). Assert the
        # count renders and that no budget/percentage language survives.
        quota = str(app.query_one("#info-quota").render())
        assert "3k used" in quota  # 2570 tokens, rounded by _fmt_tokens
        assert "budget" not in quota
        assert "% of" not in quota


async def _drive_footer_follows_theme():
    """Every footer segment must recolour when the theme changes.

    Regression: the status line, info bar and prompt carried hardcoded
    tokyo-night hexes inside Rich ``Text`` styles, which CSS never rewrites — so
    ``/theme`` recoloured the CSS-driven widgets but left the footer neon. The
    artifacts cell was a second offender: it was only repainted by its registry
    observer, so it kept the previous theme's colour.
    """
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="deepseek-v4.1-flash",
    )
    async with app.run_test(size=(150, 40)) as pilot:
        await pilot.pause()

        # text -> fg color, for every coloured segment in the footer rows.
        sampled: dict[str, dict[str, str]] = {}
        accents: dict[str, str] = {}
        for theme in ("flexoki", "matrix"):
            app.theme = theme
            await pilot.pause()
            await asyncio.sleep(0.15)
            app._status_tail = None
            app._refresh_status()
            app._refresh_info_bar()
            await pilot.pause()

            per_text: dict[str, str] = {}
            for row in _flat_strips(app):
                joined = "".join(seg[0] for seg in row)
                if "WORKSPACE" in joined or "Artifacts" in joined or "CTX" in joined:
                    for text, fg, _bg in row:
                        if text.strip() and fg:
                            per_text.setdefault(text.strip(), fg)
            sampled[theme] = per_text
            accent = app.get_theme(theme).accent
            accents[theme] = accent if accent.startswith("#") else f"#{accent}"

        flexoki, matrix = sampled["flexoki"], sampled["matrix"]
        assert flexoki, f"nothing sampled for flexoki: {sampled}"
        assert matrix, f"nothing sampled for matrix: {sampled}"

        # EVERY footer segment must change colour. A hardcoded hex inside a Rich
        # Text survives the switch, so it would show up here as a text run whose
        # colour is identical on both themes.
        unchanged = {
            text: flexoki[text]
            for text in set(flexoki) & set(matrix)
            if flexoki[text].lower() == matrix[text].lower()
        }
        assert not unchanged, (
            f"these footer segments kept the same colour across themes, so they "
            f"are not theme-driven: {unchanged}"
        )

        # The theme accent must actually appear in the footer on each theme.
        for theme in ("flexoki", "matrix"):
            want = accents[theme].lower()
            assert any(c.lower() == want for c in sampled[theme].values()), (
                f"{theme} accent {want} absent from the footer: "
                f"{sorted(set(sampled[theme].values()))}"
            )


def test_tui_footer_follows_theme():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_footer_follows_theme())


async def _drive_palette_noop():
    """_update_palette doesn't rebuild the OptionList when candidates are
    unchanged; on_key bails fast when the palette is hidden."""
    from textual.widgets import OptionList

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        # Keep prompt state consistent with the completion request; cursor events
        # also refresh completion, so an empty prompt would hide this palette.
        from novacode_cli.tui.app import PromptInput

        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "/h"
        prompt.cursor_position = 2
        await pilot.pause()
        await app.workers.wait_for_complete()
        app._hide_palette()
        palette = app._w("#cmdpalette", OptionList)
        rebuilds = {"n": 0}
        _orig_clear = palette.clear_options

        def _counting_clear(*a, **k):
            rebuilds["n"] += 1
            return _orig_clear(*a, **k)

        palette.clear_options = _counting_clear

        app._update_palette("/h")  # matches /help, /hooks, … → builds once
        await app.workers.wait_for_complete()
        assert app._last_palette and all(c.startswith("/h") for c in app._last_palette)
        assert rebuilds["n"] == 1
        first_list = list(app._last_palette)
        app._update_palette("/h")  # identical input → candidates unchanged
        await app.workers.wait_for_complete()
        assert rebuilds["n"] == 1, "palette rebuilt despite unchanged candidates"
        assert app._last_palette == first_list

        # on_key is a no-op (no exception) when the palette is hidden.
        app._hide_palette()

        class _K:
            key = "down"

            def stop(self):
                pass

            def prevent_default(self):
                pass

        assert app.on_key(_K()) is None


def test_tui_palette_noop():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_palette_noop())


async def _drive_startup_info():
    """The startup info bar renders the model and cwd on mount.

    The startup *log lines* this test once asserted were deliberately removed in
    04b4e0b ("Remove startup log lines from TUI") - the model name and workspace
    now render in the info bar (``#info-model`` / ``#info-workspace``) rather
    than as transcript ``.logline`` widgets, so assert there.
    """
    from textual.widgets import Static

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="deepseek-v4",
        session_manager=None,
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        # `_refresh_info_bar` runs on mount; if it did not, these cells stay empty
        # (the model cell's initial value) and the assertions below catch it.
        model = str(app.query_one("#info-model", Static).render())
        workspace = str(app.query_one("#info-workspace", Static).render())
        assert model == "deepseek-v4", model
        assert workspace not in ("", "\u2014"), workspace


def test_tui_startup_info():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_startup_info())


def test_router_mode_info_bar_uses_the_selected_route(monkeypatch):
    """Router mode labels the footer dynamically and follows the chosen route."""
    from novacode_cli.config import nova_config
    from novacode_cli.tui.app import NovaApp, _router_model_display
    from novacode_cli.ui.ui_elements import TokenTracker

    class _RouterConfig:
        enabled = True

        def get_router_enabled(self):
            return self.enabled

        def get_router_routes(self):
            return [{"id": "coding", "model": "deepseek-v4.1-flash"}]

    config = _RouterConfig()
    monkeypatch.setattr(nova_config, "NovaConfig", lambda: config)
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="base-model",
        session_manager=None,
    )
    app._refresh_info_bar = lambda: None

    app._refresh_router_model_from_state({"model_route": "coding"})

    assert _router_model_display(
        app._router_mode_enabled, app.model_name, app._routed_model_name
    ) == ("DYNAMIC (ROUTER MODE)", "MODEL · deepseek-v4.1-flash")

    config.enabled = False
    app._refresh_router_model_from_state({"model_route": "coding"})
    assert _router_model_display(
        app._router_mode_enabled, app.model_name, app._routed_model_name
    ) == ("MODEL", "base-model")


def test_plan_agent_shares_steering_list(monkeypatch):
    """The plan agent's SteeringMiddleware holds the SAME list as the session,
    even when it starts empty (regression for the `or []` reference bug)."""
    import deepagents.graph as dg
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from novacode_cli.agents.plan_agent import create_plan_agent_with_config

    captured: dict = {}

    def _fake_create_deep_agent(**kw):
        captured["middleware"] = kw.get("middleware")
        return object()  # the factory wraps this as (agent, backend)

    monkeypatch.setattr(dg, "create_deep_agent", _fake_create_deep_agent)

    shared: list = []  # empty on purpose — the bug swapped this for a fresh []
    create_plan_agent_with_config(
        model=FakeListChatModel(responses=["x"]),
        assistant_id="nova",
        tools=[],
        steering_instructions=shared,
    )
    mws = captured["middleware"] or []
    steer = next(m for m in mws if type(m).__name__ == "SteeringMiddleware")
    # Must be the SAME object, so live appends are visible to the plan agent.
    assert steer._instructions is shared


async def _drive_approval():
    """Rich approval modal: 'a' auto-approves and sets the session flag."""
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import ApprovalModal, NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSManual(_SS):
        auto_approve = False
        plan_mode_enabled = False

    ss = _SSManual()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        fut = asyncio.get_event_loop().create_future()
        req = ev.InterruptRequest(
            kind="tool",
            payload={"action_requests": [{"name": "shell", "args": {"command": "ls"}}]},
            future=fut,
        )
        app.run_worker(app._handle_interrupt(req))
        await _wait_for_screen(app, pilot, ApprovalModal)
        assert isinstance(app.screen, ApprovalModal), type(app.screen).__name__
        # Choices must be present and reachable (regression: a long body used to
        # push the OptionList off-screen, leaving only Enter usable).
        from textual.widgets import OptionList

        # The OptionList populates after mount; one pause() raced it.
        await _wait_until(
            pilot, lambda: app.screen.query_one("#choices", OptionList).option_count >= 2
        )
        choices = app.screen.query_one("#choices", OptionList)
        assert choices.option_count >= 2, choices.option_count
        assert app.screen.query("#modal-body-scroll"), "body must be in a scroll region"
        await pilot.press("a")  # auto-approve for this session
        res = await asyncio.wait_for(fut, 2)
        assert res["decisions"][0]["type"] == "approve", res
        assert ss.auto_approve is True


def test_tui_live_render():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_live_render())


async def _drive_parallel_fileops():
    """Parallel read_file rows finalize independently by call_id."""
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await app._render(
            ev.ToolCall(name="read_file", display_str="read_file(a.py)", icon="+", call_id="c1")
        )
        await app._render(
            ev.ToolCall(name="read_file", display_str="read_file(b.py)", icon="+", call_id="c2")
        )
        assert len(app._tool_components) == 2
        await app._render(ev.FileOp(record=None, full_output="content-B", call_id="c2"))
        await app._render(ev.FileOp(record=None, full_output="content-A", call_id="c1"))
        comps = list(app.query("Collapsible.tool"))
        assert len(comps) == 2
        assert [c.heading.render().plain for c in comps] == [
            "Ran read_file(a.py)", "Ran read_file(b.py)",
        ]
        for card in comps:
            assert card.collapsed
            assert card.source is None and card.output is None
            card.collapsed = False
        await pilot.pause()
        assert "content-A" in comps[0].output.render().plain
        assert "content-B" in comps[1].output.render().plain
        assert not any(c.has_class("tool-active") for c in comps)
        assert not app._tool_components


def test_tui_approval_modal():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_approval())


async def _drive_diff_component():
    """An edit_file FileOp renders its full diff in a dedicated tool panel."""
    import novacode_cli.ui_events as ev

    from novacode_cli.file_ops import FileOperationRecord, FileOpMetrics
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    rec = FileOperationRecord(
        tool_name="edit_file",
        display_path="/workspace/joji.md",
        physical_path=None,
        tool_call_id="c1",
        status="success",
        metrics=FileOpMetrics(lines_added=96, lines_removed=0),
        diff="--- a\n+++ b\n@@ -0,0 +1 @@\n+# Joji\n",
    )
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await app._render(
            ev.ToolCall(
                name="edit_file",
                display_str="edit_file(/workspace/joji.md)",
                icon="+",
                call_id="c1",
            )
        )
        await app._render(ev.FileOp(record=rec, full_output="", call_id="c1"))
        comps = list(app.query("Collapsible.tool"))
        assert len(comps) == 1
        assert "+96 / -0" in comps[0].preview.render().plain
        assert not comps[0].has_class("tool-active")
        assert len(app._tool_components) == 0


def test_tui_parallel_fileops():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_parallel_fileops())


async def _drive_remote_screen():
    """/remote opens a native screen rendering bridge status as TUI components."""
    from textual.widgets import Button, Static

    from novacode_cli.tui.app import NovaApp, NovaStatusBar, RemoteScreen
    from novacode_cli.ui.ui_elements import TokenTracker

    class _Mgr:
        active_bridges: list = []

    class _SSRemote(_SS):
        def __init__(self):
            self._remote_bridge_manager = _Mgr()
            self._remote_message_queue = None

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SSRemote(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        inp = app.query_one("#prompt")
        inp.value = "/remote"
        inp.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RemoteScreen), type(app.screen).__name__
        status = str(app.screen.query_one("#remote-status", Static).render())
        assert "No bridges active" in status, status
        assert app.screen.query_one("#start-discord", Button)
        app.screen.query_one("#close", Button).press()
        await pilot.pause()


def test_tui_diff_component():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_diff_component())


async def _drive_native_todos():
    """Todos render into the docked panel and update in place (no pile-up).

    The checklist is docked (#todo-dock) rather than mounted into the
    transcript, so it stays on screen instead of scrolling away mid-task.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await app._render(
            ev.TodoUpdate(
                todos=[
                    {"content": "x", "status": "completed"},
                    {"content": "y", "status": "in_progress"},
                ],
                agent_name=None,
            )
        )
        from textual.widgets import Static as _Static

        dock = app.query_one("#todo-dock", _Static)
        assert app._todos, "todo data should be held per-pane"
        assert dock.has_class("active"), "dock should be visible once there are todos"
        assert "y" in str(dock.render())
        # It is chrome, not transcript content — nothing was mounted into the log.
        assert len(app.query(".todos")) == 0

        # A second update repaints the same widget rather than piling up.
        await app._render(
            ev.TodoUpdate(todos=[{"content": "x", "status": "completed"}], agent_name=None)
        )
        assert len(app.query("#todo-dock")) == 1
        assert "y" not in str(dock.render()), "stale item should be gone"

        # An empty list hides the dock so it costs no rows when unused.
        await app._render(ev.TodoUpdate(todos=[], agent_name=None))
        assert not dock.has_class("active")


def test_tui_remote_screen():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_remote_screen())


async def _drive_init_routes_native():
    """/init routes to the native handler (not the 'unavailable' fallback)."""
    import novacode_cli.config.config as cfg
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    from unittest.mock import Mock

    notifications = Mock(wraps=app.notify)
    app.notify = notifications
    async with app.run_test() as pilot:
        prev_root = cfg.settings.project_root
        cfg.settings.project_root = None  # deterministic no-project path
        try:
            inp = app.query_one("#prompt")
            inp.value = "/init"
            inp.focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            # Toast notices are coalesced on a 0.5s timer; let the flush fire.
            await pilot.pause(delay=0.6)
        finally:
            cfg.settings.project_root = prev_root
        # native notice rendered; not the "isn't available in --tui" fallback
        texts = " ".join(call.args[0] for call in notifications.call_args_list)
        assert "isn't available" not in texts, texts
        assert "requires a project" in texts or "Initializing NOVA.md" in texts, texts


async def _drive_todos_survive_a_turn():
    """The dock must NOT clear at a turn boundary — that is the point of docking.

    _reset_streaming() runs at the start of every turn; clearing the checklist
    there would wipe it on each new prompt.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        from textual.widgets import Static as _Static

        await app._render(
            ev.TodoUpdate(todos=[{"content": "keep me", "status": "pending"}], agent_name=None)
        )
        dock = app.query_one("#todo-dock", _Static)
        assert dock.has_class("active")

        app._reset_streaming()  # what the start of every turn does
        await pilot.pause()
        assert dock.has_class("active"), "checklist vanished at a turn boundary"
        assert "keep me" in str(dock.render())


async def _drive_todos_are_per_pane():
    """The dock is app-global but the data is per-pane; a switch must repaint.

    Otherwise the previous session's checklist sits under the pane you are
    looking at.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        from textual.widgets import Static as _Static

        await app._render(
            ev.TodoUpdate(
                todos=[{"content": "pane one item", "status": "pending"}], agent_name=None
            )
        )
        dock = app.query_one("#todo-dock", _Static)
        assert "pane one item" in str(dock.render())

        # _todos/_todos_agent must travel with the pane, not the app.
        from novacode_cli.tui.session_pane import STATEFUL_ATTRS

        assert "_todos" in STATEFUL_ATTRS
        assert "_todos_agent" in STATEFUL_ATTRS

        # A pane whose saved state has no todos repaints to empty.
        app._todos = []
        app._todos_agent = None
        app._paint_todos(app._todos, app._todos_agent)
        await pilot.pause()
        assert not dock.has_class("active")
        assert "pane one item" not in str(dock.render())


def test_tui_todos_survive_a_turn():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_todos_survive_a_turn())


def test_tui_todos_are_per_pane():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_todos_are_per_pane())


def _mk_todos(n_done, n_total):
    return [
        {"content": f"task {i}", "status": "completed" if i < n_done else "pending"}
        for i in range(n_total)
    ]


async def _drive_todo_dock_does_not_cover_the_prompt():
    """The dock must take its OWN rows, not paint over the input.

    It was a second dock:bottom sibling of #prompt-dock, so both claimed the
    same rows: the checklist rendered on top of the input and only showed up
    after a terminal resize forced a reflow.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        from textual.widgets import Static as _Static

        await app._render(ev.TodoUpdate(todos=_mk_todos(1, 5), agent_name=None))
        for _ in range(3):
            await pilot.pause()

        dock = app.query_one("#todo-dock", _Static).region
        row = app.query_one("#prompt-row").region
        assert dock.height > 0, "dock rendered with no height"
        overlap = set(range(dock.y, dock.y + dock.height)) & set(range(row.y, row.y + row.height))
        assert not overlap, f"todo dock is painting over the input rows: {sorted(overlap)}"


async def _drive_todo_dock_collapses():
    """Clicking the dock collapses it to a one-line header, and expands it back."""
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        from textual.widgets import Static as _Static

        await app._render(ev.TodoUpdate(todos=_mk_todos(1, 5), agent_name=None))
        for _ in range(3):
            await pilot.pause()
        dock = app.query_one("#todo-dock", _Static)
        expanded = dock.size.height
        assert expanded > 1

        await pilot.click("#todo-dock")
        for _ in range(3):
            await pilot.pause()
        assert dock.has_class("collapsed"), "clicking the dock should collapse it"
        assert dock.size.height == 1, f"collapsed to {dock.size.height} rows"
        # The summary must survive collapsing — it is the only row left.
        assert "1/5" in str(dock.render())

        await pilot.click("#todo-dock")
        for _ in range(3):
            await pilot.pause()
        assert not dock.has_class("collapsed"), "clicking again should expand it"
        assert dock.size.height == expanded

        # A click elsewhere must not toggle the checklist.
        await pilot.click("#prompt")
        for _ in range(3):
            await pilot.pause()
        assert not dock.has_class("collapsed"), "unrelated click toggled the dock"


async def _drive_todo_dock_dismisses_when_all_done():
    """A fully-checked list dismisses itself and gives the rows back."""
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        from textual.widgets import Static as _Static

        await app._render(ev.TodoUpdate(todos=_mk_todos(2, 3), agent_name=None))
        for _ in range(3):
            await pilot.pause()
        dock = app.query_one("#todo-dock", _Static)
        assert dock.has_class("active"), "partial list should be shown"
        with_todos = app.query_one("#transcript").region.height

        await app._render(ev.TodoUpdate(todos=_mk_todos(3, 3), agent_name=None))
        for _ in range(3):
            await pilot.pause()
        assert not dock.has_class("active"), "all-complete list should dismiss"
        assert dock.size.height == 0
        assert app.query_one("#transcript").region.height > with_todos, (
            "transcript should reclaim the dismissed rows"
        )


def test_tui_todo_dock_does_not_cover_the_prompt():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_todo_dock_does_not_cover_the_prompt())


def test_tui_todo_dock_collapses():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_todo_dock_collapses())


def test_tui_todo_dock_dismisses_when_all_done():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_todo_dock_dismisses_when_all_done())


async def _drive_prompt_grows_and_takes_newlines():
    """The prompt is multi-line: it grows with content and accepts newlines.

    It used to be a single-line Input with a fixed min-height, so pasting or
    composing multi-line text neither expanded the box nor was even possible
    to type — there was no key that inserted a newline.
    """
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        p = app.query_one("#prompt", PromptInput)
        p.focus()

        async def settle():
            for _ in range(3):
                await pilot.pause()

        await settle()
        one_line = p.size.height

        p.text = "\n".join(f"line {i}" for i in range(6))
        await settle()
        assert p.size.height > one_line, "prompt did not grow for multi-line text"

        # A very long list must clamp rather than swallow the screen.
        p.text = "\n".join(f"line {i}" for i in range(200))
        await settle()
        assert p.size.height <= 15, f"prompt grew to {p.size.height} rows"

        # shift+enter inserts a newline instead of submitting.
        p.text = "abc"
        p.move_cursor(p.document.end)
        await settle()
        await pilot.press("shift+enter")
        await settle()
        assert p.text == "abc\n", repr(p.text)


async def _drive_prompt_edits_and_wraps():
    """The composer edits at the cursor and wraps without changing the draft."""
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(80, 30)) as pilot:
        p = app.query_one("#prompt", PromptInput)
        p.focus()
        await pilot.pause()
        initial_height = p.size.height

        p.text = "first\nsecond"
        await pilot.pause()
        assert p.size.height > initial_height
        p.move_cursor((1, 3))
        await pilot.press("left", "backspace", "X", "up", "home", "right", "Y")
        assert p.text == "fYirst\nsXcond"
        assert p.cursor_location[0] == 0

        p.text = "abc\ndef"
        p.move_cursor((0, 1))
        await pilot.press("down", "right", "delete")
        assert p.text == "abc\nde"

        p.text = "a" * 300
        await pilot.pause()
        await pilot.pause()
        assert p.soft_wrap
        assert p.text == "a" * 300
        assert p.size.height > initial_height
        p.text = "short"
        await pilot.pause()
        await pilot.pause()
        assert p.size.height == initial_height


async def _drive_prompt_enter_still_submits():
    """enter must still send — TextArea would otherwise insert a newline."""
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        p = app.query_one("#prompt", PromptInput)
        p.focus()
        p.text = "hello nova"
        for _ in range(2):
            await pilot.pause()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        for _ in range(3):
            await pilot.pause()
        assert p.text == "", "enter did not submit (prompt still holds text)"
        assert len(app.query_one("#transcript").children) > 0


def test_tui_prompt_grows_and_takes_newlines():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_prompt_grows_and_takes_newlines())


def test_tui_prompt_edits_and_wraps():
    asyncio.run(_drive_prompt_edits_and_wraps())


def test_tui_prompt_enter_still_submits():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_prompt_enter_still_submits())


async def _drive_prune_keeps_up_during_a_burst():
    """Pruning must keep the transcript bounded DURING a fast log burst.

    _prune_transcript is sync, and Widget.remove() returns an AwaitRemove that
    was never awaited — so a loop of N removals queued N messages the event
    loop had no chance to drain. Under a burst the transcript grew to 800+
    widgets against a 400 cap and every layout pass got proportionally slower.
    remove_children() does the whole batch in one operation.
    """
    import novacode_cli.tui.app as appmod
    from rich.text import Text as RText

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        for _ in range(2):
            await pilot.pause()
        cap = appmod._MAX_TRANSCRIPT_WIDGETS
        # A burst with NO awaits between logs — a fast tool/output stream.
        for i in range(cap * 3):
            app._log(RText(f"burst {i}"), transcript=True)
        for _ in range(10):
            await pilot.pause()
        n = len(app.query_one("#transcript").children)
        assert n <= cap, f"transcript grew to {n} against a cap of {cap}"

        # And the removal must be BATCHED. Per-widget remove() queued one
        # message each; with the cap at 200 a burst issued ~1500 of them,
        # which is what made the event loop fall behind. Count the calls.
        tr = app._transcript()
        calls = {"batch": 0}
        real = tr.remove_children

        def counting(widgets=None):
            calls["batch"] += 1
            return real(widgets) if widgets is not None else real()

        tr.remove_children = counting  # type: ignore[assignment]
        for i in range(cap):
            app._log(RText(f"second {i}"), transcript=True)
        for _ in range(10):
            await pilot.pause()
        assert calls["batch"] > 0, (
            "pruning did not use remove_children — per-widget remove() queues "
            "one message per widget and the event loop falls behind"
        )


def test_tui_prune_keeps_up_during_a_burst():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_prune_keeps_up_during_a_burst())


def test_tool_group_history_trims_completed_entries_but_keeps_pending_calls():
    from novacode_cli.tui.app import NovaApp

    app = object.__new__(NovaApp)
    app._tool_group_entries = [
        {"mark": "running" if i == 0 else "done", "id": i}
        for i in range(250)
    ]
    app._tool_group_lines = {"pending": 0, "completed": 1}
    app._tool_group_last_idx = 249

    app._trim_tool_group_history()

    assert len(app._tool_group_entries) == 201
    assert app._tool_group_entries[0]["id"] == 0  # active call remains addressable
    assert app._tool_group_lines == {"pending": 0}
    assert app._tool_group_last_idx == 200


def test_pending_background_notes_are_bounded():
    from novacode_cli.tui.app import NovaApp

    app = object.__new__(NovaApp)
    app._pending_job_notes = []
    for i in range(150):
        app._queue_pending_job_note(f"task {i}")

    assert len(app._pending_job_notes) == 100
    assert app._pending_job_notes[0] == "task 50"
    assert app._pending_job_notes[-1] == "task 149"


def test_responsive_breakpoints_follow_width_and_height_changes():
    from novacode_cli.tui.app import _responsive_breakpoints

    assert _responsive_breakpoints(120, 30) == (False, False, False, False)
    assert _responsive_breakpoints(80, 30) == (True, False, False, False)
    assert _responsive_breakpoints(60, 18) == (True, True, True, False)
    assert _responsive_breakpoints(45, 10) == (True, True, True, True)
    assert _responsive_breakpoints(140, 35) == (False, False, False, False)

    from types import SimpleNamespace

    from novacode_cli.tui.app import NovaApp

    class Screen:
        def __init__(self):
            self.classes = {}

        def set_class(self, value, name):
            self.classes[name] = value

    root = Screen()
    modal = Screen()
    app = SimpleNamespace(
        size=SimpleNamespace(width=60, height=18),
        screen=modal,
        _root_screen=root,
        _narrow=False,
        _compact=False,
        _short=False,
        _tiny=False,
        _refresh_status=lambda: None,
        _apply_interface_style=lambda: None,
        _set_nova_indicator=lambda *args, **kwargs: None,
    )
    NovaApp._apply_responsive_layout(app)
    expected = {"narrow": True, "compact": True, "short": True, "tiny": False}
    assert root.classes == expected
    assert modal.classes == expected

    app.size = SimpleNamespace(width=140, height=35)
    NovaApp._apply_responsive_layout(app)
    assert all(value is False for value in root.classes.values())


async def _drive_tool_group_line_cache():
    """A cached tool line must still refresh when its result arrives.

    _refresh_tool_group runs on every tool call AND every tool result, and
    re-rendered all ~100 lines each time. The lines are now cached per entry,
    so the risk is the opposite failure: a stale line that never updates.
    """
    from textual.widgets import Static as _Static

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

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
        for _ in range(3):
            await pilot.pause()

        await app._ensure_tool_group()
        app._add_tool_group_call("c1", "read a.py", "read_file")
        for _ in range(2):
            await pilot.pause()
        # The running-line paint is coalesced on the same ~100 ms
        # _schedule_tool_group_refresh timer as the result paint below, so a
        # fixed pause count can land before the flush and read an empty body.
        # This flaked on unmodified HEAD too (3 of 5 runs), which is why the
        # wait is explicit rather than another pause.
        await asyncio.sleep(0.15)
        for _ in range(2):
            await pilot.pause()
        lst = app._tool_group_body.query_one("#tool-group-list", _Static)
        # The status mark is a theme-coloured bullet, not an emoji: ⏳/✓/✗ are
        # painted by the terminal's own font, so /theme could not move them.
        # A running call is the pending colour; a finished one is ok/fail.
        running_txt = str(lst.render())
        assert "•" in running_txt, "running line should show a bullet"
        assert "⏳" not in running_txt, "the hourglass emoji should be gone"
        app._mark_tool_group_result("c1", is_error=False, detail="42 lines")
        # The successful-result paint is coalesced on a ~100 ms timer
        # (_schedule_tool_group_refresh), so wait past it before asserting.
        for _ in range(4):
            await pilot.pause()
        await asyncio.sleep(0.15)
        for _ in range(2):
            await pilot.pause()
        txt = str(lst.render())
        assert "•" in txt, "result did not replace the running mark"
        assert "✓" not in txt, "the check emoji should be gone"
        assert "42 lines" in txt, "result detail missing"
        await app._ensure_tool_group()
        app._add_tool_group_call("c2", "bad cmd", "shell")
        app._mark_tool_group_result("c2", is_error=True, detail="boom")
        for _ in range(2):
            await pilot.pause()
        err_txt = str(lst.render())
        assert "✗" not in err_txt, "the cross emoji should be gone"
        assert "boom" in err_txt, "the failed call's detail should still render"


async def _drive_tool_group_coalescing():
    """A burst of tool events paints once, but loses nothing.

    Tool events fire twice per call (start + result) and each repainted the
    group immediately — 10 quick calls meant 20 repaints of the same widget.
    The paint is now coalesced on a ~100 ms timer, so these pin the three ways
    that could go wrong: dropped content, a delayed error, and a pending paint
    lost when the group closes.
    """
    from rich.text import Text as RText
    from textual.widgets import Static as _Static

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    async def settle(pilot):
        for _ in range(8):
            await pilot.pause()
        await asyncio.sleep(0.15)  # let the coalescing timer fire
        for _ in range(3):
            await pilot.pause()

    async with app.run_test(size=(120, 40)) as pilot:
        for _ in range(3):
            await pilot.pause()

        for i in range(10):
            await app._ensure_tool_group()
            app._add_tool_group_call(f"b{i}", f"read f{i}.py", "read_file")
            app._mark_tool_group_result(f"b{i}", is_error=False, detail=f"ok{i}")
        await settle(pilot)
        lst = app._tool_group_body.query_one("#tool-group-list", _Static)
        txt = str(lst.render())
        for i in range(10):
            assert f"ok{i}" in txt, f"call {i} was dropped by coalescing"
        assert "⏳" not in txt, "a call is still showing as running"

        # An error must NOT wait for the timer: the group pops open, so stale
        # content would be visible for up to 100 ms.
        await app._ensure_tool_group()
        app._add_tool_group_call("e1", "bad", "shell")
        app._mark_tool_group_result("e1", is_error=True, detail="boom")
        await pilot.pause()  # ONE pause — deliberately no timer window
        assert "boom" in str(lst.render()), "error did not paint immediately"

        # Closing the group must flush a pending paint, or the last result is
        # lost (the timer would fire after _tool_group is None).
        await app._ensure_tool_group()
        app._add_tool_group_call("z1", "last one", "read_file")
        app._mark_tool_group_result("z1", is_error=False, detail="finaldetail")
        app._log(RText("something else"), transcript=True)  # closes the tool group
        await settle(pilot)
        assert "finaldetail" in str(lst.render()), "pending paint was lost when the group closed"


def test_tui_tool_group_coalescing():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_tool_group_coalescing())


async def _drive_tool_error_detail_is_shown():
    """A failed call's full output renders under its line, not just the summary.

    The one-line ``detail`` is a 110-char summary; a traceback is what the user
    actually needs to diagnose a failure, and it used to be truncated away.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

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
        await app._render(
            ev.ToolCall(
                name="shell",
                display_str="bad cmd",
                icon="*",
                is_main_agent=True,
                args={},
                call_id="e1",
            )
        )
        await app._render(
            ev.ToolResult(
                preview="boom",
                is_error=True,
                full_output="Traceback (most recent call last):\n  File x.py line 3\nValueError: nope",
                call_id="e1",
            )
        )
        # The error path paints immediately (no coalescing timer), but the mount
        # of the group itself is async, so give it a beat.
        await asyncio.sleep(0.15)
        for _ in range(3):
            await pilot.pause()
        failed_panel = app.query("CodeModePanel").first()
        assert failed_panel.heading.render().plain == "Failed bad cmd"
        assert failed_panel.note.render().plain == "boom"
        txt = "\n".join(line.text for line in failed_panel.output.lines)
        assert "ValueError: nope" in txt
        assert "Traceback" in txt

        # A successful call must NOT carry an error block.
        await app._render(
            ev.ToolCall(
                name="read_file",
                display_str="read a.py",
                icon="*",
                is_main_agent=True,
                args={},
                call_id="ok1",
            )
        )
        await app._render(
            ev.ToolResult(preview="42 lines", is_error=False, full_output="x", call_id="ok1")
        )
        await asyncio.sleep(0.15)
        for _ in range(3):
            await pilot.pause()
        success = app.query("CodeModePanel").last()
        assert success.heading.render().plain == "Ran read a.py"
        assert not success.has_class("failed")
        success.collapsed = False
        await pilot.pause()
        assert "Traceback" not in success.output.render().plain
        assert "Traceback" in "\n".join(line.text for line in failed_panel.output.lines)



def test_tui_tool_error_detail_is_shown():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_tool_error_detail_is_shown())


async def _drive_tool_group_survives_closed_group():
    """Adding a shell call after the group has closed must not crash.

    `_ensure_tool_group` assigns `self._tool_group` BEFORE its mount awaits
    complete, so a concurrent `_close_tool_group` (a turn boundary, a queued
    non-tool event) can null it while the shell branch of
    `_add_tool_group_call` still runs. That dereference used to be unguarded
    and raised `AttributeError: 'NoneType' object has no attribute 'collapsed'`.
    """
    import novacode_cli.ui_events as ev

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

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
        for _ in range(3):
            await pilot.pause()
        # Open a tool group, then close it out from under the add path.
        await app._ensure_tool_group()
        app._close_tool_group()
        assert app._tool_group is None
        # This used to raise AttributeError on the unguarded .collapsed write.
        app._add_tool_group_call("c1", "shell(ls)", "shell")
        await pilot.pause()


def test_tui_tool_group_survives_closed_group():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_tool_group_survives_closed_group())


def test_tui_tool_group_line_cache():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_tool_group_line_cache())


def test_tui_native_todos():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_native_todos())


async def _drive_native_diff_body():
    """An edit_file FileOp renders a NATIVE colored diff in its dedicated panel."""
    import novacode_cli.ui_events as ev
    from textual.widgets import Static

    from novacode_cli.file_ops import FileOperationRecord, FileOpMetrics
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    rec = FileOperationRecord(
        tool_name="edit_file",
        display_path="/x/joji.md",
        physical_path=None,
        tool_call_id="c1",
        status="success",
        metrics=FileOpMetrics(lines_added=2, lines_removed=1),
        diff="--- a\n+++ b\n@@ -1 +1,2 @@\n-old line\n+# Joji\n+Singer\n",
    )
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await app._render(
            ev.ToolCall(
                name="edit_file",
                display_str="edit_file(/x/joji.md)",
                icon="+",
                call_id="c1",
            )
        )
        await app._render(ev.FileOp(record=rec, full_output="", call_id="c1"))
        await pilot.pause()
        comp = app.query("Collapsible.tool").first()
        assert not comp.collapsed
        body = str(comp.query_one(".toolbody", Static).render())
        assert "+# Joji" in body and "-old line" in body, body
        assert "+2 / -1" in comp.preview.render().plain


async def _drive_native_bash():
    """! commands stream their subprocess output into the chat."""
    from textual.widgets import Input, Static
    from novacode_cli.tui.widgets import OutputLog, PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        inp = app.query_one("#prompt", PromptInput)
        inp.value = "!echo hi-from-shell"
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        for _ in range(5):
            await pilot.pause()
        # `!cmd` renders in chat while the Nova prompt stays usable.

        block = app.query_one("#transcript").query(".bash-inline").last()
        head = str(block.query_one(".bash-inline-head", Static).render())
        assert head.startswith("! echo hi-from-shell"), head
        assert "running" not in head, head
        assert "hi-from-shell" in " ".join(
            strip.text for strip in block.query_one(OutputLog).lines
        )


def test_tui_native_diff_body():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_native_diff_body())


def test_tui_native_bash():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_native_bash())


def test_tui_init_routes_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_init_routes_native())


async def _drive_trace_log_plan_native():
    """/trace, /log, /plan render natively (not the 'unavailable' fallback)."""
    from textual.widgets import Input, Static
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSPlan(_SS):
        plan_agent = None
        plan_backend = None

        def clear_plan_agent(self):
            self.plan_agent = None

    ss = _SSPlan()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    async def submit(pilot, t):
        inp = app.query_one("#prompt", PromptInput)
        inp.value = t
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    async with app.run_test() as pilot:
        await submit(pilot, "/trace")
        await submit(pilot, "/trace disable")  # native, no passthrough
        await submit(pilot, "/trace help")
        await submit(pilot, "/log")
        await submit(pilot, "/log grep nonexistent_pattern_xyz")  # native grep
        await submit(pilot, "/plan status")
        await submit(pilot, "/plan off")
        assert ss.plan_mode_enabled is False
        # plan-mode routing helper falls back to the main agent when off
        ag, _ = app._active_agent()
        assert ag is app.agent
        txt = " ".join(str(w.render()) for w in app.query("#transcript .logline").results(Static))
        assert "isn't available" not in txt, txt


async def _drive_steer_save_native():
    """/steer (add/list/clear) and /save render natively (no fallback)."""
    from textual.widgets import Input, Static
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSSteer(_SS):
        steering_instructions = None

    ss = _SSSteer()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )

    async def submit(pilot, t):
        inp = app.query_one("#prompt", PromptInput)
        inp.value = t
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    async with app.run_test() as pilot:
        await submit(pilot, "/steer always use type hints")
        assert ss.steering_instructions and len(ss.steering_instructions) == 1
        await submit(pilot, "/steer clear")
        assert len(ss.steering_instructions) == 0
        await submit(pilot, "/save")  # no session_manager -> native notice
        txt = " ".join(str(w.render()) for w in app.query("#transcript .logline").results(Static))
        assert "isn't available" not in txt, txt


async def _drive_research_dream_native():
    """/research streams natively via execute_fn; /dream renders natively."""
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )

    async def submit(pilot, t):
        inp = app.query_one("#prompt", PromptInput)
        inp.value = t
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    from unittest.mock import Mock

    notifications = Mock(wraps=app.notify)
    app.notify = notifications
    async with app.run_test() as pilot:
        await submit(pilot, "/research quick how do async generators work")
        await submit(pilot, "/dream")
        # Toast notices are coalesced on a 0.5s timer; let the flush fire.
        await pilot.pause(delay=0.6)
        txt = " ".join(call.args[0] for call in notifications.call_args_list)
        assert "isn't available" not in txt, txt
        # research header surfaced natively
        assert "Research" in txt, txt


def test_tui_research_dream_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_research_dream_native())


async def _drive_images_native():
    """/images list/remove/clear render natively against a fake tracker."""
    from textual.widgets import Input, Static
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _FakeTracker:
        def __init__(self):
            self._imgs = [
                {
                    "id": "image-1",
                    "format": "png",
                    "size_kb": 12.5,
                    "placeholder": "[image-1]",
                }
            ]

        @property
        def count(self):
            return len(self._imgs)

        def list_images(self):
            return list(self._imgs)

        def remove_image(self, image_id):
            before = len(self._imgs)
            self._imgs = [i for i in self._imgs if i["id"] != image_id]
            return len(self._imgs) < before

        def clear(self):
            self._imgs = []

    tracker = _FakeTracker()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=tracker,
        model_name="m",
        session_manager=None,
    )

    async def submit(pilot, t):
        inp = app.query_one("#prompt", PromptInput)
        inp.value = t
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    async with app.run_test() as pilot:
        await submit(pilot, "/images")
        await submit(pilot, "/images remove 1")
        assert tracker.count == 0
        await submit(pilot, "/images")  # now empty
        txt = " ".join(str(w.render()) for w in app.query("#transcript .logline").results(Static))
        assert "isn't available" not in txt, txt
        assert "image-1" in txt, txt


def test_tui_images_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_images_native())


async def _drive_menus_native():
    """/files, /hooks, /kill, /restore render natively (empty-state, no modal)."""
    from textual.widgets import Input, Static
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )

    async def submit(pilot, t):
        inp = app.query_one("#prompt", PromptInput)
        inp.value = t
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    from unittest.mock import patch

    with patch("novacode_cli.recovery.get_recovery_manager", return_value=None):
        async with app.run_test() as pilot:
            await submit(pilot, "/files")
            await submit(pilot, "/restore")  # no recovery manager -> native notice
            txt = " ".join(
                str(w.render()) for w in app.query("#transcript .logline").results(Static)
            )
            assert "isn't available" not in txt, txt
            assert "Session file operations" in txt, txt


def test_tui_menus_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_menus_native())


async def _drive_input_mode_styles():
    """The prompt input gets distinct CSS classes for bash vs plan mode."""
    from textual.widgets import Input
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SSPlanFlag(_SS):
        plan_mode_enabled = False

    ss = _SSPlanFlag()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )

    async with app.run_test() as pilot:
        prompt = app.query_one("#prompt", PromptInput)

        # Bash mode: typing "!" flips on bash-mode (not plan-mode).
        app._update_mode_badge("!ls -la")
        assert prompt.has_class("bash-mode"), "expected bash-mode class"
        assert not prompt.has_class("plan-mode")
        assert app._input_pulse_mode == "bash"

        # Plan mode (no bash): plan-mode class, calm pulse.
        ss.plan_mode_enabled = True
        app._update_mode_badge("")
        assert prompt.has_class("plan-mode"), "expected plan-mode class"
        assert not prompt.has_class("bash-mode")
        assert app._input_pulse_mode == "plan"

        # Plan + bash typed together: bash wins the input styling.
        app._update_mode_badge("!echo hi")
        assert prompt.has_class("bash-mode")
        assert not prompt.has_class("plan-mode")

        # Back to normal: both classes cleared, pulse stopped.
        ss.plan_mode_enabled = False
        app._update_mode_badge("")
        assert not prompt.has_class("bash-mode")
        assert not prompt.has_class("plan-mode")
        assert app._input_pulse_mode is None


def test_tui_input_mode_styles():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_input_mode_styles())


async def _drive_theme_native():
    """/theme lists themes (incl. registered tokyo-night) and switching applies."""
    import novacode_cli.config.nova_config as ncfg
    from textual.widgets import Button, Input, OptionList
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar, ThemeScreen
    from novacode_cli.ui.ui_elements import TokenTracker

    # Don't write the user's real config during the test.
    _orig_set = ncfg.NovaConfig.set
    ncfg.NovaConfig.set = lambda self, k, v: None
    try:
        app = NovaApp(
            agent=_FakeAgent(),
            assistant_id="nova-agent",
            session_state=_SS(),
            backend=None,
            token_tracker=TokenTracker(),
            image_tracker=None,
            model_name="m",
            session_manager=None,
        )
        async with app.run_test() as pilot:
            # Nova's palette is registered as a real theme.
            assert "tokyo-night" in app.available_themes

            inp = app.query_one("#prompt", PromptInput)
            inp.value = "/theme"
            inp.focus()
            await pilot.press("enter")
            # /theme pushes a modal via push_screen_wait, which blocks the
            # dispatch worker until dismissed — do NOT wait_for_complete here
            # (that would deadlock); just pump until the screen appears.
            for _ in range(10):
                await pilot.pause()
                if isinstance(app.screen, ThemeScreen):
                    break

            assert isinstance(app.screen, ThemeScreen), type(app.screen).__name__
            scr = app.screen
            assert "tokyo-night" in scr._theme_names
            assert len(scr._theme_names) > 1

            # Switch to a different theme and confirm it actually applies.
            current = app.theme
            target = next(n for n in scr._theme_names if n != current)
            ol = scr.query_one("#theme-list", OptionList)
            ol.highlighted = scr._theme_names.index(target)
            scr._do_apply()
            await pilot.pause()
            assert app.theme == target, app.theme

            # Dismiss the modal so the dispatch worker can finish.
            scr.query_one("#close", Button).press()
            await pilot.pause()
    finally:
        ncfg.NovaConfig.set = _orig_set


def test_tui_theme_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_theme_native())


async def _drive_notifications_native():
    """Notifications show a status badge and /notifications lists/dismisses them."""
    from textual.widgets import Input, Static
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.tui.icons import text_icon

    from novacode_cli.states.Session import SessionState
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    ss = SessionState()
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )

    async def submit(pilot, t):
        inp = app.query_one("#prompt", PromptInput)
        inp.value = t
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    async with app.run_test() as pilot:
        # Raising a notification surfaces the current icon and unread count.
        ss.add_notification("success", "Build done", "ok", "tests")
        app._refresh_status()
        await pilot.pause()
        badge = f"{text_icon('🔔')} 1"
        status_txt = await _wait_for_status(app, pilot, badge)
        assert badge in status_txt, status_txt

        # /notifications lists it natively.
        await submit(pilot, "/notifications")
        txt = " ".join(str(w.render()) for w in app.query("#transcript .logline").results(Static))
        assert "Build done" in txt, txt
        assert "isn't available" not in txt, txt

        # Dismissing clears the unread count (and the badge).
        nid = ss.notifications[0].id
        await submit(pilot, f"/notifications dismiss {nid}")
        assert ss.unread_notification_count() == 0
        app._refresh_status()
        await pilot.pause()
        cleared = await _wait_for_status(app, pilot, badge, present=False)
        assert badge not in cleared, cleared


def test_tui_notifications_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_notifications_native())


async def _drive_resume_replay():
    """Restored messages are replayed into the transcript on resume."""
    from langchain_core.messages import AIMessage, HumanMessage
    from textual.widgets import Static

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    msgs = [
        HumanMessage(content="hello there nova"),
        AIMessage(content="hi — how can I help?"),
    ]
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
        restored_messages=msgs,
    )
    from unittest.mock import Mock

    notifications = Mock(wraps=app.notify)
    app.notify = notifications
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        # Toast notices are coalesced on a 0.5s timer; let the flush fire.
        await pilot.pause(delay=0.6)
        # Both prior turns are replayed as ChatMessage cards (user + nova),
        from novacode_cli.tui.app import ChatMessage

        users = app.query("ChatMessage.user")
        novas = app.query("ChatMessage.nova")
        assert len(users) >= 1, f"no user message replayed ({len(users)})"
        assert len(novas) >= 1, f"no nova message replayed ({len(novas)})"
        # and a "resumed" notice records how many were restored.
        blob = " ".join(call.args[0] for call in notifications.call_args_list)
        assert "Resumed" in blob and "2" in blob, blob


def test_tui_resume_replay():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_resume_replay())


def test_tui_resume_pinned_skill_as_label():
    """A pinned instruction snapshot is context, not another user turn."""
    if not _HAS_TEXTUAL:
        return

    async def drive():
        from langchain_core.messages import AIMessage, HumanMessage
        from novacode_cli.skills.runtime import pinned_message
        from novacode_cli.tui.app import ChatMessage, NovaApp
        from novacode_cli.ui.ui_elements import TokenTracker

        snapshot = pinned_message(
            {"name": "review", "path": "/skills/review/SKILL.md", "description": "Review code"},
            "PRIVATE SKILL INSTRUCTIONS",
        )
        app = NovaApp(
            agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
            backend=None, token_tracker=TokenTracker(), image_tracker=None,
            model_name="m", session_manager=None,
            restored_messages=[HumanMessage("$review this code"), snapshot, AIMessage("Done")],
        )
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            cards = list(app.query(ChatMessage))
            assert len(app.query("ChatMessage.user")) == 1
            assert any("Pinned: review" in card.raw_text for card in cards)
            assert all("PRIVATE SKILL INSTRUCTIONS" not in card.raw_text for card in cards)

    asyncio.run(drive())


async def _drive_clear_resets_chat():
    """/clear starts a fresh chat: new thread_id, cleared seen-ids + transcript."""
    from textual.widgets import Input, Static
    from novacode_cli.tui.widgets import PromptInput

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    ss = _SS()
    ss.thread_id = "orig-thread"
    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )

    async def submit(pilot, t):
        inp = app.query_one("#prompt", PromptInput)
        inp.value = t
        inp.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()

    from unittest.mock import Mock

    notifications = Mock(wraps=app.notify)
    app.notify = notifications
    async with app.run_test() as pilot:
        await submit(pilot, "hello there")  # build some history
        app._seen.add("sentinel")
        await submit(pilot, "/clear")
        # New conversation thread + cleared per-chat tracking.
        assert ss.thread_id != "orig-thread", ss.thread_id
        assert "sentinel" not in app._seen
        # Toast notices are coalesced on a 0.5s timer; let the flush fire.
        await pilot.pause(delay=0.6)
        txt = " ".join(call.args[0] for call in notifications.call_args_list)
        assert "new chat" in txt.lower(), txt


def test_tui_clear_resets_chat():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_clear_resets_chat())


def test_tui_trace_log_plan_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_trace_log_plan_native())


def test_tui_steer_save_native():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_steer_save_native())


def test_tui_input_routing():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_routing())


def test_tui_passthrough_command_syncs_agent():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_passthrough_sync())


async def _drive_fragmented_paste():
    """A large paste split into several Paste events must reach the agent whole.

    Terminals deliver a big bracketed paste as multiple Paste events (split at
    arbitrary, mid-line byte boundaries). PromptInput must coalesce them into a
    single [paste #N] placeholder holding the WHOLE text, so that on Enter the
    agent receives the entire pasted block as ONE message — not 4 fragments.
    """
    from textual import events

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    # A multi-line block, then sliced into 4 fragments at mid-line boundaries.
    full_text = "\n".join(f"line {i} some content here" for i in range(120))
    n = len(full_text)
    cuts = [0, n // 4, n // 2, (3 * n) // 4, n]
    fragments = [full_text[a:b] for a, b in zip(cuts, cuts[1:])]
    assert len(fragments) == 4
    assert "".join(fragments) == full_text  # sanity: slicing is lossless

    dispatched: list[str] = []

    async with app.run_test() as pilot:
        inp = app.query_one("#prompt")
        inp.focus()
        # Capture exactly what would be sent to the agent.
        app._dispatch = lambda text: dispatched.append(text)  # noqa: SLF001

        # Deliver the paste as 4 separate Paste events (the fragmentation bug).
        for frag in fragments:
            inp.post_message(events.Paste(frag))
            await pilot.pause()

        # The input must show ONE placeholder, not four.
        assert inp.value.count("[paste #") == 1, inp.value
        # That one placeholder must hold the COMPLETE pasted text. Peek
        # non-destructively (resolve_paste_placeholders consumes the entry).
        assert app.paste_tracker.get_paste("paste-1") == full_text

        # Hitting Enter sends the whole thing to the agent in a single dispatch.
        await pilot.press("enter")
        await pilot.pause()

    assert dispatched == [full_text], (
        len(dispatched),
        [len(d) for d in dispatched],
    )


def test_tui_fragmented_paste_one_message():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_fragmented_paste())


async def _drive_copy_response():
    """Agent responses can be copied: via /copy, /copy all, and click-to-copy."""
    from rich.markdown import Markdown
    from rich.text import Text

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    copied: list[str] = []

    async with app.run_test() as pilot:
        app.copy_to_clipboard = lambda s: copied.append(s)  # noqa: SLF001

        await app._add_message(Text("You"), "user", Markdown("what is 2+2?"))
        await app._add_message(Text("Nova"), "nova", Markdown("It is **4**."))
        await app._add_message(Text("You"), "user", Markdown("and 3+3?"))
        nova2 = await app._add_message(Text("Nova"), "nova", Markdown("That is `6`."))
        await pilot.pause()

        # raw_text is captured verbatim from the markdown source.
        assert nova2.raw_text == "That is `6`."

        # /copy → the LAST agent response only.
        await app._run_copy("/copy")
        assert copied[-1] == "That is `6`.", copied

        # /copy all → the whole conversation, both turns, labeled.
        await app._run_copy("/copy all")
        whole = copied[-1]
        assert "It is **4**." in whole and "That is `6`." in whole
        assert "what is 2+2?" in whole and "## You" in whole and "## Nova" in whole

        # Click-to-copy: clicking a message copies that message's text.
        class _Click:
            def stop(self):
                pass

        nova2.on_click(_Click())
        assert copied[-1] == "That is `6`.", copied


def test_tui_copy_response():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_copy_response())


async def _drive_message_text_selection():
    """A committed (Markdown) message body must be text-selectable.

    Regression: ``Widget.get_selection`` only handles a ``Text``/``Content``
    visual. A ``Static`` holding a Rich ``Markdown`` renderable produces a
    ``RichVisual``, so selection returned nothing and drag-selecting a message
    copied an empty string. ``SelectableStatic`` falls back to the rendered
    strips, so both whole-widget and partial selections work.
    """
    from rich.markdown import Markdown
    from rich.text import Text
    from textual.selection import SELECT_ALL, Offset, Selection

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.tui.widgets import SelectableStatic
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    async with app.run_test() as pilot:
        user = await app._add_message(Text("You"), "user", Markdown("What does **this** do?"))
        nova = await app._add_message(Text("Nova"), "nova", Markdown("It renders `markdown`."))
        await pilot.pause()

        # The body must be the selectable subclass, not a plain Static.
        for msg in (user, nova):
            body = msg.query_one(".body")
            assert isinstance(body, SelectableStatic), type(body)

        # Whole-widget selection returns the rendered text (no trailing padding).
        user_body = user.query_one(".body")
        app.screen.selections = {user_body: SELECT_ALL}
        assert app.screen.get_selected_text() == "What does this do?"

        # A partial selection maps to the right characters.
        app.screen.selections = {user_body: Selection(Offset(0, 0), Offset(9, 0))}
        assert app.screen.get_selected_text() == "What does"

        # A plain-Text body (the streaming case) still works.
        nova.update_body(Text("streaming plain text"))
        await pilot.pause()
        nova_body = nova.query_one(".body")
        app.screen.selections = {nova_body: SELECT_ALL}
        assert app.screen.get_selected_text() == "streaming plain text"


def test_tui_message_text_selection():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_message_text_selection())


async def _drive_plan_shares_conversation():
    """Plan mode must reuse the core agent's checkpointer + store + thread.

    That shared checkpointer (keyed by the same thread_id the TUI streams under)
    is what lets the plan agent SEE the prior conversation with the core agent
    and continue planning from it.
    """
    import novacode_cli.agents.plan_agent as plan_pkg

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    captured: dict = {}

    def _fake_factory(**kwargs):
        captured.update(kwargs)
        return ("PLAN_AGENT", "PLAN_BACKEND")

    sentinel_ckpt = object()
    sentinel_store = object()

    ss = _SS()
    ss._model = object()  # truthy model so plan mode proceeds
    ss._assistant_id = "nova-agent"
    ss._checkpointer = sentinel_ckpt
    ss._store = sentinel_store

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=ss,
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )

    orig = plan_pkg.create_plan_agent_with_config
    plan_pkg.create_plan_agent_with_config = _fake_factory
    try:
        async with app.run_test() as pilot:
            ok = await app._enable_plan_mode()
            await pilot.pause()
    finally:
        plan_pkg.create_plan_agent_with_config = orig

    assert ok is True, "plan mode should enable with a model present"
    # The core agent's checkpointer + store are handed to the plan agent — same
    # objects, so the same thread_id resolves to the same conversation history.
    assert captured.get("checkpointer") is sentinel_ckpt, captured
    assert captured.get("store") is sentinel_store, captured
    assert ss.plan_agent == "PLAN_AGENT"


def test_tui_plan_shares_conversation():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_plan_shares_conversation())


async def _drive_plugin_command_dispatch():
    """A plugin-contributed slash command is dispatched in the TUI."""
    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    seen: list[str] = []

    async def weather_handler(args: str) -> str:
        seen.append(args)
        return f"weather: {args}"

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._plugin_commands = {"weather": weather_handler}  # noqa: SLF001

        # Known plugin command → handled (returns True), handler gets the args.
        handled = await app._run_plugin_command("/weather Tokyo")
        assert handled is True
        assert seen == ["Tokyo"]

        # Unknown command → not handled (falls through to skill/unavailable).
        assert await app._run_plugin_command("/nope") is False


def test_tui_plugin_command_dispatch():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_plugin_command_dispatch())


async def _drive_plugins_screen():
    """The native /plugins screen lists plugins and toggles enable/disable."""
    import novacode_cli.plugins.loader as loader
    from novacode_cli.tui.app import NovaApp, NovaStatusBar, PluginsScreen
    from novacode_cli.ui.ui_elements import TokenTracker

    state: set[str] = set()
    fake = [
        (
            "demo-plugin",
            {
                "description": "demo",
                "middleware": [1],
                "tools": [1, 2],
                "commands": [1],
            },
        ),
    ]
    orig = (
        loader.discover_plugins,
        loader.list_enabled_plugins,
        loader.enable_plugin,
        loader.disable_plugin,
    )
    loader.discover_plugins = lambda: fake
    loader.list_enabled_plugins = lambda: list(state)
    loader.enable_plugin = lambda n: state.add(n) or True
    loader.disable_plugin = lambda n: state.discard(n) or True

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    try:
        async with app.run_test() as pilot:
            screen = PluginsScreen()
            await app.push_screen(screen)
            await pilot.pause()

            ol = screen.query_one("#plugins")
            assert ol.option_count == 1, ol.option_count

            # Toggle on, then off.
            screen._toggle(0)
            assert "demo-plugin" in state
            await pilot.pause()
            screen._toggle(0)
            assert "demo-plugin" not in state
    finally:
        (
            loader.discover_plugins,
            loader.list_enabled_plugins,
            loader.enable_plugin,
            loader.disable_plugin,
        ) = orig


def test_tui_plugins_screen():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_plugins_screen())


async def _drive_chatmessage_pending_body():
    """A first stream chunk can call update_body before compose mounts `.body`.

    Regression for: NoMatches: No nodes match '.body' on ChatMessage. The
    renderable must be stashed and applied once mounted, never crash.
    """
    from rich.text import Text as RText
    from textual.app import App, ComposeResult
    from textual.containers import VerticalScroll
    from textual.widgets import Static

    from novacode_cli.tui.app import ChatMessage

    class _App(App):
        def compose(self) -> ComposeResult:
            yield VerticalScroll(id="box")

    app = _App()
    async with app.run_test() as pilot:
        msg = ChatMessage(RText("hdr"), "nova")
        # Called BEFORE mount: must stash (not raise) and keep raw_text in sync.
        msg.update_body(RText("hello world"))
        assert msg.raw_text == "hello world"
        await app.query_one("#box").mount(msg)
        await pilot.pause()
        body = msg.query_one(".body", Static)
        assert "hello world" in str(body.render())


def test_tui_chatmessage_pending_body():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_chatmessage_pending_body())


async def test_tui_subagent_tool_bursts_keep_one_plain_status_line():
    from novacode_cli import ui_events as ev
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
                  backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="m")
    async with app.run_test(size=(100, 30)):
        await app._render(ev.SubagentActivity("dispatched", subagent_type="researcher", call_id="a"))
        widget = app._inline_subagents["a"]
        for i in range(150):
            await app._render(ev.SubagentActivity("tool_start", call_id="a", message=f"grep {i}"))
            await app._render(ev.SubagentActivity("tool_result", call_id="a", message="done"))
        assert len(app.query(".subagent-inline")) == 1
        assert "running" in str(widget.render())
        assert not app.query("#subagent-log")
        assert not app.query("#subagent-list")
        await app._render(ev.SubagentActivity("completed", subagent_type="researcher", call_id="a"))
        assert "completed" in str(widget.render())
        assert not app._subagent_widgets


def test_tui_bg_agent_card_explains_progress():  # noqa: PLR0915 — one block per event type
    """The Ctrl+B background card must explain what is happening, not just name tools.

    Regression: the card used to write only ``e.name`` for a ToolCall, so a
    detached run showed a bare list of tool names with no arguments, no reasoning,
    no results and no live status. ``_render_bg_event`` is a pure function, so it
    is asserted directly (no OutputLog deferred-write timing to race).
    """
    if not _HAS_TEXTUAL:
        return
    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import _render_bg_event

    body: list[str] = []
    phases: list[str] = []
    pending: dict[str, str] = {}
    write = body.append
    set_phase = phases.append

    def summary(rec: object) -> str:
        return f"{getattr(rec, 'path', '?')} +1/-0"

    # A tool call is BUFFERED, not written: it must render together with its
    # result on one line, so nothing appears until the result arrives.
    _render_bg_event(
        ev.ToolCall(
            name="read_file",
            display_str="read_file(/src/config.py)",
            icon="→",
            call_id="c1",
        ),
        write,
        set_phase,
        summary,
        pending,
    )
    assert body == [], f"call should be buffered, not written: {body}"
    assert "c1" in pending, pending
    assert phases[-1] == "running read_file…", phases

    # Reasoning must be surfaced (dimmed), so the run does not look stalled.
    # It also flushes the buffered call (which never got a result).
    _render_bg_event(
        ev.ReasoningDelta("I should check the config first."),
        write,
        set_phase,
        summary,
        pending,
    )
    assert any("check the config" in line for line in body), body
    assert any("read_file(/src/config.py)" in line for line in body), body
    assert pending == {}, pending
    assert phases[-1] == "thinking", phases
    # The flushed call comes first, then a blank line, then the reasoning trace.
    assert body[0] == "[cyan]→ read_file(/src/config.py)[/cyan]", body
    assert body[1] == "", f"reasoning should be preceded by a blank line: {body}"

    # A call + its result render on ONE line, with the arguments AND the result.
    body.clear()
    _render_bg_event(
        ev.ToolCall(
            name="read_file",
            display_str="read_file(/src/a.ts)",
            icon="→",
            call_id="c2",
        ),
        write,
        set_phase,
        summary,
        pending,
    )
    _render_bg_event(
        ev.ToolResult(preview="Read 42 lines", is_error=False, call_id="c2"),
        write,
        set_phase,
        summary,
        pending,
    )
    assert len(body) == 1, f"call+result must be one line, got {body}"
    assert "read_file(/src/a.ts)" in body[0], body
    assert "Read 42 lines" in body[0], body
    # A theme-coloured bullet, not the ✓ this used to emit (see _render_bg_event).
    assert "●" in body[0], body

    # An error result is marked as an error, still on one line.
    body.clear()
    _render_bg_event(
        ev.ToolCall(name="shell", display_str="shell(pytest)", icon="$", call_id="c3"),
        write,
        set_phase,
        summary,
        pending,
    )
    _render_bg_event(
        ev.ToolResult(preview="3 failed", is_error=True, call_id="c3"),
        write,
        set_phase,
        summary,
        pending,
    )
    assert len(body) == 1, body
    assert "shell(pytest)" in body[0], body
    assert "3 failed" in body[0], body
    assert "✖" in body[0], body

    # A FileOp result also joins its call on one line.
    body.clear()

    class _Rec:
        path = "/src/config.py"
        status = "ok"
        error = None

    _render_bg_event(
        ev.ToolCall(
            name="edit_file",
            display_str="edit_file(/src/config.py)",
            icon="✎",
            call_id="c4",
        ),
        write,
        set_phase,
        summary,
        pending,
    )
    _render_bg_event(ev.FileOp(record=_Rec(), call_id="c4"), write, set_phase, summary, pending)
    assert len(body) == 1, body
    assert "edit_file(/src/config.py)" in body[0], body
    assert "/src/config.py" in body[0], body

    # Subagent dispatches are surfaced too.
    _render_bg_event(
        ev.SubagentActivity(kind="dispatched", subagent_type="code-explorer"),
        write,
        set_phase,
        summary,
        pending,
    )
    assert any("code-explorer" in line for line in body), body

    # StatusUpdate drives the live phase line.
    _render_bg_event(ev.StatusUpdate("planning…"), write, set_phase, summary, pending)
    assert phases[-1] == "planning…", phases

    # Markup in tool output must be escaped, not interpreted.
    body.clear()
    _render_bg_event(
        ev.ToolCall(
            name="shell",
            display_str="shell(echo [bold]hi[/bold])",
            icon="$",
            call_id="c5",
        ),
        write,
        set_phase,
        summary,
        pending,
    )
    _render_bg_event(ev.ToolResult(preview="ok", call_id="c5"), write, set_phase, summary, pending)
    assert any("\\[bold]" in line for line in body), body

    # A `task` dispatch carries "[Agent Label] ..." in display_str. Rich treats
    # "[Code Explorer]" as an invalid tag (spaces are not allowed in tag names)
    # and renders it literally, so the label survives. Assert it is present.
    body.clear()
    _render_bg_event(
        ev.ToolCall(
            name="task",
            display_str="[Code Explorer] Find all refs",
            icon="🔧",
            call_id="c6",
        ),
        write,
        set_phase,
        summary,
        pending,
    )
    _render_bg_event(
        ev.ToolResult(preview="✓ 12.3s", call_id="c6"), write, set_phase, summary, pending
    )
    assert len(body) == 1, body
    assert "[Code Explorer] Find all refs" in body[0], body


def test_tui_bg_agent_card_prose():
    """The bg card's prose must not duplicate, must be escaped, and must be spaced.

    Regression: ``TextDelta`` wrote a live preview that the committed
    ``AssistantMessage`` then wrote AGAIN (OutputLog is append-only, so the preview
    cannot be replaced), and the committed text was written unescaped, so
    ``[brackets]`` in prose were interpreted as Rich markup.
    """
    if not _HAS_TEXTUAL:
        return
    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import _render_bg_event

    body: list[str] = []
    phases: list[str] = []
    pending: dict[str, str] = {}
    write = body.append
    set_phase = phases.append

    def summary(_rec: object) -> str:
        return "x"

    # The live TextDelta preview must NOT be written: the committed
    # AssistantMessage carries the same text, so writing both duplicates it.
    _render_bg_event(ev.TextDelta("I found "), write, set_phase, summary, pending)
    _render_bg_event(ev.TextDelta("three issues."), write, set_phase, summary, pending)
    assert body == [], f"TextDelta must not be written: {body}"
    assert phases[-1] == "responding", phases

    # The committed message is written once, escaped, preceded by a blank line.
    _render_bg_event(
        ev.AssistantMessage(
            text="I found three issues.\n\nSee [the docs](http://x).",
            agent_name="Nova",
            agent_color="cyan",
        ),
        write,
        set_phase,
        summary,
        pending,
    )
    joined = "\n".join(body)
    assert joined.count("I found three issues.") == 1, f"prose duplicated: {body}"
    assert body[0] == "", f"prose should be preceded by a blank line: {body}"
    # Brackets in prose are escaped, not interpreted as markup.
    assert "\\[the docs]" in joined, body


async def _drive_bg_agent_card_sizes_to_content() -> None:
    """The Ctrl+B agent card must size to its content, not reserve 30vh.

    Regression: the card reused ``.bgshell-log`` (``height: 30vh``) and its
    Collapsible body defaulted to ``1fr``, so a 5-line run occupied the whole
    transcript. The card now uses ``.bgagent-log`` (auto height, capped) and the
    body is pinned to ``auto``.
    """
    from novacode_cli.tui.widgets import OutputLog

    import novacode_cli.agent_stream as astream
    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    async def _measure(n_tools: int) -> tuple[int, int]:
        app = NovaApp(
            agent=_FakeAgent(),
            assistant_id="nova-agent",
            session_state=_SS(),
            backend=None,
            token_tracker=TokenTracker(),
            image_tracker=None,
            model_name="m",
        )
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            events = []
            for i in range(n_tools):
                events.append(
                    ev.ToolCall(
                        name="read_file",
                        display_str=f"read_file(/src/f{i}.py)",
                        icon="→",
                        call_id=f"c{i}",
                    )
                )
                events.append(ev.ToolResult(preview=f"Read {i} lines", call_id=f"c{i}"))
            gate = asyncio.Event()

            async def fake_stream(*_a: object, **_k: object):  # noqa: ANN202 — async generator
                for e in events:
                    yield e
                await gate.wait()

            orig = astream.run_agent_stream
            astream.run_agent_stream = fake_stream
            task = app._bg_agent_worker("do a thing", 1)
            try:
                # Poll until the card has mounted AND laid out with the expected
                # number of lines. A fixed number of pauses races the layout under
                # a full-suite run (pilot.pause() alone was measured at 46-69 ms
                # under load), which made this flaky.
                expected = n_tools  # Calls and results share one progress line.
                deadline = asyncio.get_running_loop().time() + 20.0
                card = None
                log_widget = None
                while asyncio.get_running_loop().time() < deadline:
                    await pilot.pause()
                    cards = list(app.query(".bgagent-card"))
                    if not cards:
                        await asyncio.sleep(0.01)
                        continue
                    card = cards[0]
                    log_widget = card.query_one(OutputLog)
                    if len(log_widget.lines) >= expected and log_widget.size.height > 0:
                        break
                    await asyncio.sleep(0.01)
                assert card is not None, "card never mounted"
                assert log_widget is not None, "log never mounted"
                return card.size.height, log_widget.size.height
            finally:
                gate.set()
                await task.wait()
                astream.run_agent_stream = orig

    short_card, short_log = await _measure(2)
    tall_card, tall_log = await _measure(20)

    # A short run must NOT reserve the old 30vh (~12 rows at this size).
    assert short_card < 12, f"short run card too tall: {short_card}"
    # The log grows with content, up to the 14-row cap.
    assert short_log < tall_log, (short_log, tall_log)
    assert tall_log <= 14, f"log exceeded its cap: {tall_log}"
    # The card tracks the log (body is auto, not 1fr).
    assert tall_card < 20, f"card stretched to the transcript: {tall_card}"


def test_tui_bg_agent_card_sizes_to_content():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_bg_agent_card_sizes_to_content())


async def _drive_bg_agent_reports_back() -> None:
    """A finished Ctrl+B agent run must report its result to the main agent.

    Regression: the background worker only updated its own card. The main agent
    was never told what the run concluded, so the user had to relay it by hand.
    The worker now queues a note (drained into the agent's next turn) carrying the
    run's final answer.
    """
    import novacode_cli.agent_stream as astream
    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        events = [
            ev.ToolCall(
                name="read_file",
                display_str="read_file(/src/a.ts)",
                icon="→",
                call_id="c1",
            ),
            ev.ToolResult(preview="Read 60 lines", call_id="c1"),
            ev.AssistantMessage(
                text="Found 3 vulnerabilities in the auth flow.",
                agent_name="Nova",
                agent_color="cyan",
            ),
            ev.Done(),
        ]

        async def fake_stream(*_a: object, **_k: object):  # noqa: ANN202 — async generator
            for e in events:
                yield e

        orig = astream.run_agent_stream
        astream.run_agent_stream = fake_stream
        try:
            await app._bg_agent_worker("Test for vulnerabilities", 1).wait()
        finally:
            astream.run_agent_stream = orig
        await pilot.pause()

        # The note must exist and carry the run's final answer.
        assert app._pending_job_notes, "no report-back note was queued"
        note = app._pending_job_notes[-1]
        assert "bg[1]" in note, note
        assert "Test for vulnerabilities" in note, note
        assert "Found 3 vulnerabilities" in note, note

        # The card is collapsed on completion (its body is not readable then), so
        # the one-line call+result format is asserted in the pure-function test
        # above rather than here.
        card = next(iter(app.query(".bgagent-card")))
        assert card.collapsed is True, "finished card should collapse"


def test_tui_bg_agent_reports_back():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_bg_agent_reports_back())


async def _drive_compact_card(summary_text: str) -> None:
    """A compaction renders as a collapsed one-line card, not an inline dump.

    Regression: the result was written straight into the transcript as a
    multi-line block (stats + up to 400 chars of summary), which buried the
    conversation under housekeeping text. It is now a Collapsible that is
    collapsed by default, with the stats in the title and the summary in the
    body.
    """
    from textual.containers import Vertical
    from textual.widgets import Static

    from novacode_cli import compaction
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.widgets import CachedMarkdown
    from novacode_cli.ui.ui_elements import TokenTracker

    class _Result:
        success = True
        messages_before = 787
        messages_after = 72
        tokens_saved = 79612
        learnings = "a summary"
        summary = summary_text
        error = ""

    async def fake_compact(**_kw: object) -> _Result:
        return _Result()

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    app.session_state._model = object()  # The compaction stub never invokes a model.
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        orig = compaction.compact_conversation
        compaction.compact_conversation = fake_compact
        try:
            await app._run_compact("")
        finally:
            compaction.compact_conversation = orig
        await pilot.pause()

        card = next(iter(app.query(".compact-card")))
        assert card.collapsed is True, "compaction card should start collapsed"

        # The title carries the headline stats, so the collapsed line is useful.
        title = str(card.title)
        assert "Conversation compacted" in title, title
        assert "787" in title, title
        assert "72" in title, title
        assert "79,612" in title, title

        # The body holds the detail, and the summary is not truncated away.
        body = card.query_one(".compact-body", Vertical)
        details = list(body.query(Static))
        text = str(details[0].content)
        assert "tokens saved" in text, text
        assert "summary preserved to memory" in text, text
        assert len(details) == (2 if summary_text else 1)
        if summary_text:
            assert isinstance(details[1].content, CachedMarkdown)
            assert details[1].content.markup == summary_text
        card.collapsed = False
        await pilot.pause()
        assert details[0].region.height > 0


@pytest.mark.parametrize(
    "summary_text",
    [
        "",
        "## Summary\n\n- Keep `auth.py` intact.\n\n"
        + "detail " * 100
        + "\n\n```python\nprint('done')\n```",
    ],
    ids=["empty", "markdown"],
)
def test_tui_compact_card(summary_text: str):
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_compact_card(summary_text))


async def _drive_ralph_inline(monkeypatch, control):
    from textual.widgets import Button, Static

    from novacode_cli.commands import ralph_events as rev
    from novacode_cli.commands import ralph_handler as rh
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.ralph import RalphProgress
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    started = asyncio.Event()

    async def run(*args, on_event, **kwargs):
        on_event(rev.RalphStarted("test task", 5))
        on_event(rev.IterationStarted(1, 5))
        started.set()
        try:
            while not getattr(app.session_state, "_ralph_checkpoint_requested", False):
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            assert app.session_state._ralph_stop_requested
            on_event(rev.RalphFinished(0, 0, 0, "stopped", "Stopped by user"))
        else:
            on_event(rev.RalphFinished(1, 0, 1, "checkpoint", "Paused after saving a checkpoint"))

    monkeypatch.setattr(rh, "handle_ralph_command", run)
    async with app.run_test() as pilot:
        original = app.screen
        worker = app._dispatch("/ralph test task --iterations 5")
        await asyncio.wait_for(started.wait(), 5)
        await pilot.pause()
        assert app.screen is original
        assert app.query_one("#prompt").is_on_screen
        card = app.query_one(RalphProgress)
        assert "Iteration 1/5" in str(card.query_one("#ralph-progress", Static).content)
        button = card.query_one(f"#ralph-{control}", Button)
        button.scroll_visible(immediate=True)
        await pilot.pause()
        assert await pilot.click(button)
        await asyncio.wait_for(worker.wait(), 5)
        await pilot.pause()
        detail = "Paused after saving a checkpoint" if control == "pause" else "Stopped by user"
        assert detail in str(card.query_one("#ralph-progress", Static).content)
        assert not card.query_one("#ralph-controls").display
        assert app.screen is original


@pytest.mark.parametrize("control", ["pause", "stop"])
def test_tui_ralph_inline(monkeypatch, control):
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_ralph_inline(monkeypatch, control))


def test_tui_wiki_screen():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_wiki_screen())


async def _drive_wiki_screen():
    from textual.widgets import Button, Input, Static, OptionList
    from novacode_cli.tui.widgets import PromptInput
    from novacode_cli.tui.app import NovaApp, WikiScreen
    from novacode_cli.ui.ui_elements import TokenTracker
    from novacode_cli.wiki.manager import WikiManager
    from novacode_cli.wiki.ingest import IngestEngine

    # Mock manager and engine
    old_init = WikiManager.__init__
    old_ensure = WikiManager.ensure_structure
    old_read_index = WikiManager.read_index
    old_read_page = WikiManager.read_page
    old_list_sources = IngestEngine.list_raw_sources
    old_resolve = IngestEngine.resolve_source

    import pathlib

    WikiManager.__init__ = lambda self, *args, **kwargs: setattr(self, "_root", pathlib.Path("."))
    WikiManager.ensure_structure = lambda self: None

    WikiManager.read_index = lambda self: {
        "LangGraph": {"path": "technologies/LangGraph.md", "summary": "LangGraph guide"}
    }
    WikiManager.read_page = lambda self, path: "Mock LangGraph content"
    IngestEngine.list_raw_sources = lambda self: ["Clippings/langgraph.md"]

    class FakePath:
        def read_text(self, encoding="utf-8"):
            return "Mock raw source content"

        def relative_to(self, root):
            class FakeRel:
                def as_posix(self):
                    return "Clippings/langgraph.md"

            return FakeRel()

    IngestEngine.resolve_source = lambda self, path: FakePath()

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
    )
    try:
        async with app.run_test() as pilot:
            # Open wiki screen
            inp = app.query_one("#prompt", PromptInput)
            inp.value = "/wiki "
            inp.focus()
            await pilot.pause()
            await pilot.press("enter")

            # Pushes a modal via push_screen_wait, which blocks dispatch worker.
            # Wait on the condition (a fixed pause count still lost the race
            # under full-suite load).
            await _wait_for_screen(app, pilot, WikiScreen)
            assert isinstance(app.screen, WikiScreen)

            # Check default tab: Synthesized Pages
            assert app.screen._active_tab == "pages"
            ol_pages = app.screen.query_one("#wiki-pages-list", OptionList)
            assert ol_pages.option_count == 1
            assert "LangGraph" in str(ol_pages.get_option_at_index(0).prompt)

            # Check preview content using Static.content
            preview = app.screen.query_one("#wiki-detail-preview", Static)
            content_str = str(preview.content)
            assert "Mock LangGraph content" in content_str

            # Switch tab
            tab_inbox = app.screen.query_one("#tab-inbox", Button)
            tab_inbox.press()
            await pilot.pause()

            assert app.screen._active_tab == "inbox"
            ol_inbox = app.screen.query_one("#wiki-inbox-list", OptionList)
            assert ol_inbox.option_count == 1

            # Ingest selected
            btn_ingest = app.screen.query_one("#ingest-btn", Button)
            btn_ingest.press()
            await pilot.pause()

            # Modal should close and trigger ingest command
            assert not isinstance(app.screen, WikiScreen)
    finally:
        WikiManager.__init__ = old_init
        WikiManager.ensure_structure = old_ensure
        WikiManager.read_index = old_read_index
        WikiManager.read_page = old_read_page
        IngestEngine.list_raw_sources = old_list_sources
        IngestEngine.resolve_source = old_resolve


if __name__ == "__main__":
    if _HAS_TEXTUAL:
        asyncio.run(_drive())
        asyncio.run(_drive_routing())
        asyncio.run(_drive_save_on_quit())
        asyncio.run(_drive_sessions_screen())
        asyncio.run(_drive_mcp_screen())
        asyncio.run(_drive_autocomplete())
        asyncio.run(_drive_agents_skills())
        asyncio.run(_drive_skill_agent_autocomplete())
        asyncio.run(_drive_remote_render())
        asyncio.run(_drive_live_render())
        asyncio.run(_drive_approval())
        asyncio.run(_drive_parallel_fileops())
        asyncio.run(_drive_diff_component())
        asyncio.run(_drive_remote_screen())
        asyncio.run(_drive_native_todos())
        asyncio.run(_drive_init_routes_native())
        asyncio.run(_drive_init_live_stream())
        asyncio.run(_drive_trace_log_plan_native())
        asyncio.run(_drive_native_diff_body())
        asyncio.run(_drive_native_bash())
        asyncio.run(_drive_steer_save_native())
        asyncio.run(_drive_research_dream_native())
        asyncio.run(_drive_images_native())
        asyncio.run(_drive_menus_native())
        asyncio.run(_drive_input_mode_styles())
        asyncio.run(_drive_theme_native())
        asyncio.run(_drive_notifications_native())
        asyncio.run(_drive_resume_replay())
        asyncio.run(_drive_clear_resets_chat())
        asyncio.run(_drive_markup_safe())
        asyncio.run(_drive_context_warning())
        asyncio.run(_drive_live_steering())
        asyncio.run(_drive_startup_info())
        asyncio.run(test_tui_subagent_tool_bursts_keep_one_plain_status_line())
        with pytest.MonkeyPatch.context() as ralph_patch:
            asyncio.run(_drive_ralph_inline(ralph_patch, "pause"))
        asyncio.run(_drive_wiki_screen())
        print(
            "TUI HEADLESS + ROUTING + SAVE + SESSIONS + MCP + AUTOCOMPLETE + "
            "AGENTS/SKILLS + SKILL/@ + REMOTE + LIVE + APPROVAL + FILEOPS + DIFF + "
            "REMOTE-SCREEN + TODOS + INIT + INIT-STREAM + TRACE/LOG/PLAN + "
            "NATIVE-DIFF + BASH + RESEARCH/DREAM + IMAGES + MENUS + MODE-STYLES + "
            "THEME + NOTIFICATIONS + RESUME-REPLAY + CLEAR + MARKUP-SAFE + CONTEXT + "
            "LIVE-STEER + SUBAGENT-PREVIEW + RALPH + WIKI OK"
        )
    else:
        print("textual not installed — skipped")


async def _drive_ctx_survives_a_resume():
    """Resuming re-measures the restored context instead of showing 0%.

    ``/resume`` resets the token tracker (correct: no API call has been made on
    the new thread) and then seeds it with the continuation history. Without a
    re-measure the ctx readout sat at the empty-window baseline until the next
    turn finished, so a resumed session looked empty when it was not.
    """
    from langchain_core.messages import AIMessage, HumanMessage

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    class _SeededAgent(_FakeAgent):
        async def aget_state(self, config):  # noqa: ANN001, ANN202
            return _StateVal(
                [HumanMessage(content="x" * 40_000), AIMessage(content="y" * 40_000)]
            )

    tracker = TokenTracker()
    tracker.set_model("claude-opus-5")
    session_state = _SS()
    session_state._tools = [
        {
            "name": "search_workspace",
            "description": "Search files and folders in the current workspace.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
    ]
    app = NovaApp(
        agent=_SeededAgent(),
        assistant_id="nova-agent",
        session_state=session_state,
        backend=None,
        token_tracker=tracker,
        image_tracker=None,
        model_name="claude-opus-5",
        session_manager=None,
    )
    tracker.reset()  # what /resume does before seeding the new thread
    assert tracker.get_breakdown().total_tokens == 0, "the reset the user sees"

    await app._update_context_breakdown()

    bd = tracker.get_breakdown()
    assert bd.total_tokens > 15_000, bd.total_tokens
    assert bd.usage_percentage > 0
    assert bd.tool_definitions_tokens > 0, "TUI context breakdown omitted session tool schemas"


def test_tui_ctx_survives_a_resume():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_ctx_survives_a_resume())


@pytest.mark.asyncio
async def test_ctx_gauge_follows_a_context_update_while_idle():
    """The gauge showed the startup figure until something else repainted the bar."""
    from types import SimpleNamespace

    from langchain_core.messages import HumanMessage
    from textual.widgets import Static

    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    class Agent(_FakeAgent):
        messages: list = []

        async def aget_state(self, config):  # noqa: ANN001, ANN202
            return SimpleNamespace(values={"messages": self.messages})

    tracker = TokenTracker()
    tracker.set_model("claude-opus-5")
    agent = Agent()
    app = NovaApp(agent=agent, assistant_id="nova-agent", session_state=_SS(),
                  backend=None, token_tracker=tracker, image_tracker=None,
                  model_name="claude-opus-5")
    async with app.run_test() as pilot:
        await pilot.pause()
        agent.messages = [HumanMessage(content="x" * 200_000)]
        await app._update_context_breakdown()
        pct = tracker.get_breakdown().usage_percentage
        assert pct >= 1
        assert f"{pct:.0f}%" in str(app.query_one("#prompt-hint-bar", Static).render())


@pytest.mark.asyncio
async def test_context_screen_refreshes_categories_model_and_usage(monkeypatch):
    # The models' own windows are what is compared here, not the default budget.
    monkeypatch.setattr("novacode_cli.context._analysis.DEFAULT_CONTEXT_BUDGET_TOKENS", 0)
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from textual.widgets import Static
    from novacode_cli.config.nova_config import NovaConfig
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.screens import ContextScreen
    from novacode_cli.ui.ui_elements import TokenTracker

    cfg = NovaConfig()
    cfg.set_router_routes([{
        "id": "coding", "provider": "openai", "model": "gpt-4", "criteria": "Code",
    }])
    cfg.set_router_enabled(True)

    class Agent(_FakeAgent):
        values = {"messages": [HumanMessage("Read a file")], "model_route": "coding"}

        async def aget_state(self, config):
            from types import SimpleNamespace
            return SimpleNamespace(values=self.values)

    tracker = TokenTracker()
    tracker.set_model("claude-opus-5")
    tracker.set_baseline(400)
    agent = Agent()
    state = _SS()
    state._tools = [{"name": "read_file", "description": "Read files", "parameters": {"type": "object"}}]
    app = NovaApp(agent=agent, assistant_id="nova-agent", session_state=state,
                  backend=None, token_tracker=tracker, image_tracker=None, model_name="claude-opus-5")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._run_context()
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ContextScreen)
        bd = tracker.get_breakdown()
        assert bd.system_prompt_tokens == 400
        assert bd.tool_definitions_tokens > 0
        assert bd.total_tokens == bd.baseline_tokens + bd.conversation_tokens
        assert bd.context_window_size == 128000  # routed GPT-4, not base Claude's 200K
        assert "gpt-4" in str(screen.query_one("#context-hero", Static).content)
        assert f"{bd.total_tokens:,} tokens" in app._token_text().plain

        agent.values["messages"] += [
            AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "t"}]),
            ToolMessage("result " * 500, tool_call_id="t"),
        ]
        tracker.add(2000, 150, session_tokens=3100, cache_read_tokens=300)
        await app._update_context_breakdown()
        await pilot.pause(1.1)  # exercise the dashboard's actual refresh timer
        hero = str(screen.query_one("#context-hero", Static).content)
        details = str(screen.query_one("#context-breakdown", Static).content)
        metrics = str(screen.query_one("#context-metrics", Static).content)
        assert "2,000" in hero and "Provider-reported" in hero
        assert "Tool results" in details and "Tool definitions" in details
        assert "3,100 tokens" in metrics and "1 tool calls" in metrics and "300 read" in metrics

        tracker.reset()
        agent.values["messages"] = []
        await app._update_context_breakdown()
        screen.refresh_data()
        bd = tracker.get_breakdown()
        assert bd.user_message_count == 0 and bd.tool_result_tokens == 0
        assert bd.system_prompt_tokens == 400 and bd.tool_definitions_tokens > 0
        assert "Estimated" in str(screen.query_one("#context-hero", Static).content)
        assert tracker.session_total_tokens == 3100
        cfg.set_router_enabled(False)
        await app._update_context_breakdown()
        screen.refresh_data()
        assert tracker.model_name == "claude-opus-5"
        assert tracker.get_breakdown().context_window_size == 200000


@pytest.mark.asyncio
async def test_command_error_output_is_collapsed_and_can_be_expanded():
    from textual.widgets import Collapsible
    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.tui.widgets import OutputLog
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
                  backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="m")
    text = "pytest session starts\nERROR: file not found [abc]\nExit code: 1"
    async with app.run_test(size=(80, 24)) as pilot:
        await app._render(ev.ErrorOutput(text=text))
        await pilot.pause()
        card = app.query_one(".error-output", Collapsible)
        assert card.collapsed
        assert "Exit code: 1" in card.title and "3 lines" in card.title
        output = card.query_one(OutputLog)
        assert "ERROR: file not found [abc]" in "\n".join(line.text for line in output.lines)
        card.collapsed = False
        await pilot.pause()
        assert output.size.height > 0
        assert text == output._output_body.content.plain
        card.collapsed = True
        await pilot.pause()
        assert output.size.height == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_approve", [False, True])
async def test_remote_child_keeps_approval_preference(monkeypatch, auto_approve):
    from collections import deque
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
                  backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="m")
    app._active_pane = None
    proxy = SimpleNamespace(auto_approve=auto_approve)
    from novacode_cli.tui.session_pane import SessionPane
    pane = SessionPane(sid="child", title="child", scroll=None, kind="child", child=object(),
                       state={"session_state": proxy}, remote_turns=deque())

    async def send_prompt(sid, text, *, auto_approve=None, prompt_id=None):
        assert proxy.auto_approve is auto_approve
        assert auto_approve is proxy.auto_approve
        assert prompt_id
        return "turn-1"

    monkeypatch.setattr(app, "_supervisor", lambda: SimpleNamespace(send_prompt=send_prompt))
    monkeypatch.setattr(app, "_refresh_tabs", lambda: None)
    monkeypatch.setattr(app, "_remote_label", lambda pane: "")
    msg = SimpleNamespace(text="hello", user_name="alice", edit_fn=None, reply_fn=AsyncMock())
    await app._remote_child_turn(pane, msg)
    assert proxy.auto_approve is auto_approve
    await app._finish_remote_turn(pane)
    assert proxy.auto_approve is auto_approve


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["", "offline"])
async def test_update_without_a_release_says_so_and_downloads_nothing(monkeypatch, error):
    from unittest.mock import Mock
    from novacode_cli import updates
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    check = Mock(return_value=updates.UpdateStatus(False, "installed", "installed", error=error))
    prefetch = Mock()
    monkeypatch.setattr(updates, "check_for_update", check)
    monkeypatch.setattr(updates, "prefetch_update", prefetch)
    app = NovaApp(agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
                  backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="m")
    async with app.run_test(size=(60, 20)) as pilot:
        notify = Mock()
        monkeypatch.setattr(app, "notify", notify)
        await app._run_update_check("/update")
        await app.workers.wait_for_complete()
        await pilot.pause()
        said = " ".join(str(call.args[0]) for call in notify.call_args_list)
        assert ("Could not check" if error else "is the latest") in said
        prefetch.assert_not_called()
        assert check.call_count == 1


async def _drive_todo_dock_scrolls_long_lists() -> None:
    """The last wrapped item is reachable without covering the prompt."""
    from textual.containers import VerticalScroll

    import novacode_cli.ui_events as ev
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
        backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="m",
    )
    async with app.run_test(size=(80, 30)) as pilot:
        todos = [
            {
                "content": f"task {i}: " + "a long item that wraps across lines " * 3,
                "status": "pending",
            }
            for i in range(24)
        ]
        await app._render(ev.TodoUpdate(todos=todos, agent_name=None))
        await pilot.pause()
        scroll = app.query_one("#todo-scroll", VerticalScroll)
        assert scroll.max_scroll_y > 0
        assert scroll.show_vertical_scrollbar
        assert scroll.region.bottom <= app.query_one("#prompt-row").region.y

        scroll.focus()
        await pilot.press("end")
        await pilot.wait_for_scheduled_animations()
        await pilot.pause()
        assert scroll.scroll_y == scroll.max_scroll_y
        assert scroll.scroll_y > 0
        # Rendered content's bottom (the last todo) is now inside the viewport.
        assert app.query_one("#todo-dock").region.bottom <= scroll.content_region.bottom
        assert not app._todos_collapsed

        app.action_toggle_todos()
        await pilot.pause()
        assert scroll.size.height == 1
        assert scroll.scroll_y == 0
        app.action_toggle_todos()
        await pilot.pause()
        assert scroll.max_scroll_y > 0

        await app._render(ev.TodoUpdate(todos=[], agent_name=None))
        await pilot.pause()
        assert scroll.size.height == 0


def test_tui_todo_dock_scrolls_long_lists():
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_todo_dock_scrolls_long_lists())


def test_tui_update_notice_and_manual_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from novacode_cli import updates
    from novacode_cli.tui.app import NovaApp
    from novacode_cli.ui.ui_elements import TokenTracker

    check = Mock(return_value=updates.UpdateStatus(available=True, current="old", latest="new"))
    monkeypatch.setattr(updates, "check_for_update", check)

    async def drive() -> None:
        app = NovaApp(
            agent=_FakeAgent(), assistant_id="nova-agent", session_state=_SS(),
            backend=None, token_tracker=TokenTracker(), image_tracker=None, model_name="m",
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            check.assert_not_called()
            notify = Mock()
            monkeypatch.setattr(app, "notify", notify)
            monkeypatch.setattr(updates, "prefetch_update", lambda _status, **_kw: True)
            monkeypatch.setattr(updates, "release_details", lambda value: value)
            await app._run_update_check("/update")
            await app.workers.wait_for_complete()
            await pilot.pause()
            panel = app.query_one("#update-download")
            assert panel.display, "downloaded, then asks to restart"
            check.assert_called_once_with(force=True)
            assert app._notified_nova_update == "new"
            panel.query_one("#update-later").press()
            await pilot.pause()
            assert not panel.display
            notify.reset_mock()  # /update's own notices; next is the startup check
            monkeypatch.delenv("NOVA_DISABLE_UPDATE_CHECK")
            await app._check_nova_update()
            assert notify.call_count == 0, "the screen already showed this revision"
            check.return_value = updates.UpdateStatus(
                available=False, current="", latest="", error="offline"
            )
            await app._check_nova_update()
            assert notify.call_count == 0

    asyncio.run(drive())


def test_combine_toasts_joins_and_caps_lines():
    """The toast coalescer keeps the newest 3 lines, newest-wins, and summarizes
    the dropped OLDEST as a leading "+N more" — the newest must stay visible."""
    from novacode_cli.tui.app import _combine_toasts

    assert _combine_toasts(["a"]) == "a"
    assert _combine_toasts(["a", "b", "c"]) == "a\nb\nc"
    combined = _combine_toasts(["a", "b", "c", "d", "e"])
    assert combined == "+2 more\nc\nd\ne", combined
    assert combined.splitlines()[-1] == "e", "the newest message must be visible"


def test_toast_burst_coalesces_into_one():
    """A burst of _log notices mounts ONE combined toast, not one per message."""
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_toast_burst())


async def _drive_toast_burst():
    from unittest.mock import Mock

    from rich.text import Text

    from novacode_cli.tui.app import NovaApp, NovaStatusBar
    from novacode_cli.ui.ui_elements import TokenTracker

    app = NovaApp(
        agent=_FakeAgent(),
        assistant_id="nova-agent",
        session_state=_SS(),
        backend=None,
        token_tracker=TokenTracker(),
        image_tracker=None,
        model_name="m",
        session_manager=None,
    )
    notifications = Mock(wraps=app.notify)
    app.notify = notifications
    async with app.run_test() as pilot:
        for i in range(4):
            app._log(Text(f"Task completed: job {i} · t{i}"))
        await pilot.pause()
        assert notifications.call_count == 0, "notices queue for the 0.5s flush"
        await pilot.pause(delay=0.6)
        assert notifications.call_count == 1, notifications.call_args_list
        msg = notifications.call_args[0][0]
        assert "job 3" in msg, "the newest of the 4 queued messages must be visible"
        assert "+1 more" in msg, msg
        assert msg.splitlines()[-1].endswith("job 3 · t3"), msg


class _FakeStyles:
    """Mimics Textual styles.height: assignments read back as a Scalar."""

    def __init__(self, height):
        self._height = height
        self.writes = 0

    class _Scalar:
        def __init__(self, value):
            self.value = value

    @property
    def height(self):
        if isinstance(self._height, (int, float)):
            return _FakeStyles._Scalar(self._height)
        return self._height

    @height.setter
    def height(self, value):
        self.writes += 1
        self._height = value


def test_set_log_height_skips_noop_assignment():
    """_set_log_height compares the current height; equal values never assign."""
    from types import SimpleNamespace

    from novacode_cli.tui.app import NovaApp

    styles = _FakeStyles(None)
    widget = SimpleNamespace(styles=styles)
    NovaApp._set_log_height(widget, 6)
    assert styles.writes == 1
    NovaApp._set_log_height(widget, 6)
    assert styles.writes == 1, "same height must not re-assign (layout churn)"
    NovaApp._set_log_height(widget, 7)
    assert styles.writes == 2


def test_queue_pane_event_caps_buffer_length():
    """The hidden-pane buffer is hard-capped; the newest entry is never dropped."""
    from types import SimpleNamespace

    from novacode_cli import ui_events as ev
    from novacode_cli.tui import app as app_module

    pane = SimpleNamespace(buffer=[], unread=0)
    last = None
    for i in range(app_module._PANE_BUFFER_MAX + 60):
        # Alternate types so the coalescer can't collapse them into one slot.
        last = (
            ev.StatusUpdate(message=f"s{i}")
            if i % 2
            else ev.ContextMessage(message=f"c{i}")
        )
        app_module.NovaApp._queue_pane_event(pane, last)
    assert len(pane.buffer) == app_module._PANE_BUFFER_MAX
    assert pane.buffer[-1] is last


def test_output_log_tail_matches():
    """OutputLog.tail_matches detects when the final output is already painted."""
    if not _HAS_TEXTUAL:
        return
    asyncio.run(_drive_output_log_tail_matches())


async def _drive_output_log_tail_matches():
    from textual.app import App

    from novacode_cli.tui.widgets import OutputLog

    class _A(App):
        def compose(self):
            yield OutputLog()

    app = _A()
    async with app.run_test() as pilot:
        log = app.query_one(OutputLog)
        log.write("line1\nline2")
        await pilot.pause()
        assert log.tail_matches("line1\nline2") is True
        assert log.tail_matches("line2") is True  # ends with the tail
        assert log.tail_matches("line1\nline3") is False
        assert log.tail_matches("nope\nline1\nline2") is False
