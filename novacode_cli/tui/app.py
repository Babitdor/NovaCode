"""Textual chat application (Phase 1).

A scrollable transcript + input + status line. The agent runs in a Textual
worker that iterates :func:`novacode_cli.agent_stream.run_agent_stream` and
renders each :mod:`novacode_cli.ui_events` event. HITL interrupts are shown as
modal screens.

Existing ``rich`` renderers are reused by capturing their output to a ``Text``
(``_capture``), so the visual style matches the legacy UI without duplicating
rendering code.

Animations
----------
All animated effects (entrance slide/fade/zoom, pulsing borders, shimmer,
thinking dots) are defined in :mod:`novacode_cli.tui.animations` and called
from ``on_mount`` handlers via Python's ``animate()`` API.
"""

from __future__ import annotations
from novacode_cli.core import subagent_tasks
from novacode_cli.prompts import render_template
from novacode_cli.ui import status_phrases
from novacode_cli.tui.avatar import NovaAvatar
from novacode_cli.tui.icons import text_icon
from novacode_cli.tui.home_scene import (
    ANIMATED_HOME_STYLES,
    HOME_SCENE_FPS,
    HOME_MOTION_MIN_WIDTH,
    HOME_MOTION_MIN_HEIGHT,
    PORTRAIT_HOME_MIN_WIDTH,
    PORTRAIT_HOME_MIN_HEIGHT,
    HomeScene,
)
from novacode_cli.tui.update_notice import UpdateDownload
from novacode_cli.tui.voice_downloads import VoiceDownloads, VoiceModelProgress
from novacode_cli.tui.output_buffer import MAX_PENDING_CALLS, OutputTail
from novacode_cli.tui.prime_panel import PrimePanel
from novacode_cli.tui.oracle_panel import OraclePanel, OracleSettingsScreen

import asyncio
import contextlib
import logging
import json
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, cast
from novacode_cli.tui.palette import _mix, themed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Iterator, Sequence

    from textual.screen import Screen
    from textual.timer import Timer
    from textual.worker import Worker

    # Annotation-only: the clipboard image is passed straight to the tracker, so
    # the module is never imported at runtime on this path.
    from novacode_cli.audio.downloads import ModelDownload
    from novacode_cli.file_ops import FileOperationRecord
    from novacode_cli.image_utils import ImageData
    from novacode_cli.memory.dream_gates import GateReport
    from novacode_cli.remote.approvals import RemoteApprovalBroker
    from novacode_cli.remote.bridge import RemoteMessage
    from novacode_cli.session.history_tree import HistoryTree
    from novacode_cli.sessions.supervisor import SessionSupervisor
    from novacode_cli.states.Session import SessionState

    # Also annotation-only: the palette module is imported lazily at call sites
    # (see _active_palette), so this adds no module-scope import cost.
    from novacode_cli.tui.palette import FooterPalette
    from novacode_cli.tui.session_pane import SessionPane

from textual.binding import Binding
from novacode_cli.tui.harness import HarnessDock, UIHarness, UIHarnessRequest
from novacode_cli.tui.home import (
    CONVERSATION_STYLES,
    HOME_STYLES,
    LAUNCHPAD_STYLES,
    STYLED_HOME_STYLES,
    HomeActions,
    HomeIdentity,
    HomeNavItem,
    HomeRightRail,
    HomeSidebar,
    SystemSampler,
    SystemSnapshot,
    home_presentation,
    home_style,
    system_text,
)
from novacode_cli.tui.resume_picker import RESUME_CSS
from novacode_cli.tui.diff_preview import DiffPreview, diff_preview_style

logger = logging.getLogger(__name__)

from rich.console import Group
from rich.markup import escape as _esc
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.color import Color
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.cache import LRUCache
from textual.css.query import NoMatches
from textual.css.stylesheet import Stylesheet
from textual.message import Message
from textual.widget import Widget
from textual.widgets import (
    Button,
    Collapsible,
    ContentSwitcher,
    Input,
    OptionList,
    Static,
    Tab,
    Tabs,
)
from textual.widgets.option_list import Option
from novacode_cli.tui.session_tab import SessionTab

from novacode_cli.tui.animations import (
    animate_entrance,
)
from novacode_cli.tui import motion
from novacode_cli.tui.code_mode_panel import CodeModePanel, ToolTiming
from novacode_cli.tui.output_buffer import MAX_PENDING_CALLS, OutputTail

# Widgets and modal screens were extracted verbatim into widgets.py /
# screens.py. Re-exported here so `from novacode_cli.tui.app import X`
# keeps working for tests, main.py, and remote code.
# Markdown, cached per width: see CachedMarkdown for what the plain one cost.
from novacode_cli.tui.widgets import CachedMarkdown as Markdown
from novacode_cli.tui.widgets import StreamingMarkdown, prerender_markdown
from novacode_cli.tui.widgets import OutputLog
from novacode_cli.tui.widgets import (
    ComposerActions,
    DEFAULT_THEME,
    NOVA_MATRIX,
    NOVA_TOKYO_NIGHT,
    ChatMessage,
    MatrixRain,
    NovaStatusBar,
    PromptInput,
    QuestionDock,
    SessionHeader,
    SubagentStatus,
    SubagentsDock,
    TranscriptScroll,
    TuiInitRenderer,
    ImageReadCard,
)
from novacode_cli.tui.screens import (
    AgentCreateModal,
    AgentsScreen,
    ApprovalModal,
    BackgroundTasksScreen,
    ClaudePluginsScreen,
    ConfirmModal,
    ContextScreen,
    HookCreateModal,
    HooksScreen,
    ImagePreviewScreen,
    InfoListScreen,
    LearningScreen,
    McpCustomModal,
    McpInstallModal,
    McpScreen,
    ModelScreen,
    PickScreen,
    PlanApprovalModal,
    PluginsScreen,
    ProjectSessionPicker,
    QuestionModal,
    RememberRuleModal,
    RemoteScreen,
    RouterScreen,
    ServersScreen,
    SessionsScreen,
    SettingsScreen,
    SkillCreateModal,
    SkillsScreen,
    SubagentPreviewScreen,
    ThemeScreen,
    WikiScreen,
)


# Transcript is pruned from the top once it exceeds this many widgets, down to
# _TRANSCRIPT_LOW_WATER — keeps Textual's layout/scroll/repaint fast in long
# sessions (the DOM would otherwise grow without bound).
#
# Sized from measured reflow cost, which is linear in widget count:
#     50 widgets -> 3.7 ms      250 -> 9.5 ms
#    150 widgets -> 5.6 ms      400 -> 13.8 ms
# The spinner ticks at 20 Hz (a 50 ms frame budget), so at 400 widgets a single
# layout pass ate ~28% of every frame — re-laying-out hundreds of widgets that
# are scrolled far out of view. 200 halves that to ~7 ms while still holding
# well over a screenful of scrollback (a full-height terminal shows ~40 rows).
_MAX_TRANSCRIPT_WIDGETS = 200
#: A full layout arranges every mounted widget, not every transcript row, and a
#: tool card is a dozen widgets or more: 200 of them took ~0.5 s per layout. So
#: the subtree total is capped too, but never below the newest rows.
_MAX_TRANSCRIPT_NODES = 1200
_TRANSCRIPT_NODES_LOW_WATER = 900
_TRANSCRIPT_MIN_ROWS = 40
#: A teammate's message longer than this many lines starts folded; shorter ones read inline.
_TEAM_NOTE_FOLD_LINES = 40
_TRANSCRIPT_LOW_WATER = 150
_MAX_TRANSCRIPT_CHARS = 2_000_000
_TRANSCRIPT_CHARS_LOW_WATER = 1_500_000

# Responsive breakpoints (terminal columns/rows). Below _NARROW_WIDTH the info
# bar sheds its widest columns and the status line drops its right-side counts;
# below the _MIN_* floor the layout can't fit and we surface a "too small" note.
_NARROW_WIDTH = 90
_COMPACT_WIDTH = 68
_MIN_WIDTH = 50
_MIN_HEIGHT = 12
_SHORT_HEIGHT = 20


#: A sent message is drawn in full up to this size; past it, its opening lines
#: and a note (drawing megabytes of text froze the UI for seconds).
_SHOWN_MESSAGE_LINES = 40
_SHOWN_MESSAGE_CHARS = 6_000
#: Inputs longer than this are not kept for Up/Down recall.
_HISTORY_MAX_CHARS = 100_000


def _user_message_body(text: str, *, markdown: bool = False) -> Any:  # noqa: ANN401
    """A user message for the chat: whole when small, its opening lines when huge."""
    lines = text.count("\n") + 1
    if len(text) <= _SHOWN_MESSAGE_CHARS and lines <= _SHOWN_MESSAGE_LINES:
        return Markdown(text) if markdown else Text(text)
    head = "\n".join(text[:_SHOWN_MESSAGE_CHARS].split("\n")[:_SHOWN_MESSAGE_LINES])
    body = Text(head)
    more = lines - (head.count("\n") + 1)
    body.append(
        f"\n… {more:,} more lines · {len(text) / 1024:,.0f} KB in all, sent in full",
        style="dim italic",
    )
    return body


def _responsive_breakpoints(width: int, height: int) -> tuple[bool, bool, bool, bool]:
    """Map a terminal size to (narrow, compact, short, tiny) layout classes."""
    return (
        width < _NARROW_WIDTH,
        width < _COMPACT_WIDTH,
        height < _SHORT_HEIGHT,
        width < _MIN_WIDTH or height < _MIN_HEIGHT,
    )


def _router_model_display(
    router_enabled: bool, current_model: str | None, routed_model: str | None
) -> tuple[str, str]:
    """Return the info-bar label and model value for the current router state."""
    if router_enabled:
        return "DYNAMIC (ROUTER MODE)", f"MODEL · {routed_model or current_model or '—'}"
    return "MODEL", current_model or "—"


# Tools whose result is a code change worth seeing in full: these keep their own
# Tool calls are grouped under a category heading in the condensed tool panel
# (e.g. "Explored — 3 reads"), so a long run of tools reads as a few labelled
# sections instead of one flat list. Order here drives the section order.
#
# Coverage: every tool the agent can call — the @tool functions in
# novacode_cli/tools/, deepagents' built-in filesystem/subagent/todo tools, and
# MCP tools (which arrive prefixed as "<server>_<tool>", matched by prefix
# below). A tool matching nothing falls into "Other".
_TOOL_CATEGORIES: tuple[tuple[str, str, frozenset[str]], ...] = (
    (
        "Explored",
        "→",
        frozenset(
            {
                # Filesystem reads (deepagents built-ins + aliases)
                "read_file",
                "read",
                "view",
                "ls",
                "list_dir",
                "glob",
                "grep",
                "search",
                # Semantic / symbol search
                "code_search",
                "find_related_code",
                "find_file",
                "search_for_pattern",
                "get_symbols_overview",
                "find_symbol",
                "find_referencing_symbols",
                "find_implementations",
                "find_declaration",
                # Web / docs research
                "web_search",
                "fetch_url",
                "duckduckgo_search",
            }
        ),
    ),
    (
        "Edited",
        "✎",
        frozenset(
            {
                # Filesystem writes (deepagents built-ins + aliases)
                "write_file",
                "edit_file",
                "create_file",
                "multi_edit",
                "str_replace",
                "apply_patch",
                "delete",
                # Symbol-level edits
                "rename_symbol",
                "replace_symbol_body",
                "insert_after_symbol",
                "insert_before_symbol",
                "replace_content",
                "replace_in_files",
                "create_text_file",
                "safe_delete_symbol",
            }
        ),
    ),
    (
        "Ran",
        "$",
        frozenset(
            {
                "execute",
                "shell",
                "bash",
                "execute_bash",
                "run_command",
                "run_tests",
                "start_dev_server",
                "python_kernel",
                "daemon",
                "kill_process",
                "restart_task",
                "terminate_task",
            }
        ),
    ),
    (
        "Delegated",
        "⟐",
        frozenset(
            {
                "task",
                "start_async_task",
                "check_async_task",
                "update_async_task",
                "cancel_async_task",
                "list_async_tasks",
                "send_agent_message",
                "read_agent_messages",
            }
        ),
    ),
    (
        "Planned",
        "☰",
        frozenset(
            {
                "write_todos",
                "enter_plan_mode",
                "exit_plan_mode",
                "ask_user_question",
                "plan",
                "think",
                "compact_conversation",
            }
        ),
    ),
    (
        "Remembered",
        "◈",
        frozenset(
            {
                "remember",
                "recall",
                "forget",
                "write_memory",
                "read_memory",
                "list_memories",
                "wiki_write",
                "wiki_read",
                "wiki_search",
                "wiki_update_index",
            }
        ),
    ),
    (
        "Produced",
        "◆",
        frozenset(
            {
                "create_artifact",
                "update_artifact",
                "list_artifacts",
                "skill_manage",
                "speak",
            }
        ),
    ),
    (
        "Tasks",
        "●",
        frozenset(
            {
                "get_task_status",
                "get_task_logs",
                "list_background_tasks",
            }
        ),
    ),
)

#: Category name → (glyph, member tool names), for O(1) lookup.
_TOOL_CATEGORY_INDEX: dict[str, tuple[str, frozenset[str]]] = {
    name: (glyph, members) for name, glyph, members in _TOOL_CATEGORIES
}

#: Fallback category for a tool not named in any group above.
_OTHER_CATEGORY = "Other"

#: MCP tools arrive as "<server>_<tool>" (langchain-mcp-adapters prefixes the
#: server name). These server prefixes route them into a sensible category
#: instead of "Other", so a Playwright or Serena burst reads as one section.
_MCP_SERVER_CATEGORY: tuple[tuple[str, str], ...] = (
    ("playwright", "Explored"),
    ("chrome-devtools", "Explored"),
    ("cua-driver", "Ran"),
    ("serena", "Explored"),
    ("apify", "Explored"),
    ("context7", "Explored"),
    ("langsmith", "Explored"),
)


def _tool_category(name: str) -> str:
    """The category heading a tool call belongs under (``"Other"`` if unknown)."""
    for cat_name, _glyph, members in _TOOL_CATEGORIES:
        if name in members:
            return cat_name
    # MCP tools: "<server>_<tool>" — match on the server prefix.
    lowered = name.lower()
    for prefix, cat in _MCP_SERVER_CATEGORY:
        if lowered.startswith(prefix):
            return cat
    return _OTHER_CATEGORY


def _category_glyph(cat: str) -> str:
    """The leading glyph for a category heading."""
    entry = _TOOL_CATEGORY_INDEX.get(cat)
    return entry[0] if entry else "•"


# The @mention token immediately before the cursor (start-of-line or after
# whitespace, so emails like user@host don't match). Used to drive @file/@agent
# autocomplete *anywhere* in the line, not just at the very start.
_AT_FRAGMENT_RE = re.compile(r'(?:^|(?<=\s))@((?:tab:"[^"\n]*)|[^\s@]*)$')

# Common non-source directories the @file scan does not offer or descend into.
_AT_SKIP_DIRS = frozenset(
    {".git", ".nova", ".venv", ".env", "node_modules", "__pycache__", ".pytest_cache"}
    | {"build", "dist", ".ruff_cache", ".mypy_cache"}
)
_FILE_INDEX_TTL = 3.0  # seconds a scan is reused; new files show up after this


def _scan_files(root: Path, max_scan: int = 4000) -> list[tuple[str, str]]:
    """``(lowercased name, "@rel/path")`` for the workspace, breadth-first.

    Breadth-first so shallow files — the ones usually wanted — come first and
    the scan budget caps deep exploration. ``os.scandir`` answers ``is_dir``
    from the directory listing, avoiding a stat per entry.
    """
    found: list[tuple[str, str]] = []
    queue = deque([(str(root), "")])
    scanned = 0
    while queue and scanned < max_scan:
        directory, base = queue.popleft()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if scanned >= max_scan:
                        break
                    scanned += 1
                    name, is_dir = entry.name, entry.is_dir()
                    # Skip hidden / noise dirs (don't descend into them)
                    if is_dir and (name.startswith(".") or name in _AT_SKIP_DIRS):
                        continue
                    found.append((name.lower(), f"@{base}{name}{'/' if is_dir else ''}"))
                    if is_dir:
                        queue.append((entry.path, f"{base}{name}/"))
        except OSError:
            continue
    return found

# Inputs that mean "quit", matched case-insensitively. Centralised because the
# check appears on four paths (dispatch, queued-command drain, slash handler,
# and the mid-turn bypass) and they must agree on what counts as exit.
_EXIT_COMMANDS = frozenset({"/quit", "/exit", "quit", "exit", "q"})


@dataclass(frozen=True)
class SlashCommand:
    """One TUI slash command. THE registry entry — autocomplete, dispatch, and
    /help are all derived from the TUI_COMMANDS table, so a command exists in
    exactly one place. (Previously each command lived in an autocomplete list,
    a ~50-branch elif chain, hand-written help text, and a passthrough set —
    and the four drifted.)

    handler: NovaApp method name, resolved with getattr at dispatch. Called
        with the full input text when ``wants_text``, else with no args; sync
        handlers and coroutines both work.
    """

    handler: str
    help: str
    wants_text: bool = True
    aliases: tuple[str, ...] = ()


# The table. Insertion order drives autocomplete + /help order.
# cron/webhook/prompt route through the legacy console handler via
# _passthrough_command (print-or-toggle-only commands; never read stdin or use
# a Live spinner — those would hang or garble inside Textual).
TUI_COMMANDS: dict[str, SlashCommand] = {
    "cache": SlashCommand("_run_cache", "knowledge cache: /cache status|clear|on|off"),
    "computer": SlashCommand(
        "_run_computer", "separate Linux VM: /computer start|preview|pause|resume|stop|status"
    ),
    "rooms": SlashCommand("_run_rooms", "project channels, agent DMs and shared task board"),
    "teammates": SlashCommand("_run_teammates", "persistent local assistant and input approvals"),
    "proactive": SlashCommand("_run_proactive", "create and manage proactive agents"),
    "ui": SlashCommand(
        "_run_ui", "inspect / patch / preview / commit / rollback / reset UI panels"
    ),
    "help": SlashCommand("_run_help", "show this help", wants_text=False, aliases=("?",)),
    # Early in the table: Telegram's command menu keeps the first 100 entries.
    "stop": SlashCommand("_run_stop", "stop the running task (Esc), from here or Telegram/Discord"),
    "redirect": SlashCommand(
        "_run_redirect", "stop the running task and do this instead (Esc with text in the box)"
    ),
    "init": SlashCommand("_run_init", "generate NOVA.md from the codebase"),
    "onboard": SlashCommand(
        "_run_onboard", "understand this project: code map, tours, Q&A and change impact"
    ),
    "model": SlashCommand(
        "_run_model",
        "configure chat, subagent, and decision models",
        wants_text=False,
        aliases=("models",),
    ),
    "router": SlashCommand(
        "_run_router", "switch routing setups and edit model routes", wants_text=False
    ),
    "auth": SlashCommand(
        "_run_auth",
        "manage API keys and provider sign-in",
        wants_text=False,
        aliases=("connect",),
    ),
    "sessions": SlashCommand("_run_session_import", "browse Nova and external sessions"),
    "command-center": SlashCommand(
        "_run_command_center",
        "sessions by project, status filters and task details",
        wants_text=False,
        aliases=("cc",),
    ),
    "import": SlashCommand(
        "_run_session_import", "import Codex / Claude / Nova history as context"
    ),
    "compare": SlashCommand(
        "_run_session_import", "compare two histories (/compare claude:<id> codex:<id>)"
    ),
    "tabs": SlashCommand(
        "_run_tabs_command",
        "manage parallel session tabs: launch / resume / list / close (ctrl+n, alt+<n>)",
        aliases=("session",),
    ),
    "usage": SlashCommand(
        "_run_usage",
        "plan and API usage: Claude Code, Codex, Command Code, OpenCode Go, OpenRouter",
        wants_text=False,
    ),
    "worktree": SlashCommand(
        "_run_worktree_command",
        "isolated git worktree + session for feature work (/worktree <name>[: task] · remove)",
    ),
    "resume": SlashCommand("_run_resume", "resume a saved session from any project (/resume <id>)"),
    "artifacts": SlashCommand("_run_artifacts", "open the artifacts list", wants_text=False),
    "subagents": SlashCommand(
        "_run_subagents", "create/manage subagents (sync or async background)", wants_text=False
    ),
    "agent-server": SlashCommand("_run_agent_server", "local LangGraph server for subagents"),
    "tasks": SlashCommand("_run_tasks", "open the background tasks panel", wants_text=False),
    "cowork": SlashCommand(
        "_run_cowork", "launch the Nova Cowork desktop app (/cowork [task])", aliases=("desktop",)
    ),
    "mcp": SlashCommand("_run_mcp", "view / remove MCP servers", wants_text=False),
    "skills": SlashCommand(
        "_run_skills", "browse, pin, and manage the skill library", wants_text=False
    ),
    "agents": SlashCommand("_run_agents", "list subagents", wants_text=False),
    "plan": SlashCommand("_run_plan", "plan mode (status / off)"),
    "claude-plan": SlashCommand(
        "_run_claude_plan", "Claude Code plans (asks, then you approve); Nova implements"
    ),
    "codex-plan": SlashCommand(
        "_run_codex_plan", "Codex plans (asks, then you approve); Nova implements"
    ),
    "claude-review": SlashCommand(
        "_run_claude_review", "Claude Code reviews the changes [focus / resume]; Nova reports"
    ),
    "codex-review": SlashCommand(
        "_run_codex_review", "Codex reviews the changes [focus / resume]; Nova reports"
    ),
    "goal": SlashCommand("_run_goal", "manage a goal (pause / resume / budget / clear)"),
    "btw": SlashCommand("_run_btw", "ask a side question without touching the main conversation"),
    "remote": SlashCommand("_run_remote", "manage Discord/Telegram bridges and response streaming"),
    "compact": SlashCommand("_run_compact", "summarize conversation to free context"),
    "update": SlashCommand("_run_update_check", "check/install updates and view release notes"),
    "save": SlashCommand("_run_save", "save the session now", wants_text=False),
    "copy": SlashCommand("_run_copy", "copy last response (or whole chat) — or click a message"),
    "plugin": SlashCommand("_run_plugins", "install / manage plugins and marketplaces"),
    "middleware": SlashCommand(
        "_run_middleware", "list active middleware (/reload-plugins to reload)", wants_text=False
    ),
    "reload-plugins": SlashCommand(
        "_run_reload_plugins",
        "reload plugin registrations",
        wants_text=False,
        aliases=("reload_plugins",),
    ),
    "steer": SlashCommand("_run_steer", "add/list/clear steering instructions"),
    "notifications": SlashCommand(
        "_run_notifications", "review/pending approvals (dismiss|approve <id> · clear)"
    ),
    "cron": SlashCommand("_passthrough_command", "manage scheduled (heartbeat) tasks"),
    "loop": SlashCommand("_run_loop", "session-only recurring tasks; /loop list or stop"),
    "webhook": SlashCommand("_passthrough_command", "manage the webhook ingress server"),
    "prompt": SlashCommand("_passthrough_command", "manage evolving system-prompt templates"),
    "refine": SlashCommand(
        "_passthrough_command", "refinement audit trail (/refine history|rollback <id>)"
    ),
    "voice": SlashCommand(
        "_run_voice", "voice settings (opens /settings → Voice) · /voice test|download|doctor"
    ),
    "research": SlashCommand("_run_research", "launch a multi-agent research swarm"),
    "ci-fix": SlashCommand(
        "_run_ci_fix", "fix the latest failed GitHub Actions run on this branch (/ci-fix [run-id])"
    ),
    "dream": SlashCommand(
        "_run_dream", "consolidate the memory wiki now (/dream status · /dream auto on|off)"
    ),
    "evolution": SlashCommand(
        "_run_evolution",
        "view learning proposals, applied improvements, and history",
        wants_text=False,
    ),
    "reindex": SlashCommand(
        "_run_reindex", "rebuild the semantic code-search index", wants_text=False
    ),
    "images": SlashCommand("_run_images", "list/remove/clear conversation images"),
    "files": SlashCommand("_run_files", "session file read/write summary", wants_text=False),
    "tests": SlashCommand("_run_tests", "run project tests (auto-detect or /tests <cmd>)"),
    "servers": SlashCommand("_run_servers", "manage dev servers", wants_text=False),
    "kill": SlashCommand("_run_kill", "kill processes"),
    "restore": SlashCommand("_run_restore", "restore a file from the snapshot trash"),
    "tree": SlashCommand(
        "_run_tree",
        "browse every branch of this session and continue from any point",
        wants_text=False,
    ),
    "export": SlashCommand("_run_export", "export the session (Markdown or JSON; /export [file])"),
    "share": SlashCommand(
        "_run_share",
        "temporary artifact link: /share [all|artifacts]; empty shares a gist",
    ),
    "rewind": SlashCommand(
        "_run_rewind", "go back to before an earlier message: conversation, code, or both"
    ),
    "hooks": SlashCommand("_run_hooks", "list/enable/disable/remove hooks"),
    "browser-use": SlashCommand(
        "_run_browser_use", "Browser research mode (on/off/status/settings or a task)"
    ),
    "serena": SlashCommand(
        "_run_serena", "Serena mode: MCP-only semantic toolset (on/off/status; needs Serena MCP)"
    ),
    "ralph": SlashCommand("_run_ralph", "iterate on a task and save progress (/ralph <task>)"),
    "trello": SlashCommand("_run_trello", "kanban task board in the browser"),
    "create": SlashCommand("_run_create", "Skills & Agents web UI"),
    "council": SlashCommand(
        "_run_council",
        "plan a task with the council (settings / view / approve N / revise / history)",
    ),
    "clear": SlashCommand("_run_clear", "clear the transcript", wants_text=False),
    "tokens": SlashCommand("_run_token_view", "show token / context usage", wants_text=False),
    "context": SlashCommand("_run_context", "show context usage or manage imported context"),
    "cost": SlashCommand("_run_token_view", "show session token spend", wants_text=False),
    "verbose": SlashCommand("_run_verbose", "toggle internal-context display", wants_text=False),
    "prime": SlashCommand(
        "_run_prime", "Deep Work: on / off / status / report / tasks / checks / resume / forget"
    ),
    "oracle-mode": SlashCommand("_run_oracle_mode", "Oracle review mode: on / off / settings"),
    "passing": SlashCommand(
        "_run_passing", "project handoffs: browse / on / off / status / preview / resume / delete"
    ),
    "ponytail-review": SlashCommand("_run_ponytail_helper", "Ponytail review"),
    "ponytail-audit": SlashCommand("_run_ponytail_helper", "Ponytail audit"),
    "ponytail-debt": SlashCommand("_run_ponytail_helper", "Ponytail debt"),
    "ponytail-gain": SlashCommand("_run_ponytail_helper", "Ponytail gain"),
    "ponytail-help": SlashCommand("_run_ponytail_helper", "Ponytail help"),
    "lite-mode": SlashCommand(
        "_run_lite_mode", "compression: settings / on / off / caveman / ponytail / status / audit"
    ),
    "trace": SlashCommand("_run_trace", "LangSmith tracing setup"),
    "log": SlashCommand("_run_log", "recent runs"),
    "theme": SlashCommand(
        "_run_theme", "switch color theme", wants_text=False, aliases=("themes",)
    ),
    "settings": SlashCommand("_run_settings", "open app settings", wants_text=False),
    "nova": SlashCommand(
        "_run_nova", "show / hide Nova's animated avatar by the prompt", wants_text=False
    ),
    "quit": SlashCommand("action_quit", "exit the TUI", wants_text=False),
    "exit": SlashCommand("action_quit", "exit the TUI", wants_text=False),
    # Wiki commands
    "ingest": SlashCommand("_run_ingest", "ingest a raw source into the wiki"),
    "ask": SlashCommand("_run_ask", "ask with wiki context prepended"),
    "file": SlashCommand("_run_file", "file conversation knowledge into the wiki"),
    "wiki": SlashCommand(
        "_run_wiki", "show Obsidian LLM Wiki browser (interactive)", wants_text=False
    ),
    "effort": SlashCommand("_run_effort", "set model reasoning effort"),
    "statusline": SlashCommand("_run_statusline", "choose status-line fields"),
    "auto-approve": SlashCommand(
        "_run_auto_approve", "toggle tool auto-approval (on / off / status)"
    ),
    "learning": SlashCommand(
        "_run_learning",
        "Nova's learning loop (/learning on|off|status|auto on|off|review|evaluate [all])",
    ),
    "guardrails": SlashCommand(
        "_passthrough_command",
        "PII, blocked request terms and output review (/guardrails status)",
    ),
    "learn": SlashCommand("_passthrough_command", "learn a source or workflow as a skill proposal"),
}

_TUI_COMMAND_ALIASES: dict[str, str] = {
    alias: name for name, spec in TUI_COMMANDS.items() for alias in spec.aliases
}

# Commands that inspect or open UI controls can run alongside an agent turn.
# Commands that change the active agent, workspace, or turn input stay deferred.
_LIVE_UI_COMMANDS = frozenset(
    {
        "statusline",
        "auto-approve",
        "help",
        "evolution",
        "passing",
        "lite-mode",
        "auth",
        "theme",
        "settings",
        "nova",
        "remote",
        "artifacts",
        "tasks",
        "command-center",
        "loop",
        "mcp",
        "skills",
        "agents",
        "servers",
        "hooks",
        "tokens",
        "cost",
        "context",
        "trace",
        "log",
        "notifications",
    }
)

# Autocomplete entries — derived; plugin commands append at registration time.
_TUI_SLASH_COMMANDS = [f"/{name}" for name in TUI_COMMANDS]

_HOME_RIGHT_MIN_WIDTH = 120
#: The slash commands behind those modes, refused while Freehand is on.
FREEHAND_EXCLUSIVE_COMMANDS = frozenset({"plan", "prime", "oracle-mode", "passing", "lite-mode"})
#: Composer modes greyed out while Freehand runs the agent.
FREEHAND_EXCLUSIVE = (
    "#agent-toggle",
    "#prime-toggle",
    "#passing-toggle",
    "#plan-toggle",
    "#caveman-toggle",
    "#code-mode-toggle",
    "#oracle-toggle",
)
# /nova's avatar hides below this terminal size (columns, rows).
_AVATAR_MIN_WIDTH = 100
_AVATAR_MIN_HEIGHT = 32
_HOME_LEFT_MIN_WIDTH = 76
_HOME_BANNER_MIN_HEIGHT = 40
# Below brand.TALL_MIN_HEIGHT the classic banner is the wordmark in a tight
# rain box (12 rows with its padding); below this it is hidden.
_CLASSIC_BANNER_MIN_HEIGHT = 17


def _read_tail(path: str, lines: int = 40) -> str:
    """The last *lines* of a file, for ``/agents logs``. Never raises."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


from novacode_cli import ui_events as ev
from novacode_cli.config.config import console as _rich_console
from novacode_cli.input_utils import (
    PasteTracker,
    resolve_paste_placeholders,
)


def _status_for_event(event: Any, current: str) -> str:
    """Derive a session's tab status from the events already flowing.

    Cheaper than a side-channel status protocol, and it works identically for the
    in-process root session and a spawned child.
    """
    if isinstance(event, (ev.Done, ev.Cancelled, ev.Error)):
        return "idle"
    if isinstance(
        event, (ev.ToolCall, ev.AssistantMessage, ev.StatusUpdate, ev.TextDelta, ev.ReasoningDelta)
    ):
        return "running"
    return current


def _capture(fn, *args, **kwargs) -> Text:
    """Render an existing ``console.print``-based helper into a ``Text``.

    Lets the TUI reuse the legacy rich renderers (tool panels, todos, file ops)
    without printing to the real terminal — capture redirects the global
    console to an in-memory buffer.
    """
    with _rich_console.capture() as cap:
        fn(*args, **kwargs)
    return Text.from_ansi(cap.get())


def _quiet_call(fn, *args, **kwargs):
    """Return a setup result while capturing Rich chatter in its executing thread.

    Pass this callable *inside* to_thread; an outer capture cannot intercept
    worker output. Requested command reports should continue using _capture.
    """
    with _rich_console.capture():
        return fn(*args, **kwargs)


def _approval_details(action_requests: list[dict]) -> Text:
    """Detailed, multi-line view of the actions awaiting approval."""
    from novacode_cli.ui.ui_elements import format_tool_display

    t = Text()
    t.append("! The agent wants to run:\n\n", style=themed("warning"))
    for ar in action_requests:
        name = ar.get("name", "?")
        args = ar.get("args", {}) or {}
        try:
            disp = format_tool_display(name, args)
        except Exception:  # noqa: BLE001
            disp = name
        t.append(f"  • {disp}\n", style="bold")
        if isinstance(args, dict):
            for k, v in args.items():
                sval = str(v).replace("\n", " ")
                if len(sval) > 160:
                    sval = sval[:160] + "…"
                t.append(f"      {k}: {sval}\n", style="dim")
    return t


#: Characters of in-progress prose kept in the live (pre-commit) preview.
_LIVE_PREVIEW_CHARS = 20_000
#: How much of the stream's end is rendered as live Markdown. Parsing and
#: wrapping is ~5 ms per KB, repeated every 100 ms flush, so the whole 20k
#: preview as Markdown would cost the loop about its entire budget. Text before
#: this window stays plain until the answer commits as full Markdown.
_LIVE_MARKDOWN_CHARS = 4_000
#: Up to this size a live answer streams as committed blocks (StreamingMarkdown);
#: beyond it, a runaway answer falls back to a bounded tail preview.
_STREAM_BLOCKS_MAX_CHARS = 400_000

#: Toast coalescing: non-transcript _log notices queue for this long and are
#: flushed as ONE combined toast (see _combine_toasts).
_TOAST_COALESCE_SECONDS = 0.5
_TOAST_MAX_LINES = 3


def _combine_toasts(messages: list[str]) -> str:
    """Join queued toast messages into one, newest-wins.

    Keeps the LAST ``_TOAST_MAX_LINES`` messages in chronological order and
    summarizes the dropped OLDEST as a leading "+N more" line — the newest
    message must always be visible, and a burst must never push it out.
    """
    kept = messages[-_TOAST_MAX_LINES:]
    dropped = len(messages) - len(kept)
    lines = ([f"+{dropped} more"] if dropped else []) + kept
    return "\n".join(lines)


#: Percentage thresholds at which a usage meter turns amber, then red.
_PCT_WARN = 75
_PCT_CRITICAL = 90

#: Cap on the background-agent final answer echoed back to the main agent, so a
#: verbose run cannot flood the next turn's context.
_BG_REPORT_MAX_CHARS = 2000
#: Seconds between paints of a Ctrl+B agent card.
_BG_PAINT_INTERVAL = 0.25
_PTY_COMMAND_LABEL_MAX = 80


def _pct_color(percent: float, base: str, pal: FooterPalette | None = None) -> str:
    """Recolor a usage percentage green→amber→red as it approaches the cap.

    Args:
        percent: The usage percentage (0-100).
        base: The color to use below the warning threshold.
        pal: Optional footer palette; when given, the warning/critical colours
            come from the active theme instead of the hardcoded fallbacks.

    Returns:
        A hex color string.
    """
    warn = pal.warning if pal is not None else themed("warning")
    crit = pal.error if pal is not None else themed("error")
    if percent >= _PCT_CRITICAL:
        return crit
    if percent >= _PCT_WARN:
        return warn
    return base


def _active_palette() -> FooterPalette:
    """The active theme's footer palette, falling back to tokyo-night's.

    Only usable where a Textual app context exists; ``active_app`` is a
    ContextVar and is NOT visible inside a worker thread. Instance methods
    should prefer ``NovaApp._palette``, which reads the theme off ``self``.
    """
    from novacode_cli.tui.palette import cached_palette

    try:
        from textual.app import active_app

        app = active_app.get()
    except Exception:  # noqa: BLE001 — no app context (thread/import/test)
        app = None
    if app is None:
        return cached_palette(NOVA_TOKYO_NIGHT)
    try:
        return cached_palette(app.get_theme(app.theme))
    except Exception:  # noqa: BLE001 — a missing theme must not break the bar
        return cached_palette(NOVA_TOKYO_NIGHT)


def _render_bg_event(  # noqa: PLR0912, PLR0915 — one branch per event type is the point
    event: Any,  # noqa: ANN401 — event-stream dispatch, matches ui_events.py
    write: Callable[[str], None],
    set_phase: Callable[[str], None],
    fileop_summary: Callable[[Any], str],
    pending: dict[str, str],
) -> None:
    """Render one background-agent progress event into its card.

    The background (Ctrl+B) card is the only view of a detached agent turn, so it
    must explain *what* is happening, not just name the tool: tool arguments
    (``display_str``), the reasoning trace, results, file changes and subagent
    dispatches all go into the body, while ``set_phase`` keeps a one-line live
    status in the card title (visible even when the card is collapsed).

    A tool call and its result are rendered as ONE line (``● read_file(x) · Read
    42 lines``) rather than two. OutputLog cannot rewrite a line, so the call is
    buffered in ``pending`` and only written when its result arrives; a call with
    no result yet is flushed as-is by the caller when the turn ends.

    Args:
        event: A UI event from the agent stream.
        write: Sink for one line of Rich markup into the card body.
        set_phase: Sink for the live status line shown in the card title.
        fileop_summary: Summarizer for a file-op record (``+A / -D`` etc.).
        pending: Mutable buffer holding the in-flight tool call's rendered prefix,
            keyed by ``call_id`` (or ``""`` when the event carries no id).
    """
    from novacode_cli.ui_events import (
        AssistantMessage,
        FileOp,
        ReasoningDelta,
        StatusUpdate,
        SubagentActivity,
        TextDelta,
        ToolCall,
        ToolResult,
    )

    pal = _active_palette()

    def _flush_pending() -> None:
        """Write any buffered tool call that never got a result."""
        for prefix in pending.values():
            write(prefix)
        pending.clear()

    if isinstance(event, AssistantMessage) and event.text:
        _flush_pending()
        # Blank line before prose so it does not run into the tool lines above.
        write("")
        for line in event.text.splitlines():
            # Escape: prose may contain [brackets] (markdown links, list markers)
            # that Rich would otherwise interpret as markup.
            write(f"[white]{_esc(line)}[/white]" if line.strip() else "")
        set_phase("responding")
    elif isinstance(event, TextDelta) and event.text:
        # Deliberately NOT written. The committed AssistantMessage carries the
        # same text, and OutputLog is append-only (no replace), so rendering the
        # live preview here would duplicate every paragraph. The card title's
        # "responding" phase is the live signal instead.
        set_phase("responding")
    elif isinstance(event, ReasoningDelta) and event.text:
        # Dimmed thinking trace, so the user can see it is reasoning, not stalled.
        _flush_pending()
        # Blank line before the trace so it does not run into the tool lines above.
        write("")
        for line in event.text.splitlines():
            if line.strip():
                write(f"[dim italic]∴ {_esc(line)}[/dim italic]")
        set_phase("thinking")
    elif isinstance(event, StatusUpdate) and event.message:
        set_phase(event.message)
    elif isinstance(event, ToolCall):
        # Buffer the call; it is written together with its result so the pair
        # reads as one line. Show the tool AND its arguments (display_str).
        _flush_pending()
        pending[event.call_id or ""] = (
            f"[cyan]{text_icon(event.icon)} {_esc(event.display_str)}[/cyan]"
        )
        set_phase(f"running {event.name}…")
    elif isinstance(event, ToolResult):
        prefix = pending.pop(event.call_id or "", None)
        if prefix is None:
            # No matching call (e.g. a result for a call we never saw): stand alone.
            prefix = "[dim]·[/dim]"
        if event.is_error:
            write(
                f"[{pal.tool_fail}]✖[/{pal.tool_fail}] {prefix} [red]· {_esc(event.preview)}[/red]"
            )
        elif event.preview:
            write(f"[{pal.tool_ok}]●[/{pal.tool_ok}] {prefix} [dim]· {_esc(event.preview)}[/dim]")
        else:
            write(f"[{pal.tool_ok}]●[/{pal.tool_ok}] {prefix}")
    elif isinstance(event, FileOp) and event.parent_call_id:
        # A Code Mode edit belongs to the eval line above it. The detached card is
        # collapsed most of the time, so it gets one indented summary line and no
        # diff body.
        summary = fileop_summary(event.record)
        if summary:
            path = getattr(event.record, "display_path", None) or "file"
            write(f"[dim]   └ {_esc(path)} {_esc(summary)}[/dim]")
    elif isinstance(event, FileOp):
        rec = event.record
        errored = bool(getattr(rec, "error", None)) or (getattr(rec, "status", "") == "error")
        mark = (
            f"[{pal.tool_fail}]✖[/{pal.tool_fail}]"
            if errored
            else f"[{pal.tool_ok}]●[/{pal.tool_ok}]"
        )
        prefix = pending.pop(event.call_id or "", None)
        if prefix is not None:
            write(f"{mark} {prefix} [dim]· {_esc(fileop_summary(rec))}[/dim]")
        else:
            write(f"{mark} [dim]{_esc(fileop_summary(rec))}[/dim]")
    elif isinstance(event, SubagentActivity):
        _flush_pending()
        who = _esc(event.subagent_type or "subagent")
        if event.kind == "dispatched":
            write(f"[magenta]◇ dispatched {who}[/magenta]")
        elif event.kind == "completed":
            write(f"[magenta]◆ {who} done[/magenta]")
        elif event.message:
            write(f"[magenta]◇ {_esc(event.message)}[/magenta]")


def _split_reasoning(buffered: str, limit: int = 600) -> tuple[str, str]:
    """Split streamed reasoning into a chunk ready to write and the remainder.

    Deltas are token-sized; writing each one costs a repaint and puts every word
    on its own line. Hold them until *limit*, then cut at a line or word break.
    """
    if len(buffered) < limit:
        return "", buffered
    cut = buffered.rfind("\n")
    if cut <= 0:
        cut = buffered.rfind(" ")
    if cut <= 0:
        return buffered, ""
    return buffered[:cut], buffered[cut + 1 :]


def _paint(widget: Any, content: Any) -> None:
    """``Static.update`` that re-lays-out only when the content's size changed.

    ``update()`` defaults to ``layout=True`` and a layout re-arranges the whole
    screen. For a clock or a counter the text changes every second but its
    width and line count almost never do — those frames only need a repaint.
    Identical content is skipped entirely.

    ChatMessage._paint_body does the same for streamed bodies, but compares Textual's
    measured wrapped height instead of this text-size proxy (widgets.py).
    """
    if not isinstance(content, (str, Text)):
        # A Group/Markdown/Table: its size is not knowable from text, so take
        # the safe path.
        widget.update(content)
        widget._nova_painted = None
        return
    plain = content.plain if hasattr(content, "plain") else str(content)
    width = content.cell_len if hasattr(content, "cell_len") else len(plain)
    dims = (width, plain.count("\n"))
    # Text.__eq__ compares plain text and spans but NOT the base style, so a
    # label recoloured by a theme switch would look "identical" — include it.
    look = (plain, str(getattr(content, "style", "")), tuple(getattr(content, "spans", ())))
    prev = getattr(widget, "_nova_painted", None)
    if prev is not None and prev[0] == look:
        return
    widget.update(content, layout=prev is None or prev[1] != dims)
    widget._nova_painted = (look, dims)


#: Live tool output is shown in a pane a few lines tall; rendering megabytes of
#: it (highlighting every line) froze the UI for seconds per flush. Only the
#: tail of each batch is drawn — the full output still reaches the model.
_LIVE_OUTPUT_MAX_LINES = 200
_LIVE_OUTPUT_MAX_CHARS = 20_000
#: Limits while ctrl+o expansion is active: the user asked to see the stream.
_EXPANDED_OUTPUT_MAX_LINES = 2_000
_EXPANDED_OUTPUT_MAX_CHARS = 200_000

#: Per-pane event buffer cap for hidden sessions (see _queue_pane_event).
_PANE_BUFFER_MAX = 400


def _cap_pane_buffer(pane) -> None:
    """Hard cap so a runaway stream cannot grow a pane buffer without bound.

    Drop the OLDEST entries; the just-appended tail (and anything newer) is
    never dropped. Used by both the queued-live-preview and the hidden-pane
    history append paths.
    """
    # One at a time: the buffer is a deque, which cannot delete a slice.
    while len(pane.buffer) > _PANE_BUFFER_MAX:
        del pane.buffer[0]


_LOG_MAX_LINES = 2_000
_PENDING_JOB_NOTE_MAX = 100
#: A job note goes into the agent's next prompt, so its total size is a token
#: cost the user pays on every message. One turn that backgrounded 20 commands
#: produced 24 KB of notes — the same command line twice per task, plus a
#: paragraph of tool hints — and the user's actual question arrived below it.
_PENDING_JOB_NOTE_CHARS = 4000
#: A command is quoted only to identify the task; the log holds the rest.
_JOB_NOTE_COMMAND_CHARS = 120
#: How many Code Mode edits get a full diff inside their eval card, how many
#: diff lines each may draw, and how many file summaries the card takes in total.
#: A snippet can edit many files; past the cap the change is named and counted,
#: not drawn.
_CODE_MODE_DIFF_MAX_FILES = 5
_CODE_MODE_DIFF_MAX_LINES = 60
_CODE_MODE_FILE_NOTES_MAX = 20
#: Cap on a failed tool call's stored output, so one enormous traceback cannot
#: bloat the entry (and the group's repaint) without bound.
_TOOL_ERROR_MAX_CHARS = 6_000
#: How many lines of that output the group renders inline before summarising.
_TOOL_ERROR_MAX_LINES = 12
#: Saved messages drawn on resume (the agent still gets the full history).
_REPLAY_MAX_MESSAGES = 150  # kept for callers; replay now fits by items (replay_window)


def _short_command(command: str) -> str:
    """A command trimmed to the part that identifies its task."""
    flat = " ".join(str(command).split())
    if len(flat) <= _JOB_NOTE_COMMAND_CHARS:
        return flat
    return flat[: _JOB_NOTE_COMMAND_CHARS - 1].rstrip() + "…"


def job_note(task_id: str, status: str, command: str) -> str:
    """One line about a background task, led by its id so it can be replaced."""
    return (
        f"{task_id}: {status}. Command: {_short_command(command)}. "
        f"Read it with get_task_logs('{task_id}')."
    )


def pending_job_notes_block(notes: list[str], *, limit: int = _PENDING_JOB_NOTE_CHARS) -> str:
    """The newest notes that fit ``limit``, oldest first, with an omission count.

    The newest notes are kept because they describe the tasks whose result the
    agent has not seen yet; an older one has either been reported already or is
    still readable in its log.
    """
    kept: list[str] = []
    used = 0
    # Reserve the widest omission line this list could need, so the block honours
    # the budget whether or not notes are dropped.
    reserve = len(f"- ({len(notes)} earlier note(s) omitted)\n")
    for note in reversed(notes):
        cost = len(note) + 3  # "- " and the newline
        if kept and used + cost + reserve > limit:
            break
        kept.append(note)
        used += cost
    kept.reverse()
    lines = [f"- {note}" for note in kept]
    if omitted := len(notes) - len(kept):
        lines.insert(0, f"- ({omitted} earlier note(s) omitted)")
    return "\n".join(lines)


def replay_window(messages: list, budget: int) -> list:
    """The newest messages whose replay fits ``budget`` transcript items.

    Count visible messages and individual tool cards. Start at a turn
    boundary when a complete recent turn fits.
    """
    items = 0
    start = len(messages)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        kind = getattr(message, "type", "")
        content = getattr(message, "content", "")
        has_text = bool(content.strip() if isinstance(content, str) else content)
        if kind == "human":
            items += 1
        elif kind == "ai":
            items += int(has_text) + len(getattr(message, "tool_calls", None) or ())
        if items > budget:
            break
        start = index
    turn_start = next(
        (i for i in range(start, len(messages)) if getattr(messages[i], "type", "") == "human"),
        start,
    )
    while turn_start < len(messages) and getattr(messages[turn_start], "type", "") == "tool":
        turn_start += 1
    return messages[turn_start:] if turn_start < len(messages) else messages[-1:]


class _ToolStreamPainter:
    """One daemon thread that bounds, ANSI-parses and splits live tool output.

    The UI thread hands over raw tails (<=64 KB per call); the painter applies
    the display bound, resolves escape codes and posts ready content back
    through ``_post_to_ui``. Submissions for the same call coalesce while the
    worker is busy, so a fast producer cannot build an unbounded backlog — the
    next flush's newer text simply replaces what has not been parsed yet.
    """

    def __init__(self, app: NovaApp) -> None:
        import queue

        self._app = app
        self._queue: queue.Queue = queue.Queue()
        self._pending: dict[str, str] = {}
        self._pending_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nova-stream-painter", daemon=True)
        self._thread.start()

    def submit(self, call_id: str, text: str, expanded: bool) -> None:
        with self._pending_lock:
            merged = self._pending.get(call_id, "") + text
            # A parser slower than the producer must not grow without bound:
            # the display tail is bounded anyway, so keep only the newest tail.
            if len(merged) > 262_144:
                merged = merged[-262_144:]
            self._pending[call_id] = merged
        self._expanded = expanded
        self._queue.put(None)  # wake the worker; payload travels via _pending

    def _run(self) -> None:
        while not self._stop.is_set():
            self._queue.get()
            with self._pending_lock:
                batch, self._pending = self._pending, {}
            if not batch:
                continue
            expanded = getattr(self, "_expanded", False)
            for call_id, text in batch.items():
                content = _display_tail(text, expanded=expanded)
                if content:
                    self._app._post_to_ui(self._app._write_tool_output, call_id, content)


def _display_tail(text: str | Text, *, expanded: bool = False) -> str | Text:
    """The part of a live-output batch worth rendering.

    With ``expanded`` (ctrl+o), much larger limits apply so an expanded
    session streams near-full output; the tail trim remains as a bound.
    Accepts pre-parsed ``Text`` (ANSI already resolved on the producer
    thread) as well as plain strings.
    """
    max_lines = _EXPANDED_OUTPUT_MAX_LINES if expanded else _LIVE_OUTPUT_MAX_LINES
    max_chars = _EXPANDED_OUTPUT_MAX_CHARS if expanded else _LIVE_OUTPUT_MAX_CHARS
    if isinstance(text, Text):
        plain = text.plain
        if len(plain) <= max_chars and plain.count("\n") <= max_lines:
            return text
        rich_lines = text[-max_chars:].split("\n")[-max_lines:]
        trimmed = rich_lines[0]
        for line in rich_lines[1:]:
            trimmed = trimmed + "\n" + line
        return Text("… output trimmed (truncated), showing the tail …\n") + trimmed
    if len(text) <= max_chars and text.count("\n") <= max_lines:
        return text
    str_lines = text[-max_chars:].splitlines(keepends=True)[-max_lines:]
    return "… output trimmed (truncated), showing the tail …\n" + "".join(str_lines)


def _retitle(group: Any, title: Any) -> None:
    """Set a Collapsible's title, skipping the layout pass when its width is unchanged.

    ``Collapsible.title = x`` ends in ``Static.update(layout=True)``, which
    re-arranges the whole screen. The animated tool-group header changes colour
    every frame but almost never changes width, so it only needs a repaint.
    Falls back to the plain assignment for anything unexpected.
    """
    from textual.content import Content

    head = getattr(group, "_title", None)
    try:
        new = Content.from_text(title)
        old = head.label
        if head is None or new.cell_length != old.cell_length:
            raise ValueError  # width changed (or no title widget): real layout
        head.set_reactive(type(head).label, new)  # no watcher -> no layout
        symbol = head.collapsed_symbol if head.collapsed else head.expanded_symbol
        head.update(Content.assemble(symbol, " ", new), layout=False)
    except Exception:  # noqa: BLE001
        group.title = title


class DesktopNotificationClicked(Message):
    """A click identifies a session and notification; it never grants approval."""

    def __init__(self, sid: str, notification_id: str):
        super().__init__()
        self.sid = sid
        self.notification_id = notification_id


@contextlib.contextmanager
def _batched_restyle(app: Any) -> Iterator[None]:  # noqa: ANN401
    """Coalesce screen restyles inside the block into one per node.

    Textual restyles a node's whole subtree on every class change, and
    startup/tab switches flip several screen classes in a row (home, style,
    breakpoints) — each flip re-applied the stylesheet to the full tree.
    ``NovaApp.update_styles`` defers into ``_restyle_batch`` while it is set.
    """
    if getattr(app, "_restyle_batch", None) is not None:
        yield
        return
    app._restyle_batch = batch = {}
    try:
        yield
    finally:
        app._restyle_batch = None
        for node, animate in batch.items():
            App.update_styles(app, node, animate=animate)


class _WarmStylesheet(Stylesheet):
    """A stylesheet whose parsed rules stay cached across a ``reparse``.

    Textual reparses into a throwaway copy, leaving this cache empty after every
    theme change or first screen with its own CSS. The next widget class to
    mount then re-tokenized every CSS source on the UI loop (0.6 s here).
    """

    def __init__(self, *, variables: dict[str, str] | None = None) -> None:
        super().__init__(variables=variables)
        # Textual keeps 64 sources; more than that and every parse misses them all.
        self._parse_cache = LRUCache(1024)

    def reparse(self) -> None:
        # ``set_variables`` empties the cache, so new theme colors still apply.
        self._invalid_css = set()
        self._require_parse = True
        self.parse()


class NovaApp(App):
    """Phase-1 Nova chat TUI."""

    # Class-level default: plugin-command discovery can run on an instance
    # built via __new__ (tests, early startup) before __init__ assigns it.
    _plugin_command_generation: int = 0

    # Colors come from the active Textual theme (default: tokyo-night, registered
    # in on_mount). Do NOT redefine $primary/$surface/etc. here — CSS variable
    # definitions override the theme and break /theme switching.
    CSS_PATH = "interface_styles.tcss"

    CSS = (
        """
    /* --- App chrome --- */
    Screen { background: $background; }

    /* Scrollbars are hidden cosmetically across the app (transcript, embedded
       terminal, tool/subagent logs, modals, lists). Scrolling still works via
       the wheel, keys, and drag; only the bar is not painted.
       A transparent scrollbar color makes ScrollBar.render() emit blanks while
       keeping the bar's size, so layout is untouched. Do NOT instead set
       `scrollbar-size-vertical: 0`: a zero scrollbar size on a scroll container
       breaks Textual's content-width calculation and collapses its children to
       zero width (verified: the transcript's message bodies went 69 -> 0 cols).
       These must be set on the SCROLL CONTAINERS, not on Screen: ScrollBar
       reads `self.parent.styles.scrollbar_background`, so a Screen-level rule
       never reaches the bar and it still paints (as a black column).
       The `scrollbar-gutter: stable` rules below keep the reserved column so
       content width does not shift when a scrollable region appears. */
    VerticalScroll, OutputLog, OptionList, TextArea, Collapsible, SelectionList,
    Select, DataTable, Log, Markdown, Tree, DirectoryTree, TabbedContent {
        scrollbar-color: transparent;
        scrollbar-background: transparent;
        scrollbar-color-hover: transparent;
        scrollbar-background-hover: transparent;
        scrollbar-color-active: transparent;
        scrollbar-background-active: transparent;
    }

    /* Session panes. The ContentSwitcher wrapping the transcript must be fully
       transparent to layout: without these it defaults to auto sizing, the
       transcript stops filling the screen and its content width shrinks, so the
       Matrix-rain banner (sized from the TERMINAL width) no longer fits its
       container and every row wraps — which pushed the logo down a row and then
       back up as the rain shifted. Panes are styled as a group so a spawned
       session's transcript looks identical to the root one. */
    #workspace-layout { height: 1fr; width: 100%; }
    #home-header {
        display: none; height: auto; width: 100%;
        padding: 0 1;
        border: solid $accent 65%; background: $background;
    }
    Screen.home #home-header {
        display: block; border: none; border-bottom: solid $border 35%;
        background: $panel;
    }
    Screen.classic-home #home-header {
        display: block; height: 1fr; border: solid $primary 15%;
        padding: 0 2; background: $background;
    }
    Screen.classic-home #workspace-layout { display: none; }
    Screen.classic-home #home-banner-slot { height: 1fr; }
    Screen.classic-home #status-row,
    Screen.classic-home #info-bar { display: none; }
    Screen.classic-home #mode-badge { height: auto; }
    Screen.classic-ui #prompt-dock { padding: 0; background: $background; }
    Screen.classic-ui #prompt-row.normal-mode {
        border: solid $primary 45%; background: $panel; padding: 0;
    }
    Screen.classic-ui #prompt-row.plan-mode { border: solid $primary 60%; }
    Screen.classic-ui #prompt-row.bash-mode { border: solid $accent 60%; }
    Screen.classic-ui #prompt.normal-mode,
    Screen.classic-ui #prompt:focus.normal-mode,
    Screen.classic-ui #prompt-prefix.normal-mode { background: $panel; }
    Screen.classic-ui #prompt { padding: 0; }
    Screen.classic-ui #cmdpalette { border: solid $primary 45%; background: $surface; }
    Screen.classic-ui ChatMessage { border-left: solid $primary 30%; }
    Screen.classic-ui .toolbody,
    Screen.classic-ui #todo-dock,
    Screen.classic-ui #subagents-dock { background: $surface; }
    ModalScreen.classic-ui #modal-box,
    ModalScreen.classic-ui #reference-shell {
        border: solid $primary 50%; background: $background;
    }
    ModalScreen.classic-ui Input,
    ModalScreen.classic-ui OptionList,
    ModalScreen.classic-ui SelectCurrent {
        border: solid $primary 30%; background: $surface;
    }
    ModalScreen.classic-ui Button {
        border: solid $primary 35%; background: $panel; color: $text;
    }
    ModalScreen.classic-ui Button:focus,
    ModalScreen.classic-ui Input:focus,
    ModalScreen.classic-ui OptionList:focus { border: solid $primary; }
    ModalScreen.classic-ui Button:hover { background: $primary 20%; }
    ModalScreen.classic-ui Button:disabled { opacity: 50%; color: $text-muted; }
    Screen.classic-home #home-banner-caption { display: none; }
    Screen.classic-home.classic-low #home-header { display: none; }
    #home-banner-slot { height: auto; }
    #home-banner-caption { height: 1; color: $accent; text-align: center; text-style: bold; }
    #home-left, #home-right {
        display: none; height: 1fr; margin: 0 1;
        border: solid $accent 50%; background: $surface;
        scrollbar-gutter: auto;
    }
    Screen.home #home-left {
        display: block; width: 26; padding: 1; border: none; background: $surface;
    }
    Screen.home #home-right {
        display: block; width: 34; padding: 0; border: none; background: transparent;
    }
    #conversation-column { width: 1fr; height: 1fr; min-width: 0; }
    #home-tab, #home-intro, #home-actions { display: none; }
    Screen.home #home-tab {
        display: block; height: 3; margin: 0 2; padding: 1 0 0 0;
        color: $text-muted; text-style: none;
    }
    Screen.home #home-intro {
        display: block; height: 4; margin: 0 2; padding: 0;
        color: $text; background: transparent;
    }
    #home-activity { display: none; }
    Screen.home #home-activity {
        display: block; height: 2; margin: 0 2; padding: 0;
        border: none; color: $success;
    }
    Screen.home #home-actions {
        display: block; layout: grid; grid-size: 2 2; grid-columns: 1fr 1fr;
        grid-rows: 4 4; grid-gutter: 1; height: 9; margin: 0 2 1 2;
    }
    Screen.home #conversation-column { border: none; background: $background; }
    Screen.home #panes { min-height: 0; }
    .home-card { height: auto; margin: 0 0 1 0; padding: 1;
        border: none; border-top: solid $border 35%; background: $surface; color: $text; }
    .home-card-title { color: $accent; text-style: bold; height: 1; }
    .home-section { margin-top: 1; border-top: solid $border 35%; height: 2; }
    .home-side-detail { height: 1; color: $text-muted;
        overflow-x: hidden; text-overflow: ellipsis; }
    .home-nav { width: 100%; height: 2; min-height: 2; min-width: 0;
        padding: 0 1; margin: 0; border: none; background: transparent;
        color: $text; content-align: left middle; text-align: left; text-style: none; }
    .home-nav:hover, .home-nav:focus { background: $accent 15%; color: $accent;
        border-left: solid $accent; padding-left: 0; }
    #home-nav-chat { background: $accent 12%; color: $accent; text-style: bold;
        border-left: solid $accent; padding-left: 0; }
    .home-action { width: 1fr; height: 4; min-height: 4; min-width: 0;
        margin: 0; border: round $border 45%; padding: 0 1;
        background: $surface; color: $text; content-align: left middle; text-style: none; }
    .home-action:hover, .home-action:focus { background: $accent 12%; color: $accent;
        border: round $accent; text-style: bold; }
    Screen.dashboard-ui #prompt-row.normal-mode {
        border: round $border 65%; padding: 1 0; background: $panel;
    }
    Screen.dashboard-ui #prompt-row.normal-mode:focus-within { border: round $accent 60%; }
    /* The focus glow must not mask a state's own border. */
    Screen.dashboard-ui #prompt-row.auto-approve-mode.normal-mode:focus-within {
        border: round $warning 85%;
    }
    Screen.prime-mode.dashboard-ui #prompt-row.prime-composer.normal-mode:focus-within {
        border: round $accent;
    }
    Screen.dashboard-ui #prompt.normal-mode,
    Screen.dashboard-ui #prompt:focus.normal-mode,
    Screen.dashboard-ui #prompt-prefix.normal-mode { background: $panel; }
    Screen.dashboard-ui #cmdpalette { border: round $border 65%; background: $surface; }
    Screen.dashboard-ui #todo-dock,
    Screen.dashboard-ui #subagents-dock { background: $surface; border: round $border 40%; }
    ModalScreen.dashboard-ui #modal-box,
    ModalScreen.dashboard-ui #reference-shell { border: round $border 65%; }
    Screen.home #prompt-dock { margin-left: 0; margin-right: 0; }
    Screen.home.dashboard-narrow #home-right { display: none; }
    Screen.home.dashboard-narrow #home-activity { display: none; }
    Screen.home.dashboard-compact #home-left { display: none; }
    Screen.home.short #home-header { display: none; }
    Screen.home.short #home-actions { display: none; }
    Screen.home.dashboard-low #home-header,
    Screen.home.dashboard-low #home-actions { display: none; }
    #home-style-header, #home-composer-meta, #home-shortcuts { display: none; }
    /* The centered hero blends with the app background (the OpenCode look):
       no visible card, only the prompt block keeps the panel tint. */
    #home-style-header { height: auto; width: 100%; padding: 1 2; background: transparent; }
    #home-style-art, #home-style-details, #home-style-tip { height: auto; }
    #home-style-details { color: $text-muted; margin-top: 1; }
    #home-style-tip { color: $text-muted; margin-top: 1; }
    Screen.styled-home #home-style-header { display: block; }
    Screen.styled-home #workspace-layout,
    Screen.styled-home #status-row,
    Screen.styled-home #info-bar,
    Screen.styled-home #mode-badge { display: none; }
    Screen.styled-home #prompt-dock { background: transparent; padding: 0 2 1 2; }
    Screen.styled-home #prompt-row.normal-mode {
        border: none; padding: 1 0; background: $panel;
    }
    Screen.styled-home #prompt.normal-mode,
    Screen.styled-home #prompt:focus.normal-mode { background: $panel; }
    Screen.styled-home #home-composer-meta {
        display: block; height: 1; padding: 0 1;
        background: $panel; color: $text-muted;
        overflow-x: hidden; text-overflow: ellipsis;
    }
    Screen.styled-home #home-shortcuts {
        display: block; height: 1; margin-top: 1; padding: 0 1;
        color: $text-muted; overflow-x: hidden; text-overflow: ellipsis;
    }
    Screen.styled-home.short #home-composer-meta,
    Screen.styled-home.short #home-shortcuts { display: none; }
    Screen.short #oracle-panel { max-height: 4; overflow-y: auto; }
    Screen.centered-home { align: center middle; }
    Screen.centered-home #home-style-header {
        width: 76; max-width: 94%; padding: 0 0 1 0;
    }
    Screen.centered-home #home-style-art,
    Screen.centered-home #home-style-details,
    Screen.centered-home #home-style-tip { text-align: center; }
    Screen.centered-home #prompt-dock {
        dock: none; width: 76; max-width: 94%; padding: 0;
    }
    Screen.centered-home #cmdpalette {
        dock: none; layer: default; width: 76; max-width: 94%;
        margin-bottom: 0; max-height: 24vh;
    }
    Screen.banner-home #home-style-header { padding: 1 2 0 2; }
    Screen.banner-home #home-style-tip { margin-top: 2; }
    Screen.minimal-home #home-style-header { padding: 1 2; }
    Screen.minimal-home #home-style-details { margin-top: 2; }
    Screen.minimal-home #home-style-tip { display: none; }
    Screen.styled-home.short #home-style-art,
    Screen.styled-home.short #home-style-tip { display: none; }
    Screen.styled-home.short #home-style-details { margin-top: 0; }
    Screen.styled-home.short #home-style-header { padding: 0 1 1 1; }
    Screen.styled-home.short #prompt-dock { padding: 0 1; }
    /* Banner and Minimal keep their visual language throughout a conversation. */
    #conversation-style-heading { display: none; }
    Screen.conversation-style #conversation-style-heading {
        display: block; height: 1; padding: 0 2;
        color: $text-muted; overflow-x: hidden; text-overflow: ellipsis;
    }
    Screen.conversation-style #prompt-dock { background: $background; padding: 0 2; }
    Screen.conversation-style #info-bar { height: 1; background: $background; }
    Screen.conversation-style .info-col { height: 1; }
    Screen.conversation-style .info-label { display: none; }
    Screen.conversation-style #col-workspace { width: 1fr; }
    Screen.conversation-style #col-model { width: 2fr; }
    Screen.conversation-style #col-branch { width: 12; }
    Screen.conversation-style #col-sandbox { width: 14; }
    Screen.conversation-style #col-session { width: 24; }
    Screen.conversation-style #col-artifacts { width: 12; }
    Screen.conversation-style #mode-badge { height: auto; }
    Screen.conversation-style #home-shortcuts {
        display: block; height: 1; margin-top: 1; padding: 0 1;
        color: $text-muted; overflow-x: hidden; text-overflow: ellipsis;
    }
    Screen.conversation-style #tasks-bar { background: transparent; padding: 0 1; }
    Screen.conversation-style ChatMessage,
    Screen.conversation-style ChatMessage.user {
        background: transparent; border: none;
    }
    Screen.conversation-style ChatMessage > .role { color: $accent; }
    Screen.conversation-style ChatMessage.reason { color: $text-muted; }
    Screen.conversation-style #transcript > .subagent,
    Screen.conversation-style #transcript > .logline,
    Screen.conversation-style #transcript > .nova-event,
    Screen.conversation-style .btw-card,
    Screen.conversation-style .compact-card,
    Screen.conversation-style .bgshell-card,
    Screen.conversation-style .bgagent-card {
        background: transparent; padding: 0 1;
    }
    Screen.conversation-style .collapsible--title { background: transparent; }
    Screen.conversation-style .terminal-log,
    Screen.conversation-style .bgagent-log,
    Screen.conversation-style .bgshell-log {
        border: none; background: transparent; padding: 0 1;
    }
    Screen.conversation-style #subagents-dock,
    Screen.conversation-style #subagents-dock:hover,
    Screen.conversation-style #question-dock,
    Screen.conversation-style #todo-dock,
    Screen.conversation-style #todo-dock:hover {
        border: none; background: transparent; padding: 0 1;
    }
    Screen.conversation-style EmbeddedTerminal { background: transparent; padding: 0 1; }
    Screen.conversation-style #term-header { background: transparent; border: none; }
    Screen.conversation-style #term-log {
        background: transparent; border: none; margin: 0; padding: 0 1;
    }
    Screen.conversation-style #term-input-container { border: none; }
    Screen.conversation-style #cmdpalette { border: round $border 50%; background: $surface; }
    Screen.minimal-ui #cmdpalette { border: none; }
    Screen.conversation-style .preview-box,
    Screen.conversation-style #context-hero,
    Screen.conversation-style #update-status,
    Screen.conversation-style #update-command,
    Screen.conversation-style .reference-details,
    Screen.conversation-style #preview-task {
        border: none; background: transparent;
    }
    Screen.conversation-style #prompt.normal-mode,
    Screen.conversation-style #prompt:focus.normal-mode {
        background: $background;
    }
    Screen.banner-ui #panes > VerticalScroll { padding: 1 3; }
    Screen.banner-ui ChatMessage { padding: 0; margin: 1 0; }
    Screen.banner-ui #prompt-row.normal-mode {
        border: round $border 50%; padding: 0; background: $background;
    }
    Screen.banner-ui #prompt-prefix.normal-mode { background: $background; }
    Screen.centered-ui #prompt-row.normal-mode {
        border: round $border 60%; background: $panel; padding: 1 0;
    }
    Screen.centered-ui #prompt.normal-mode,
    Screen.centered-ui #prompt:focus.normal-mode,
    Screen.centered-ui #prompt-prefix.normal-mode { background: $panel; }
    Screen.centered-ui #prompt-dock { padding: 0 2; }
    Screen.centered-home #prompt-dock { padding: 0; }
    Screen.centered-ui #cmdpalette { border: round $border 60%; background: $panel; }
    Screen.centered-ui ChatMessage.user { background: $panel; border: none; }
    ModalScreen.centered-ui #modal-box,
    ModalScreen.centered-ui #reference-shell {
        border: round $border 60%; background: $panel;
    }
    ModalScreen.centered-ui Input,
    ModalScreen.centered-ui OptionList,
    ModalScreen.centered-ui SelectCurrent {
        border: round $border 60%; background: $surface;
    }
    ModalScreen.centered-ui Button {
        border: round $border 60%; background: $surface; color: $text;
    }
    ModalScreen.centered-ui Button:focus,
    ModalScreen.centered-ui Input:focus,
    ModalScreen.centered-ui OptionList:focus { border: round $accent; }
    ModalScreen.centered-ui Button:hover { background: $accent 20%; }
    ModalScreen.centered-ui Button:disabled { opacity: 50%; color: $text-muted; }
    Screen.banner-ui #transcript > .tool { padding: 0; }
    Screen.minimal-ui #panes > VerticalScroll { padding: 0 2; }
    Screen.minimal-ui ChatMessage { padding: 0 1; margin: 0 0 1 0; }
    Screen.minimal-ui ChatMessage > .role { color: $text-muted; }
    Screen.minimal-ui #prompt-row.normal-mode {
        border: none; padding: 1 0; background: $panel;
    }
    Screen.minimal-ui #prompt.normal-mode,
    Screen.minimal-ui #prompt:focus.normal-mode { background: $panel; }
    Screen.minimal-ui #transcript > .tool { padding: 0 1; margin: 0; }
    Screen.minimal-ui .toolbody { padding: 0 1; }
    Screen.conversation-style.short #prompt-dock { padding: 0 1; }
    ModalScreen.conversation-style #modal-box,
    ModalScreen.conversation-style #reference-shell,
    ModalScreen.conversation-style #signin-options,
    ModalScreen.conversation-style #google-setup {
        border: round $border 50%; background: $background; padding: 1 2;
    }
    ModalScreen.minimal-ui #modal-box,
    ModalScreen.minimal-ui #reference-shell,
    ModalScreen.minimal-ui #signin-options,
    ModalScreen.minimal-ui #google-setup { border: none; background: $surface; }
    ModalScreen.banner-ui #modal-title { color: $accent; }
    ModalScreen.minimal-ui #modal-title { color: $text; text-style: bold; }
    ModalScreen.conversation-style { background: $background 85%; }
    ModalScreen.conversation-style OptionList,
    ModalScreen.conversation-style OptionList:focus,
    ModalScreen.conversation-style SelectionList,
    ModalScreen.conversation-style SelectionList:focus {
        border: none; background: transparent;
    }
    ModalScreen.conversation-style .option-list--option { background: transparent; }
    ModalScreen.conversation-style .option-list--option-highlighted {
        background: $accent 16%; color: $text; text-style: bold;
    }
    ModalScreen.conversation-style .option-list--option-hover-highlighted {
        background: $accent 10%; color: $text;
    }
    ModalScreen.conversation-style Tab { background: transparent; color: $text-muted; }
    ModalScreen.conversation-style Tab.-active { color: $accent; text-style: bold; }
    ModalScreen.conversation-style Underline { background: transparent; color: $border; }
    ModalScreen.conversation-style #modal-buttons { align-horizontal: right; }
    ModalScreen.conversation-style Button { border: none; background: $panel; color: $text; }
    ModalScreen.conversation-style Button.-primary { background: $accent 16%; color: $accent; }
    ModalScreen.conversation-style Button.-error { background: $error 16%; color: $error; }
    ModalScreen.conversation-style Button.-success { background: $success 16%; color: $success; }
    ModalScreen.conversation-style Button:hover,
    ModalScreen.conversation-style Button:focus { background: $accent 24%; text-style: bold; }
    ModalScreen.conversation-style Switch,
    ModalScreen.conversation-style Switch:focus {
        height: 1; border: none; padding: 0 1; background: transparent;
    }
    ModalScreen.conversation-style Switch:focus { background: $accent 12%; }
    ModalScreen.conversation-style Input { border: round $border 40%; background: transparent; }
    ModalScreen.conversation-style Input:focus { border: round $accent; }
    ModalScreen.minimal-ui Input { border: none; background: $panel; height: 1; padding: 0 1; }
    ModalScreen.minimal-ui Input:focus { border: none; background: $accent 12%; }
    ModalScreen.conversation-style SelectCurrent { border: none; background: $panel; }
    ModalScreen.conversation-style Select:focus > SelectCurrent { background: $accent 12%; }
    ModalScreen.conversation-style #model-options,
    ModalScreen.conversation-style #auth-list,
    ModalScreen.conversation-style #tool-list,
    ModalScreen.conversation-style #tasks-list {
        border: none; background: transparent;
    }
    #panes { height: 1fr; width: 1fr; }
    #panes > VerticalScroll { height: 1fr; width: 100%; padding: 1 2; }
    /* Keep a new-session action available even with one session.
       Height MUST be explicit: the Tabs widget's inner tabs-scroll is height:1fr,
       and a 1fr child inside an `auto` parent expands to the whole screen — the
       tab bar then ate ~30 rows and crushed #panes (every session pane, root
       included) to a 1-row sliver, so nothing rendered once the bar appeared. */
    #session-tab-bar { dock: top; height: 3; width: 100%; background: $panel; }
    #session-tabs { height: 3; width: 1fr; background: $panel; }
    #new-session {
        width: 3; min-width: 3; height: 1; min-height: 1;
        padding: 0; margin: 0; border: none;
    }
    #transcript { height: 1fr; padding: 1 2; }
    /* No accent bar: the background and padding already mark the card, and the
       dispatch title carries the subagent's own colour. */
    #transcript > .subagent {
        padding: 0 2;
        margin: 1 0; background: $surface;
    }
    #transcript > .tool { color: $warning; padding: 0 2; margin: 1 0; background: $background; }
    TranscriptScroll CodeModePanel.tool {
        color: $warning; margin: 0 0 1 0; padding: 0; background: transparent;
    }
    .toolbody { color: $text-muted; margin: 0; height: auto; }
    .terminal-log {
        /* Scale with terminal height; floor at the old fixed 5 rows so small
           windows are never worse, grow up to 16 on tall windows. */
        height: 25vh;
        min-height: 5;
        max-height: 16;
        background: $boost;
        border: round $border;
        margin: 0 0;
        padding: 0 1;
        scrollbar-gutter: stable;
    }
    CodeModePanel .terminal-log {
        height: auto; min-height: 0; border: none;
        background: transparent; padding: 0; scrollbar-gutter: auto;
    }
    #tool-group-log, #subagent-log {
        display: none;
    }
    #tool-group-log.active, #subagent-log.active {
        display: block;
    }
    #transcript > .logline {
        height: auto; padding: 0 2;
        background: $surface; margin: 1 0;
    }
    /* /council plan cards draw their own border; no log-line band behind them. */
    #transcript > .council-plan { height: auto; margin: 1 0 0 0; }
    #transcript > .ralph-status {
        height: auto; border-left: none;
        padding: 0 2; margin: 1 0; background: $surface;
    }
    #transcript > .nova-event {
        height: auto; padding: 0 2;
        background: $surface; margin: 1 0;
        border-left: none;
    }
    #transcript > .nova-event.nova-review-start {
        border-left: none;
    }
    #transcript > .nova-event.nova-review-complete {
        border-left: none;
    }
    #transcript > .nova-event.nova-skill-refinement {
        border-left: none;
    }
    #cmdpalette {
        width: 100%;
        /* Grow the completion list on taller terminals (was a fixed 10 rows). */
        height: auto; max-height: 40vh;
        border: thick $accent; background: $panel;
        padding: 0 1;
        display: none; layer: overlay; dock: bottom;
        margin-bottom: 8;
    }
    /* --- Prompt dock: 3-row bottom section --- */
    #prompt-dock {
        dock: bottom;
        height: auto;
        background: $surface;
    }
    /* --- Status row: activity + context meter on the left, counts flush right.
       The 1fr/auto split is load-bearing: it is the only way a Text can be
       right-aligned here (Rich Text has no right-align of its own). --- */
    #status-row {
        height: 1;
        background: $background;
        padding: 0 2;
    }
    #prompt-hint-bar {
        width: 1fr;
        height: 1;
        background: $background;
        color: $text-muted;
        /* Truncate at the edge rather than colliding with the right-docked
           counts: the status Text is long and its right end must yield. */
        overflow-x: hidden;
        text-overflow: ellipsis;
    }
    #status-counts {
        width: auto;
        height: 1;
        background: $background;
        color: $text-muted;
        /* A guaranteed gap from the (possibly truncated) status text, so the
           two never read as one run-on line on a mid-width terminal. */
        padding: 0 0 0 2;
    }
    #composer-actions {
        layout: grid;
        grid-size: 8 1;
        grid-columns: 16 8 11 8 8 13 10 10;
        grid-rows: 1;
        grid-gutter: 0 1;
        height: 1;
        padding: 0 1;
        background: $surface;
    }
    #composer-actions.wrapped {
        grid-size: 4 2; grid-columns: 1fr 1fr 1fr 1fr; grid-rows: 1 1; height: 2;
    }
    #composer-actions.compact {
        grid-size: 3 3; grid-columns: 1fr 1fr 1fr; grid-rows: 1 1 1; height: 3;
    }
    #composer-gap { display: none; height: 1; }
    #composer-actions.compact #composer-gap { display: block; }
    #composer-actions > Button {
        width: 1fr;
        min-width: 0;
        height: 1;
        min-height: 1;
        padding: 0;
        border: none;
        /* Segmented control: off tabs sit almost flush with the dock, so the
           one that is on (a tinted chip) is what the eye finds. */
        background: $boost 55%;
        color: $text-muted;
    }
    #composer-actions > #agent-toggle { background: $primary 22%; color: $primary; text-style: bold; }
    #composer-actions > #phone-badge { display: none; }
    #composer-actions > #phone-badge.shown { display: block; background: $success 18%; color: $success; text-style: bold; }
    #composer-actions > Button.enabled {
        background: $accent 24%;
        color: $accent;
        text-style: bold;
    }
    #composer-actions > #caveman-toggle.mode-caveman.enabled { background: $warning 18%; color: $warning; }
    #composer-actions > #caveman-toggle.mode-ponytail.enabled { background: $success 18%; color: $success; }
    #composer-actions > Button:disabled, #composer-actions > Button:disabled:hover,
    #composer-actions > #caveman-toggle.mode-caveman.enabled:disabled,
    #composer-actions > #caveman-toggle.mode-ponytail.enabled:disabled {
        background: $surface-lighten-1;
        color: $text-muted;
        text-style: none;
        opacity: 50%;
    }
    #composer-actions > Button:hover {
        background: $boost;
        color: $text;
    }
    #composer-actions > Button:focus, #composer-actions > Button.enabled:hover {
        background: $accent 34%;
        color: $accent;
        text-style: bold;
    }
    #composer-actions > #agent-toggle:focus, #composer-actions > #agent-toggle:hover { background: $primary 32%; }
    #prompt {
        width: 1fr;
        background: $panel; color: $text;
        padding: 0 2;
        /* Grows with the text (multi-line composing, wrapped long lines)
           and stops before it eats the transcript. */
        height: auto; min-height: 1; max-height: 15;
        border: none;
    }
    /* The > chevron prefix for the input. */
    #prompt-prefix {
        width: 3;
        height: 1;
        padding: 0 0 0 1;
        background: $panel;
        color: $accent;
        text-style: bold;
    }
    /* The empty composer's hint: present, never louder than what you type. */
    #prompt .text-area--placeholder { color: $text-muted 75%; text-style: italic; }
    #prompt-row {
        height: auto;
        background: $panel;
        padding: 0;
        /* `solid` (not `tall`): a tall border is drawn with half-block glyphs,
           which render as a noisy dotted line rather than a hairline. */
        border-top: solid $border 35%;
        border-bottom: solid $border 35%;
    }
    /* Lit while you are typing; styles that draw their own composer border
       override this with a more specific rule of their own. */
    #prompt-row.normal-mode:focus-within {
        border-top: solid $accent 50%;
        border-bottom: solid $accent 50%;
    }
    /* BASH mode — magenta, urgent. Theme tokens, so the mode colours follow
       /theme like everything else (they were hardcoded tokyo-night hexes). */
    #prompt.bash-mode {
        background: $accent 12%; color: $text;
    }
    #prompt-row.bash-mode {
        border-top: solid $accent 60%;
        border-bottom: solid $accent 60%;
    }
    #prompt-prefix.bash-mode { color: $accent; background: $accent 12%; }
    /* PLAN mode — blue, calm. */
    #prompt.plan-mode {
        background: $primary 14%; color: $text;
    }
    #prompt-row.plan-mode {
        border-top: solid $primary 60%;
        border-bottom: solid $primary 60%;
    }
    #prompt-prefix.plan-mode { color: $primary; background: $primary 14%; }
    Screen #prompt-row.auto-approve-mode.normal-mode,
    Screen #prompt-row.auto-approve-mode.plan-mode {
        border-top: solid $warning 85%; border-bottom: solid $warning 85%;
        background: $warning 15%;
    }
    Screen #prompt.auto-approve-mode.normal-mode, Screen #prompt.auto-approve-mode.plan-mode,
    Screen #prompt-prefix.auto-approve-mode.normal-mode,
    Screen #prompt-prefix.auto-approve-mode.plan-mode {
        background: $warning 15%; color: $text;
    }
    Screen #prompt-prefix.auto-approve-mode.normal-mode,
    Screen #prompt-prefix.auto-approve-mode.plan-mode { color: $warning; }
    /* Input-mode badge (plan / bash / goal). Sits between the input and the
       info bar; empty in normal mode. Colours come from the theme so the modes
       track /theme instead of carrying tokyo-night hexes. */
    #mode-badge {
        height: 1;
        padding: 0 2;
        background: $background;
        color: $text-muted;
    }
    /* --- Info bar: workspace / branch / sandbox / model / context / artifacts.
       Two decks: a micro-caps label row over a value row, so the values line up
       in columns instead of drifting with each label's width. */
    #info-bar {
        height: 2;
        padding: 0 1;
        background: $background;
    }
    /* Compact composer footer (conversation layouts): session facts, then
       modes. Hidden by default; _refresh_info_bar shows it only where the
       labelled columns are not already on duty (Python drives display so the
       home-style geometry tests keep their exact info-bar sizes). */
    #composer-info, #composer-modes {
        height: 1;
        padding: 0 2;
        background: $background;
    }
    /* Docked todo checklist: sits above the prompt so it stays on screen.
       Auto-height so a short list costs a few rows; max-height clamps a
       long one (real lists run 2-14 items) and scrolls inside itself. */
    /* Inside #prompt-dock (a Vertical), so it takes its own rows above the
       input instead of fighting it for the same bottom-docked rows. */
    #todo-scroll {
        display: none;
        height: auto;
        max-height: 12;
        overflow-x: hidden;
        overflow-y: auto;
    }
    #todo-scroll.active { display: block; }
    #todo-scroll.collapsed { height: 1; min-height: 1; max-height: 1; overflow-y: hidden; }
    #todo-dock {
        display: none;
        height: auto;
        padding: 0 2;
        background: $surface;
        /* No accent bar: the checklist reads as plain transcript chrome. The
           "Todos" word in the header carries the theme color instead. */
    }
    #todo-dock.active { display: block; }
    #todo-dock:hover { background: $boost; }
    /* Collapsed: just the one-line summary header. */
    #todo-dock.collapsed { height: 1; min-height: 1; max-height: 1; overflow-y: hidden; }
    Screen.dashboard-ui #todo-dock.collapsed { border: none; }
    /* --- Dynamic subagents: the fan-out a dispatch spawned, while it runs.
       Above the transcript so a 32-way fan-out stays watchable, and hidden
       entirely until something is in flight. The collapsed state keeps the one
       header line, which is where the counts and the hint live. --- */
    #subagents-dock {
        display: none;
        height: auto;
        max-height: 14;
        overflow-y: auto;
        padding: 0 1;
        margin: 0 2;
        background: $surface;
        border: round $border;
    }
    #subagents-title { color: $accent; text-style: bold; }
    #subagents-dock.active { display: block; }
    #subagents-dock:hover { background: $boost; }
    #subagents-dock.collapsed #subagents-body { display: none; }
    /* --- Question dock: the ask_user_question answer list, docked above the
       input rather than pushed as a modal, so the transcript stays visible and
       the footer keeps one layout. Same show/hide shape as #todo-dock.
       Colour comes from classes, not markup: the option rows are plain Static
       children, so an option containing '[' cannot be parsed as markup. --- */
    #question-dock {
        display: none;
        height: auto;
        padding: 0 2;
        background: $surface;
    }
    #question-dock.active { display: block; }
    #question-context {
        height: auto;
        color: $text-muted;
    }
    #question-text {
        height: auto;
        color: $text;
        padding-bottom: 1;
    }
    /* Clamped so a long question cannot eat the transcript; scrolls inside. */
    #question-options {
        height: auto;
        max-height: 14;
        overflow-y: auto;
    }
    #question-options.hidden { display: none; }
    .question-option { height: auto; }
    /* Selected row: a dark band plus the accent label. No border — the row
       highlight and the colour are the whole affordance.
       $panel, not $boost: $boost resolves to transparent in this app's theme
       (measured #00000000), so a $boost band would be invisible. $panel is the
       next step up from the dock's $surface. */
    .question-option.selected { background: $panel; }
    .question-option .q-label { color: $text; }
    .question-option.selected .q-label {
        color: $accent;
        text-style: bold;
    }
    .question-option .q-desc {
        color: $text-muted;
        padding-left: 4;
    }
    #question-input { display: none; }
    #question-input.active { display: block; }
    /* The legend carries its own two tones via Content spans, so no colour rule
       here — a color: would be overridden by the inline styles anyway. */
    #question-hints {
        height: 1;
    }
    #tasks-bar {
        display: none;
        height: auto;
        padding: 0 1;
        background: $background;
        color: $accent;
    }
    #tasks-bar.active { display: block; }
    /* The centered button is visible only while reading earlier messages. */
    #jump-latest-row {
        display: none;
        height: 1;
        align: center middle;
        background: transparent;
    }
    #jump-latest-row.active { display: block; }
    #jump-latest {
        width: auto;
        height: 1;
        min-height: 1;
        min-width: 0;
        border: none;
        padding: 0 2;
        background: transparent;
        color: $accent;
    }
    #jump-latest:hover { color: $foreground; text-style: bold; }
    .info-col {
        height: 2;
        padding: 0 1;
        width: 1fr;
    }
    /* Micro-caps labels: small, letter-spaced, dim — they read as field names
       rather than as content, so the bold value row below carries the eye. */
    .info-label {
        height: 1;
        color: $text-muted 80%;
        text-style: none;
    }
    /* The accent tick on the first field only: it anchors the start of the
       footer row without turning every label into a competing accent. */
    .info-label.first {
        color: $accent;
    }
    .info-value {
        height: 1;
        text-style: bold;
        /* Ellipsis, not the default `fold`: a folded value wraps onto a second
           row and pushes the value deck out of the 1-row box it must occupy. */
        overflow-x: hidden;
        text-overflow: ellipsis;
    }
    /* Narrow terminals: shed the widest info columns so the rest stay readable
       instead of being squeezed to a few clipped characters. Toggled by
       _apply_responsive_layout adding the `narrow` class to the screen. */
    .narrow #col-workspace, .narrow #col-sandbox { display: none; }
    .compact #col-branch, .compact #col-artifacts { display: none; }
    .tiny #info-bar { display: none; }
    .short #info-bar { display: none; }
    .short #prompt { max-height: 5; }
    .short #todo-scroll { max-height: 4; }
    .short #subagents-dock { max-height: 6; }
    .short #question-options { max-height: 5; }
    .short #cmdpalette { max-height: 30vh; margin-bottom: 3; }
    .short #model-options { max-height: 6; }
    .short #model-decisions { max-height: 7; }
    .tiny #transcript { padding: 0 1; }
    .tiny #prompt { padding: 0 1; max-height: 3; }
    .tiny #prompt-prefix { width: 2; }
    ModalScreen.narrow #modal-box, ModalScreen.compact #modal-box {
        width: 96%; max-width: 110; padding: 1 2;
    }
    ModalScreen.short #modal-box { max-height: 96%; padding: 0 2; }
    .narrow #modal-buttons, .short #modal-buttons,
    .narrow #remember-buttons, .short #remember-buttons {
        layout: grid; grid-size: 2; grid-columns: 1fr 1fr; grid-gutter: 0 1;
    }
    .narrow #modal-buttons Button, .short #modal-buttons Button,
    .narrow #remember-buttons Button, .short #remember-buttons Button {
        width: 1fr; margin: 0;
    }
    ModalScreen.short #modal-buttons Button, ModalScreen.short #remember-buttons Button {
        height: 1; min-height: 1; border: none; padding: 0 1;
    }
    .short .preview-box { max-height: 4; }
    .short #sessions, .short #pick-list, .short #infolist,
    .short #mcp-configured, .short #mcp-presets, .short #plugins,
    .short #cplugins-list, .short #agents-list, .short #servers-list,
    .short #hooks-list, .short #wiki-pages-list, .short #wiki-inbox-list,
    .short #tasks-list {
        max-height: 25%;
    }
    .session-header {
        height: auto;
        padding: 1 2;
        background: $surface;
        align: left middle;
    }
    .session-pill {
        background: $boost;
        border: round $border;
        padding: 0 2;
        margin: 0 1;
        height: auto;
    }
    .pill-model { color: $primary; }
    .pill-sandbox { color: $success; }
    .pill-memory { color: $accent; }
    .breadcrumb { color: $text-muted; }
    Screen > .modal-backdrop { background: $surface 50%; }
    /* Every modal centers its box and dims the backdrop. */
    ModalScreen { align: center middle; background: $surface 50%; }
    /* Approval body scrolls within bounds so the choices never get clipped. */
    #modal-body-scroll { height: auto; max-height: 55%; scrollbar-gutter: stable; }
    #choices {
        height: auto; max-height: 8; margin-top: 1;
        border: round $accent; background: $boost;
    }
    #choices:focus { border: round $warning; }
    #modal-box {
        width: 80%; max-width: 110; height: auto; max-height: 90%;
        border: thick $accent; background: $surface;
        padding: 1 4; layer: overlay;
        overflow-y: auto; scrollbar-gutter: stable;
    }
    #modal-title { margin-bottom: 1; padding: 0 0; color: $accent; }
    /* The live task list owns the space left by its header and hints. */
    BackgroundTasksScreen #modal-box {
        width: 94%; height: 90%; max-height: 96%; padding: 1 2;
    }
    BackgroundTasksScreen.short #modal-box, BackgroundTasksScreen.tasks-short #modal-box {
        height: 96%; padding: 0 1;
    }
    BackgroundTasksScreen #modal-title { height: auto; margin-bottom: 0; }
    BackgroundTasksScreen #tasks-list, BackgroundTasksScreen.short #tasks-list {
        height: 1fr; min-height: 3; max-height: 100%; padding: 0 1;
        overflow-y: auto; scrollbar-gutter: stable;
    }
    BackgroundTasksScreen #tasks-hint { height: auto; max-height: 3; }
    BackgroundTasksScreen.tasks-short #tasks-hint { max-height: 1; }
    #modal-body { padding: 0 0; }
    #modal-choices { dock: bottom; height: auto; }
    #modal-choices #modal-hint { height: auto; }
    /* Long lists scroll inside the box instead of overflowing the screen.
       The cap is ABSOLUTE on purpose: `max-height: 40%` resolves against this
       auto-height modal, and an indefinite parent collapses an OptionList to
       zero content rows — the modal rendered as an empty bordered strip with
       no options at all (the "empty /sessions picker"). `height: auto` with a
       definite cap sizes short lists to their content and still bounds long
       ones with an internal scroll. */
    #sessions, #pick-list, #infolist, #mcp-configured, #mcp-presets, #plugins, #cplugins-list, #agents-list, #skills-list, #servers-list, #hooks-list, #wiki-pages-list, #wiki-inbox-list, #tasks-list {
        height: auto; max-height: 16;
        padding: 0 2;
    }
    #wiki-tab-buttons {
        height: auto;
        margin-bottom: 1;
    }
    #wiki-tab-buttons Button {
        margin-right: 1;
    }
    #pages-container, #inbox-container {
        height: auto;
    }
    #pages-header, #inbox-header {
        margin-bottom: 0;
    }
    .preview-box {
        background: $boost;
        border: round $accent 50%;
        padding: 1 2;
        margin-top: 1;
        margin-bottom: 1;
        height: auto;
        max-height: 12;
        scrollbar-gutter: stable;
        overflow-y: scroll;
    }
    /* The /model picker list sits ABOVE the free-text field and the
       Switch/Cancel buttons, so it gets a bounded height and its own scroll —
       otherwise a long list pushes the buttons out of the modal and they can't
       be clicked. Kept in sync with the reference layout's 16-row cap. */
    /* Height MUST be explicit, for the reason spelled out on #session-tabs above:
       the Tabs widget's inner tabs-scroll is height:1fr, and a 1fr child inside
       this box's `height: auto` grows to the whole box. Measured: the bar took 32
       of the modal's 36 rows and pushed the filter, the list, the free-text field
       and the Switch/Cancel buttons clean out of view, so /model rendered as a
       titled empty frame with a working-looking tab bar at the top of it. */
    #model-tabs { height: 2; width: 100%; margin-bottom: 1; }
    #model-options {
        /* 16 was the cap while the list was the only thing above the free-text
           field; the tab bar spends 3 rows of the same budget (2 + margin), so it
           drops to 13 rather than pushing Switch/Cancel past the bottom of a
           short terminal. Measured at 120x40: at 16 the buttons were clipped by
           the box's `max-height: 90%`, at 13 they are inside it. */
        height: auto; max-height: 13;
        border: round $accent 50%; margin-bottom: 1;
        scrollbar-gutter: stable;
    }
    #model-filter { margin-bottom: 1; }
    #model-custom-row { height: auto; }
    #model-provider { width: 28; }
    #model-custom-row > #model { width: 1fr; }
    #modelinfo { height: auto; color: $text-muted; margin-bottom: 1; }
    #model-hint { padding: 0 1; color: $text-muted; }
    /* /auth: the provider list must scroll rather than push the buttons off a
       short terminal. */
    #auth-list {
        height: auto; max-height: 16;
        border: round $accent 50%; margin-bottom: 1;
        scrollbar-gutter: stable;
    }
    #auth-desc { height: auto; color: $text-muted; margin-bottom: 1; }
    #auth-hint { padding: 0 1; color: $text-muted; }
    #auth-error { padding: 0 1; height: auto; }
    #auth-endpoint-label { margin-top: 1; }
    #theme-list { height: auto; min-height: 3; max-height: 12; }
    #theme-hint { height: auto; }
    #modal-buttons, #remember-buttons {
        dock: bottom;
        height: auto; align: center middle;
        margin-top: 1; padding: 0 0;
    }
    #modal-buttons Button, #remember-buttons Button { margin: 0 1; }
    HooksScreen #modal-buttons {
        layout: grid; grid-size: 3; grid-columns: 1fr 1fr 1fr; grid-gutter: 0 1;
    }
    #modal-hint { padding: 0 1; color: $text-muted; }
    Collapsible { margin: 0; }
    Collapsible > .collapsible--title { padding: 0 1; background: $surface; }
    /* The condensed tool group reads as plain transcript, not a raised card:
       its background matches the screen's, and it must not shift color on hover
       or when focus lands inside it (Collapsible's default :focus-within tint,
       and CollapsibleTitle's own :hover/:focus backgrounds). */
    #transcript > .tool, #transcript > .tool > CollapsibleTitle {
        background: $background;
    }
    #transcript > .tool:hover, #transcript > .tool:focus-within {
        background: $background;
        background-tint: transparent;
    }
    #transcript > .tool > CollapsibleTitle:hover,
    #transcript > .tool > CollapsibleTitle:focus {
        background: $background;
        color: $warning;
    }
    .btw-card { margin: 1 0; border-left: none; }
    .btw-card > .collapsible--title { color: $accent-muted; background: $surface; }
    .btw-body { padding: 0 2; color: $text-muted; }
    /* Compaction is housekeeping, not conversation: a quiet one-line card that
       expands for the stats and summary. Muted so it recedes in the transcript. */
    .compact-card { margin: 1 0; border-left: none; }
    .compact-card > .collapsible--title {
        color: $success-muted;
        background: $surface;
    }
    .compact-body { padding: 0 2; color: $text-muted; }
    .bgshell-card { margin: 1 0; border-left: none; }
    .bgshell-card > .collapsible--title { color: $warning; background: $surface; }
    /* Sized to its output, like the agent card: a command that prints nothing
       (`code .`) used to reserve 30vh for an empty log, inside a body that
       stretched the card to the full transcript height. */
    .bgshell-log {
        height: auto; max-height: 22;
        border: none; background: $surface;
        padding: 0 1;
    }
    .bgshell-card Contents > Vertical { height: auto; }
    /* Inline interactive command: a compact terminal with a persistent view cue. */
    .bash-inline {
        height: auto; margin: 1 0 0 0; background: $surface;
    }
    .bash-inline-head {
        width: 1fr; background: $panel; padding: 0 1;
    }
    .bash-inline-hint {
        width: 1fr; color: $text-muted; background: $panel; padding: 0 1;
    }
    .bash-inline-log {
        height: auto; max-height: 22;
        border: none; background: transparent; padding: 0;
    }
    .bash-terminal {
        height: auto; max-height: 18; width: 1fr; overflow: hidden;
        border: round $border; background: $boost; padding: 0 1;
    }
    .bash-terminal:focus { border: round $accent; }
    /* The agent card emits discrete progress lines, not a firehose of command
       output, so it sizes to its content instead of reserving 30vh. Capped so a
       long run cannot swallow the transcript. */
    .bgagent-card {
        margin: 1 0;
        border-left: none;
        background: $surface;
    }
    .bgagent-card > .collapsible--title {
        color: $success;
        background: $surface;
        text-style: bold;
    }
    .bgagent-log {
        height: auto; max-height: 14;
        border: none; background: $surface;
        padding: 0 1;
    }
    /* The Collapsible body is a Vertical that defaults to 1fr, which would
       stretch the card to the full transcript height. Size it to the log.
       (The Vertical sits inside the Collapsible's Contents wrapper.) */
    .bgagent-card Contents > Vertical { height: auto; }
    .bgagent-done > .collapsible--title { color: $success; }
    .bgagent-failed > .collapsible--title { color: $error; }
    /* No reserved scrollbar column: the bar is hidden (see the transparent
       scrollbar colors above), so keeping the gutter would waste 2 columns and
       stop the home banner's rain from reaching the right edge. */
    VerticalScroll { scrollbar-gutter: auto; }
    #remote-status-container {
        height: auto; max-height: 12;
        background: $boost;
        border: round $accent;
        padding: 0 1;
        margin-bottom: 1;
    }
    #remote-section-title {
        margin-top: 1;
        margin-bottom: 0;
        color: $text;
        text-style: bold;
    }
    """
        + RESUME_CSS
    )

    BINDINGS = [
        Binding("ctrl+shift+r", "rooms", "Project rooms"),
        Binding("ctrl+shift+backspace", "ui_reset", "Restore UI", priority=True),
        *[
            Binding(f"f{i}", f"harness_key('f{i}')", show=False, priority=True)
            for i in range(6, 13)
        ],
        ("ctrl+q", "quit", "Quit"),
        # ctrl+c copies the current text selection if there is one, else quits.
        # Textual captures the mouse, so the terminal's native copy doesn't work
        # in the transcript — this restores select-then-copy while keeping the
        # familiar ctrl+c-to-quit when nothing is selected. ctrl+q always quits.
        ("ctrl+c", "copy_or_quit", "Copy / Quit"),
        ("ctrl+t", "toggle_terminal", "Terminal"),
        Binding("ctrl+b", "run_background", "Background", priority=True),
        ("ctrl+g", "voice_talk", "Talk"),
        ("ctrl+l", "voice_toggle", "Listen"),
        ("escape", "cancel_turn", "Cancel"),
        # Parallel sessions. alt+… chords are used because ctrl+a/e/k/u/w are
        # shadowed by Textual's Input editing bindings while #prompt has focus
        # (the normal state).
        ("alt+t", "toggle_todos", "Todos"),
        ("ctrl+o", "toggle_expand", "Expand output"),
        Binding("shift+tab", "cycle_edit_mode", "Edit mode", show=False, priority=True),
        ("alt+s", "toggle_subagents", "Subagents"),
        ("ctrl+end", "jump_latest", "Jump to latest"),
        ("ctrl+n", "new_session", "New session"),
        ("alt+right", "next_session", "Next session"),
        ("alt+left", "prev_session", "Prev session"),
        *[(f"alt+{i}", f"goto_session({i})", f"Session {i}") for i in range(1, 10)],
    ]

    def __init__(
        self,
        *,
        agent,
        assistant_id,
        session_state,
        backend,
        token_tracker,
        image_tracker,
        model_name,
        model_provider: str | None = None,
        session_manager=None,
        restored_messages=None,
        sandbox_id: str | None = None,
        sandbox_type: str | None = None,
        sandbox_meta: dict | None = None,
    ) -> None:
        super().__init__()
        self.stylesheet = _WarmStylesheet(variables=self.stylesheet._variables)
        self.agent = agent
        self.assistant_id = assistant_id
        self._question_future: asyncio.Future | None = None
        self._submit_on_enter = True
        self._autocomplete_enabled = True
        self._low_resource_mode = False
        self._home_animations_enabled = True
        from novacode_cli.tui.animation_rate import DEFAULT_ANIMATION_FPS

        self._animation_fps = DEFAULT_ANIMATION_FPS
        self._animate_matrix_rain = False
        self._home_dashboard_enabled = True
        self._home_style = "dashboard"
        from novacode_cli.tui.statusline import DEFAULT_FIELDS

        self._statusline_fields = DEFAULT_FIELDS
        self._reasoning_effort = None
        self._status_branch = "—"
        self.session_state = session_state
        # Self-planning approvals use the same clean-thread handoff as `/plan`.
        # Headless and remote runners keep their existing caller-specific flow.
        self.session_state.plan_execution_handoff = True
        self.backend = backend
        self.token_tracker = token_tracker
        self.image_tracker = image_tracker
        # Collapses large pastes into [paste #N +M lines] placeholders; resolved
        # back to full text on submit. Shared helpers with the legacy input.
        self.paste_tracker = PasteTracker()
        self.model_name = model_name or "unknown"
        self._routed_model_name: str | None = None
        try:
            from novacode_cli.config.nova_config import NovaConfig

            config = NovaConfig()
            self._router_mode_enabled = config.get_router_enabled()
            from novacode_cli.tui.statusline import selected_fields

            self._statusline_fields = selected_fields(config.get("statusline_fields"))
            self._reasoning_effort = config.get("reasoning_effort")
        except Exception:  # noqa: BLE001 — the footer must not block app startup
            self._router_mode_enabled = False
        # Provider of the live model, recorded on save so a resume can rebuild
        # the exact model instead of falling back to the global config. Derived
        # from the same precedence chain that built the model; kept in sync by
        # the model-switch path. None means "unknown", which resume treats as
        # "nothing to restore".
        #
        # A RESUMED session passes its own provider in: the global config still
        # describes whatever was last selected, which need not be this session's
        # model. Deriving from the global config here would then re-record the
        # wrong provider on the very next save and quietly lose the session's
        # model for good.
        if model_provider:
            self._model_provider: str | None = model_provider
        else:
            try:
                from novacode_cli.utils.model_info import get_current_provider

                self._model_provider = get_current_provider()
            except Exception:  # noqa: BLE001 — never block app construction
                self._model_provider = None
        self.session_manager = session_manager
        self._session_save_lock = asyncio.Lock()
        self._autosave_running = False
        # Sandbox identity for session persistence (so --continue can reconnect).
        self._sandbox_id = sandbox_id
        self._sandbox_type = sandbox_type
        self._sandbox_meta = sandbox_meta
        # Prior conversation turns to replay into the transcript on resume.
        self._restored_messages = list(restored_messages or [])
        self._replaying = False  # True while _replay_history renders
        self._seen: set[str] = set()
        self._speech_lock = asyncio.Lock()
        # Ropes, not plain strings: both accumulate one fragment per model delta,
        # and an attribute-level `+=` is quadratic (see the _live_buf property).
        self._live_buf_parts: list[str] = []
        self._reasoning_buf_parts: list[str] = []
        self._stream_msg: ChatMessage | None = None  # in-progress Nova answer widget
        self._reason_msg: ChatMessage | None = None  # in-progress reasoning widget
        self._reasoning_started_at: float | None = None
        self._current_assistant_id: str | None = None
        # Streaming coalescing: deltas append to the buffers above, but the widget
        # is only repainted on a 100ms timer (see _schedule_stream_flush) so a fast
        # token stream doesn't trigger a full re-render + scroll per token. The
        # first fragment of a stream paints immediately instead of waiting it out.
        self._stream_flush_scheduled = False
        # Transcript pruning is coalesced onto a zero-delay timer: a burst of
        # mounts/log lines produces ONE prune instead of one per widget (see
        # _schedule_prune).
        self._prune_scheduled = False
        # "Follow the tail" intent: True while the user wants new content to
        # auto-scroll into view. It is NOT the same as being geometrically at the
        # bottom — content growth raises max_scroll_y without the user moving, so
        # geometry alone cannot tell "the user scrolled away" from "the answer got
        # longer". Only a scroll that moves the viewport *up* clears this flag;
        # reaching the bottom (or clicking jump-to-latest) sets it again.
        self._follow_tail = True
        # Last label rendered into #jump-latest. _update_jump_latest runs on every
        # scroll event and every ~100ms streaming flush, so re-rendering the same
        # text would churn the footer layout ~10x/sec while thinking streams.
        self._jump_latest_label = ""
        # Cached singleton widget refs (resolved once in on_mount) to avoid a
        # query_one DOM walk on every delta / keystroke / status tick.
        self._w_cache: dict[str, Any] = {}
        # call_id -> (collapsible, body Static, base title) for open tool calls
        self._tool_components: dict[str, tuple[Collapsible, Static | None, str]] = {}
        # fallback for tool calls that arrive without an id
        self._last_tool: tuple[Collapsible, Static | None, str] | None = None
        # Condensed tool view: a run of consecutive tool calls collapses into a
        # single "tool group" panel (one compact line per tool) instead of one
        # Collapsible per call, so a burst of tools doesn't flood the chat.
        self._tool_group: Collapsible | None = None
        self._tool_group_body: Vertical | None = None
        self._tool_group_entries: list[dict] = []  # per-tool {base, mark, detail, error}
        self._tool_group_lines: dict[str, int] = {}  # call_id -> entry index
        self._tool_group_last_idx: int | None = None  # fallback for id-less results
        # Coalescing state for tool-group repaints (see
        # _schedule_tool_group_refresh): a burst of tool events paints once.
        self._tool_group_refresh_scheduled: bool = False
        self._tool_group_running: str | None = None
        # ctrl+o: expand/collapse every tool surface for this session.
        self._tools_expanded: bool = False
        # Active inline status lines, keyed by dispatch ID.
        self._subagent_widgets: dict[str, tuple[Static, Static, str, float]] = {}
        self._inline_subagents: dict[str, Static] = {}
        self._subagent_count: int = 0  # running total for display
        # Maps running subagent tool call_id -> subagent task call_id
        self._subagent_tool_to_task: dict[str, str] = {}
        self._remote_msg: Any = None  # current RemoteMessage during remote turn
        self._remote_launch_approvals: dict[str, dict[str, Any]] = {}
        self._remote_project_pickers: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._remote_tab_closers: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._remote_question_future: asyncio.Future | None = None
        self._remote_approvals: RemoteApprovalBroker | None = None
        # Live tool output arrives on the shell's background loop thread, one
        # ~1KB chunk at a time. It is buffered here and painted in batches.
        self._tool_out_lock = threading.Lock()
        self._tool_out_pending: dict[str, OutputTail] = {}
        self._tool_out_scheduled = False
        # Toast coalescing (see _log): a burst of background tasks completing
        # otherwise mounts one toast per task in the same second.
        self._toast_queue: list[str] = []
        self._toast_flush_timer: Any = None
        # Voice I/O (lazy: only built when first used; None when deps absent).
        self._voice_pipeline: Any = None
        self._voice_listening: bool = False
        self._voice_capturing: bool = False
        self._voice_speak_responses: bool = False  # set from config on first use
        # Tool/subagent names used during the current remote turn — collapsed
        # into the compact live status line's condensed counts.
        self._remote_activity: list[str] = []
        # The per-turn live status line (edits one compact message in place).
        self._remote_status: Any = None
        # A mid-turn compaction already said so; the turn-end notice need not.
        self._compaction_reported = False
        self._remote_answer: Any = None
        self._local_remote_streams: list[Any] = []
        self._remote_consumer_worker: Any = None
        # The MatrixRain animation widget, tracked so it can be removed on clear.
        self._home_banner: Static | None = None
        self._home_visible = False
        self._system_sampler = SystemSampler()
        # name → async (args) -> str  for slash commands contributed by plugins.
        self._plugin_commands: dict[str, Any] = {}
        self._plugin_command_generation = 0
        # Strong refs to fire-and-forget background sends so the event loop
        # doesn't garbage-collect them mid-flight (asyncio only holds weak refs).
        self._bg_tasks: set[Any] = set()
        # Rendering and state swaps share a lock: an awaited mount must finish
        # in its own pane before another switch replaces the widget references.
        self._pane_render_lock = asyncio.Lock()
        self._pane_replay_workers: dict[str, Any] = {}
        self._replaying_history = False
        self._tab_mounts: dict[str, Any] = {}
        self._tab_refresh_timer = None
        self._tab_refresh_period = None
        self._tab_render_signature = None
        self._tab_switch_generation = 0
        self._tab_switch_pending = 0
        # One-shot guard for the Ollama CPU-offload advisory (set once the model
        # is loaded and checked, so we don't spawn `ollama ps` every turn).
        self._ollama_offload_checked = False
        self._btw_agent: Any = None  # lazy-init btw side-channel agent (web-search only)
        self._bg_job_count: int = 0  # monotonic counter for background shell jobs
        self._bg_agent_tasks: dict[str, Any] = {}
        # Notes for detached (Ctrl+B) shell jobs that finished; prepended to the
        # agent's next turn so it learns of completions without an interrupt.
        self._pending_job_notes: list[str] = []
        # Completions arriving during a turn must be fetched after that turn.
        self._pending_async_completion_ids: list[str] = []
        self._async_report_scheduled = False
        # 1s timer that ticks the ⚙ tasks-bar runtime; only runs while tasks are
        # active (see _refresh_tasks_bar) so it never interferes when idle.
        self._tasks_timer: Any = None
        # Todo data for the docked checklist (#todo-dock). Per-pane, because
        # the dock widget is app-global: a session switch repaints from these.
        self._todos: list = []
        self._todos_agent: str | None = None
        self._todos_collapsed: bool = False
        # _init_widget and _init_steps removed — /init progress is now _log-only
        # Live per-iteration Ralph cards, keyed by iteration number, so an
        # IterationFinished event can update the card mounted at its start.
        self._skill_names_cache: list[str] | None = None
        self._file_index: tuple[Path, float, list[tuple[str, str]]] | None = None
        # Enabled-skill count shown in the status bar (total minus curation-
        # disabled), cached briefly; invalidated to None on a /skills toggle.
        self._skill_count_cache: int | None = None
        self._skill_count_ts: float = 0.0
        self._agent_names_cache: list[str] | None = None
        # Responsive layout flags, driven by _apply_responsive_layout on resize.
        self._narrow = False
        self._compact = False
        self._short = False
        self._tiny = False
        self._root_screen = None
        # Live status state (animated spinner + elapsed while a turn runs).
        self._activity = "ready"
        self._turn_active = False
        # /nova toggles the pixel avatar; the choice is remembered.
        try:
            from novacode_cli.config.nova_config import NovaConfig

            self._avatar_on = bool(NovaConfig().get("nova_avatar"))
        except Exception:  # noqa: BLE001
            self._avatar_on = False
        # The in-flight remote-bridge turn, if any. Held so escape can cancel
        # that turn without cancelling the consumer loop that received it.
        self._remote_turn_task: asyncio.Task | None = None
        # Set while a Ctrl+B detach cancels the turn, so the CancelledError path
        # shows a "moved to background" note instead of "Cancelled."
        self._detach_cancelling = False
        self._turn_start = 0.0
        self._spinner_frame = 0
        # Input mode pulse animation (plan / bash) — see _set_input_pulse.
        self._input_pulse_mode: str | None = None
        self._input_pulse_timer: Any = None
        self._pulse_on = False
        # Per-keystroke de-churn: last (plan, bash) mode state + last palette list.
        self._last_mode_state: tuple[bool, bool, bool, bool, str, bool, bool, bool] | None = None
        self._last_palette: list[str] | None = None
        # Notification badge: last seen unread count (drives status refresh).
        self._last_notif_count = 0
        self._desktop_notifier = None
        # Context-window management: warn once per crossing; auto-compact at critical.
        self._ctx_warned = False
        self._auto_compact = True
        # Live steering: SteeringInstructions added mid-turn, removed when it ends.
        self._live_steers: list = []
        # Deferred prompts: messages sent during an active turn that weren't
        # consumed by the steering middleware are re-dispatched as new turns.
        self._deferred_prompts: list[str] = []
        # Slash/bash commands submitted during an active turn: queued to RUN as
        # commands once the turn ends (not steered / not sent to the agent as text).
        self._deferred_commands: list[str] = []
        # Nova learning status (review cycles) shown inline in the #status line
        # beside the context %, so it never overlaps the input. _nova_status is
        # the current message (or None); the timer auto-clears it after a moment.
        self._nova_status: str | None = None
        self._nova_status_style: str = "dim"
        self._nova_indicator_timer: Any = None
        self._compaction_indicator_timer: Any = None
        self._compaction_indicator_frame = 0
        self._os_focused = True
        self._status_timer: Any = None
        # Dynamic-subagents panel. Rows are upserted by task id (a dispatch is
        # emitted twice, at start and at completion), and the phase order is the
        # order phases first appeared, which is the order they were watched.
        self._subagent_rows: dict[str, Any] = {}
        self._subagent_phase_order: list[str] = []
        self._subagent_collapsed_phases: set[str] = set()
        self._subagents_collapsed = False
        #: Set when a turn ends: the rows stay readable (collapsed) until the
        #: next turn's first dispatch replaces them.
        self._subagents_stale = False
        self._subagents_rows_by_line: list[tuple[str | None, str | None]] = []
        #: Cell where the task table starts; a click left of it is on a phase.
        self._subagents_task_column = 0
        #: What each row has done so far (task id -> preview entries), shown
        #: when the row is clicked.
        self._subagent_previews: dict[str, list[tuple[str, str]]] = {}
        #: The name, arguments and output behind each preview's tool calls (task id ->
        #: call id -> detail): what the preview needs to draw them like the main page.
        self._subagent_details: dict[str, dict[str, subagent_tasks.ToolDetail]] = {}
        self._subagents_paint_timer: Any = None
        #: Monotonic deadline for the coalesced repaint. The coalescer is gated on
        #: this rather than on the timer handle, because the handle is cleared only
        #: by the callback: a one-shot timer dropped by Textual (its callback is a
        #: ``call_next`` job, so it is lost if the app stops processing messages)
        #: would otherwise stay set and block every later repaint for the rest of
        #: the session. A deadline simply expires.
        self._subagents_paint_due: float = 0.0
        self._subagents_tick: Any = None
        #: Panel rows resolve their MODEL from role config. Building NovaConfig
        #: reads the keychain (~8 ms), and this runs per row per event on the
        #: UI thread — so the resolution is memoized and invalidated when the
        #: model screen writes role models back.
        self._panel_model_cache: dict[tuple[str, str], str] = {}
        self._panel_config: Any = None
        self._panel_model_pending: set[tuple[str, str]] = set()
        self._panel_model_generation = 0

    def _current_agent_info(self) -> tuple[str, str | None]:
        """The speaking assistant's display name and its identity colour.

        The main agent returns ``None`` rather than a hardcoded green: it has no
        identity colour of its own, and pinning one meant its label never followed
        ``/theme``. A named subagent still returns the colour registered from its
        ``agent.md``, which is what keeps it distinct from the main agent.
        """
        from novacode_cli.core.input_preparation import get_agent_display_name
        from novacode_cli.config.config import MAIN_AGENT_ID, get_agent_color

        aid = self._current_assistant_id or self.assistant_id
        from novacode_cli.agents.profiles import speaker_identity

        profile = getattr(self.session_state, "agent_profile", None)
        if aid == "ralph":
            return speaker_identity("ralph")
        if profile is not None:
            return speaker_identity(profile)
        name = get_agent_display_name(aid)
        if not aid or aid == MAIN_AGENT_ID:
            return "Nova", None
        return name, get_agent_color(aid)

    def compose(self) -> ComposeResult:
        # One scroll region per session, swapped by a ContentSwitcher. The root
        # pane deliberately keeps id="transcript" so existing CSS, the widget
        # cache and every test that queries "#transcript" are unaffected while
        # there is only one session.
        with Horizontal(id="session-tab-bar"):
            yield Button("Rooms", id="project-rooms", compact=True, tooltip="Project rooms")
            yield Tabs(id="session-tabs")
            yield Button("+", id="new-session", compact=True, tooltip="New session")
        # Dynamic subagents: every dispatch of the turn so far, grouped into the
        # phases they were launched in. Hidden until something is in flight.
        yield SubagentsDock(
            Static("", id="subagents-title"),
            Static("", id="subagents-body"),
            id="subagents-dock",
        )
        with Vertical(id="home-header"):
            yield Vertical(id="home-banner-slot")
            yield Static("NOVA CODE   /   BUILD · THINK · REFINE", id="home-banner-caption")
        with Vertical(id="home-style-header"):
            yield HomeScene(id="home-style-art")
            yield Static("", id="home-style-details")
            yield Static("", id="home-style-tip")
            yield HomeActions(id="home-style-actions")
        with Horizontal(id="workspace-layout"):
            yield HomeSidebar(id="home-left")
            with Vertical(id="conversation-column"):
                yield Static("", id="conversation-style-heading")
                yield Static("WORKSPACE  /  NEW CONVERSATION", id="home-tab")
                yield Static("", id="home-intro")
                yield Static("●  Ready for a new chat", id="home-activity")
                yield HomeActions(id="home-actions")
                with ContentSwitcher(initial="transcript", id="panes"):
                    yield TranscriptScroll(id="transcript")
            yield HomeRightRail(id="home-right")
            yield HarnessDock(id="ui-harness-dock")
        yield NovaAvatar(id="nova-avatar")
        yield OptionList(id="cmdpalette")
        with Vertical(id="prompt-dock"):
            # Todos live INSIDE the prompt dock, not as a second
            # dock:bottom sibling: two bottom-docked siblings both claim the
            # same rows, so the checklist rendered on top of the input and
            # only appeared after a resize forced a reflow.
            with VerticalScroll(id="todo-scroll"):
                yield Static("", id="todo-dock")
            with Horizontal(id="jump-latest-row"):
                yield Button(
                    "↓ Jump to latest",
                    id="jump-latest",
                    tooltip="Return to the newest message (Ctrl+End)",
                )
            with Horizontal(id="status-row"):
                # A `1fr` left cell + an `auto` right cell is what actually
                # right-aligns the counts. Appending them to the status Text
                # could only ever produce a ragged trailing gap, because a Rich
                # Text cannot right-align itself.
                yield Static("", id="prompt-hint-bar")
                yield Static("", id="status-counts")
            self._voice_downloads_panel = VoiceDownloads(id="voice-downloads")
            yield self._voice_downloads_panel
            yield UpdateDownload(id="update-download")
            # The ask_user_question answer list. Docked here rather than pushed
            # as a modal so the transcript stays visible and the footer keeps
            # one layout; hidden until a question arrives. Sits directly above
            # the input, which is where the eye already is.
            yield QuestionDock(id="question-dock")
            yield PrimePanel(id="prime-panel")
            yield OraclePanel(id="oracle-panel")
            with Horizontal(id="prompt-row", classes="normal-mode"):
                yield Static("❯ ", id="prompt-prefix", classes="normal-mode")
                yield PromptInput(
                    id="prompt",
                    classes="normal-mode",
                    placeholder="Ask Nova anything  ·  / commands  ·  @ files  ·  ! shell",
                    soft_wrap=True,
                    highlight_cursor_line=False,
                    paste_tracker=self.paste_tracker,
                    on_large_paste=self._on_large_paste,
                    on_clipboard_image=self._on_clipboard_image,
                )
            # Input-mode badge (normal / bash / plan / goal). Empty and 1 row
            # tall in normal mode, so it costs nothing until a mode is active.
            yield Static("", id="mode-badge")
            with ComposerActions(id="composer-actions"):
                yield Button("Nova ▾", id="agent-toggle", tooltip="Choose the speaking agent")
                yield Button(
                    "Prime",
                    id="prime-toggle",
                    tooltip=(
                        "Toggle Nova Prime · Deep Work for subsequent requests. "
                        "Existing models, limits and approvals stay in force."
                    ),
                )
                yield Button(
                    "Passing",
                    id="passing-toggle",
                    tooltip=(
                        "Automatically save project handoffs during requests. "
                        "Use /passing to preview and continue in a new session."
                    ),
                )
                yield Button(
                    "Plan",
                    id="plan-toggle",
                    tooltip="Toggle read-only planning without submitting your draft.",
                )
                yield Button(
                    "Lite",
                    id="caveman-toggle",
                    tooltip=(
                        "Toggle Lite Mode without sending your draft. "
                        "Choose Caveman or Ponytail with /lite-mode settings; "
                        "saved across launches."
                    ),
                )
                yield Static("", id="composer-gap")
                yield Button(
                    "Phone",
                    id="phone-badge",
                    tooltip="NovaConnect: a phone can reach this session. Open /remote.",
                )
                yield Button(
                    "Code Mode",
                    id="code-mode-toggle",
                    tooltip="Compose Nova and MCP tool calls with JavaScript.",
                )
                yield Button(
                    "Freehand",
                    id="freehand-toggle",
                    tooltip=(
                        "Freehand: the model gets one bash tool, edits its own context "
                        "and sees a cost meter. Approvals stay on."
                    ),
                )
                yield Button(
                    "Oracle",
                    id="oracle-toggle",
                    tooltip="Independent scored reviews for subsequent requests",
                )
            yield Static("", id="home-composer-meta")
            yield Static(
                "/ commands   @ files   Shift+Enter new line   /settings styles",
                id="home-shortcuts",
            )
            # Persistent background-tasks indicator (hidden until a task runs).
            # Click it (or Ctrl+B with nothing running) to open the tasks panel.
            yield Static("", id="tasks-bar")
            with Horizontal(id="info-bar"):
                with Vertical(id="col-workspace", classes="info-col"):
                    # The single accent tick marks where the field row starts;
                    # the rest of the labels stay dim so the values carry the eye.
                    yield Static("◆ WORKSPACE", classes="info-label first")
                    yield Static("", id="info-workspace", classes="info-value")
                with Vertical(id="col-branch", classes="info-col"):
                    yield Static("BRANCH", classes="info-label")
                    yield Static("", id="info-branch", classes="info-value")
                with Vertical(id="col-sandbox", classes="info-col"):
                    yield Static("SANDBOX", classes="info-label")
                    yield Static("", id="info-sandbox", classes="info-value")
                with Vertical(id="col-model", classes="info-col"):
                    yield Static("MODEL", id="info-model-label", classes="info-label")
                    yield Static("", id="info-model", classes="info-value")
                with Vertical(id="col-session", classes="info-col"):
                    yield Static("SESSION", classes="info-label")
                    yield Static("", id="info-quota", classes="info-value")
                # Persistent artifacts component — fixed in the footer, click (or
                # /artifacts) to open the list. Updates live via a registry observer.
                with Vertical(id="col-artifacts", classes="info-col"):
                    yield Static("◆ ARTIFACTS", classes="info-label")
                    yield Static("", id="info-artifacts", classes="info-value")
            # Compact composer footer (conversation layouts): session facts on
            # one line, modes on the next — the Claude Code / Gemini CLI shape.
            # The labelled info-bar columns above stay for the home layouts;
            # this strip replaces them in the live chat (visibility is driven
            # from _refresh_info_bar, not CSS, so home-style tests keep their
            # exact info-bar geometry).
            yield Static("", id="composer-info")
            yield Static("", id="composer-modes")

    @property
    def _palette(self) -> FooterPalette:
        """The footer palette for THIS app's active theme.

        Preferred over the module-level :func:`_active_palette` everywhere an
        instance is available: it reads the theme off ``self``, so it works on
        worker threads too (``active_app`` is a ContextVar that worker threads
        cannot see, which raised LookupError from ``_refresh_branch_worker``).
        """
        from novacode_cli.tui.palette import cached_palette

        try:
            return cached_palette(self.get_theme(self.theme))
        except Exception:  # noqa: BLE001
            return _active_palette()

    def _apply_saved_theme(self) -> None:
        """Register Nova's palettes and apply the persisted theme (or default)."""
        from novacode_cli.tui.themes import NOVA_EXTRA_THEMES, NOVA_LIGHT_THEMES, user_themes

        for theme in (
            NOVA_TOKYO_NIGHT, NOVA_MATRIX, *NOVA_LIGHT_THEMES, *NOVA_EXTRA_THEMES, *user_themes()
        ):
            try:
                self.register_theme(theme)
            except Exception:  # noqa: BLE001
                pass
        # getattr: SessionPickerApp borrows this method and has no home style.
        name = NovaApp._default_home_theme(getattr(self, "_home_style", None))
        try:
            from novacode_cli.config.nova_config import NovaConfig

            saved = NovaConfig().get("theme")
            if saved and saved in self.available_themes:
                name = saved
        except Exception:  # noqa: BLE001
            pass
        try:
            self.theme = name
        except Exception:  # noqa: BLE001
            pass

    def _watch_theme(self, theme_name: str) -> None:
        """Recolour the footer's Rich Text when the theme changes.

        The status line, info bar and prompt row carry colours baked into Rich
        ``Text`` objects, which CSS never touches — so ``/theme`` recoloured the
        CSS-driven widgets while the footer kept its old hexes. Rebuild them
        here, after the base class has applied the new theme.
        """
        super()._watch_theme(theme_name)  # type: ignore[misc]
        # The palette is keyed by theme name; clearing the tail forces every
        # segment to be rebuilt with the new colours on the next refresh.
        self._status_tail = None
        self._status_right = None
        with suppress(Exception):  # a repaint must never break a theme switch
            self._refresh_status()
            self._refresh_info_bar()
            self._restyle_transcript_labels()
        self._apply_markdown_theme()

    def _restyle_transcript_labels(self) -> None:
        """Re-paint every mounted role header in the new theme's colours.

        A role header's colour lives in a Rich ``Text`` style, which CSS never
        touches — so without this, ``/theme`` only ever affected messages added
        afterwards and the transcript already on screen kept the old theme's
        hexes.

        The name and the identity colour are read off the message's own ``_header``
        (the source of truth ``update_header`` already maintains), never off the
        mounted ``Static``'s private content, which is not a reliable handle on
        this Textual version. A subagent's identity colour is carried through
        unchanged — those are deliberately fixed per assistant, not theme-derived.
        """
        for msg in self.query(ChatMessage):
            try:
                header = msg._header
                if not isinstance(header, Text):
                    continue
                # Collapse carets are appended to the header text; drop the suffix.
                name = header.plain.rstrip().removesuffix("▸").removesuffix("▾").rstrip()
                if msg.has_class("user"):
                    restyled = self._user_label(name or "You")
                else:
                    # _custom_color is the identity colour parsed off the old
                    # header; feeding it back keeps ralph pink and Nova themed.
                    restyled = self._agent_label(name or "Nova", msg._custom_color)
                msg.update_header(restyled)
            except Exception:  # noqa: BLE001 — one bad header must not break /theme
                continue

    def _apply_markdown_theme(self) -> None:
        """Point Rich's markdown elements at the active theme's colours.

        A reply's headings and code arrive through ``rich.markdown.Markdown``,
        which resolves ``markdown.h2`` / ``markdown.code`` against the console's
        theme. Those defaults are ANSI (``underline magenta``), so headings were
        whatever the terminal paints for magenta and no ``/theme`` ever moved
        them.

        Called from the theme watcher, which Textual fires at startup too — even
        for an assignment that does not change the value, which is what makes one
        hook enough. Both consoles are armed: the app's renders the transcript's
        Rich renderables, and the global one backs ``_capture`` for the tool
        panels and the interrupts that print markdown.
        """
        from novacode_cli.tui.palette import apply_markdown_theme

        try:
            theme = self.get_theme(self.theme)
        except Exception:  # noqa: BLE001
            return
        if theme is None:
            return
        for console in (self.console, _rich_console):
            with suppress(Exception):  # a colour must never break a repaint
                apply_markdown_theme(console, theme)

    async def on_mount(self) -> None:
        # On Windows every Textual timer sleeps in a default-executor thread for
        # its whole interval (textual._win_sleep), so a dozen idle 1-3600 s
        # timers plus to_thread work filled the 16-thread default pool, and 60 Hz
        # repaints queued behind them: frames late with the UI loop idle.
        # ponytail: a wider pool, not fewer timers; blocked waits cost no CPU.
        from concurrent.futures import ThreadPoolExecutor

        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(max_workers=64, thread_name_prefix="nova-loop")
        )
        self._mcp_failure_notices = set()
        import threading

        # The first poll imports the MCP middleware (langchain and the MCP
        # adapters): seconds of module loading that froze the UI loop. Import it
        # here off the loop; polls are skipped until it lands.
        self._mcp_warm = threading.Event()

        def _warm_mcp() -> None:
            try:
                import novacode_cli.mcp.middleware  # noqa: F401
            except Exception:  # noqa: BLE001 - surfaces from the poll as before
                logger.debug("MCP middleware warm-up failed", exc_info=True)
            finally:
                self._mcp_warm.set()

        threading.Thread(target=_warm_mcp, name="nova-mcp-warm", daemon=True).start()
        self.set_interval(1, self._poll_mcp_connections)
        self.call_after_refresh(self._poll_mcp_connections)

        await asyncio.to_thread(self._load_ui_preferences)
        self._refresh_caveman_toggle()
        self._refresh_code_mode_toggle()
        self._refresh_freehand_toggle()
        self.set_interval(2, self._check_oracle_freshness)
        self.screen_change_signal.subscribe(self, self._on_interface_screen_changed, immediate=True)
        self._thread_id = threading.get_ident()
        from novacode_cli.tui.presence import TerminalPresence

        directory = getattr(self.session_manager, "sessions_dir", None)
        self._terminal_presence = (
            TerminalPresence(directory) if isinstance(directory, Path) else None
        )
        if self._terminal_presence is not None:
            self.set_interval(1, self._publish_terminal_presence)
        # Log what the loop was running whenever the UI freezes for >1s
        # (~/.nova/logs/freeze.log). The UI and the agent share this loop, so
        # the stack is the culprit, wherever it lives.
        try:
            from novacode_cli.tui.stall_watch import StallWatch

            self._stall_watch = StallWatch(asyncio.get_running_loop())
            self._stall_watch.start()
            # A GC pause is a UI freeze on this shared loop; see tui/gc_tuning.py.
            from novacode_cli.tui import gc_tuning

            gc_tuning.tune()
        except Exception:  # noqa: BLE001 — diagnostics must never stop the app
            self._stall_watch = None
        # Build the slash-autocomplete skill list off the loop now: built lazily
        # on the first "/" keystroke it scans ~750 SKILL.md files on the loop.
        threading.Thread(target=self._get_skill_names, name="nova-skill-names", daemon=True).start()
        # The first mimetypes lookup (any file read) loads the Windows registry:
        # seconds on the loop that once froze the UI. Do it off-thread now.
        threading.Thread(target=mimetypes.init, name="nova-mimetypes", daemon=True).start()
        # Register Nova's palette and apply the saved (or default) theme first,
        # so the whole UI renders with the right colors from the first frame.
        self._apply_saved_theme()
        self.set_interval(5, self._schedule_session_autosave)
        from novacode_cli.config.config import settings

        # These imports pull in langchain / langgraph / the tool packages:
        # measured stalls of several seconds each when first imported on the loop.
        def _preimport() -> None:
            import novacode_cli.compaction
            import novacode_cli.config.model_create
            import novacode_cli.context.hierarchical
            import novacode_cli.core.streaming
            import novacode_cli.session.imported_context
            import novacode_cli.tools.waiter_tools
            import novacode_cli.tui.proactive  # noqa: F401

        with suppress(Exception):  # the imports below report a real failure
            await asyncio.to_thread(_preimport)

        # Without a store there is no runtime to start (start_proactive returns None).
        if (settings.user_deepagents_dir / "proactive.sqlite3").is_file():
            from novacode_cli.tui.proactive import start_proactive

            await start_proactive(self)

        self._ui_harness = await asyncio.to_thread(
            lambda: UIHarness(self, settings.get_workspace_root() or Path.cwd())
        )
        harness_notice = await self._ui_harness.initialize()
        if harness_notice:
            self._log(Text(harness_notice, style=themed("warning")))
        # Warm the singleton-widget cache so hot paths (streaming, status ticks,
        # keystrokes) skip the query_one DOM walk. See _w().
        for _sel, _kind in (
            ("#transcript", VerticalScroll),
            ("#prompt", PromptInput),
            ("#mode-badge", Static),
            ("#cmdpalette", OptionList),
            ("#prompt-hint-bar", Static),
            ("#status-counts", Static),
            ("#jump-latest-row", Horizontal),
            ("#jump-latest", Button),
            ("#info-workspace", Static),
            ("#info-branch", Static),
            ("#info-sandbox", Static),
            ("#info-model-label", Static),
            ("#info-model", Static),
            ("#info-quota", Static),
        ):
            try:
                self._w_cache[_sel] = self.query_one(_sel, _kind)
            except NoMatches:
                pass
        self.query_one("#cmdpalette", OptionList).display = False
        self._root_screen = self.screen
        self._init_root_pane()
        self._bind_notification_source(self._root_pane)
        import sys

        if sys.platform == "win32" and not self._driver.is_headless:
            from novacode_cli.desktop_notifications import DesktopNotifier

            try:
                self._desktop_notifier = DesktopNotifier(
                    lambda sid, nid: self.post_message(DesktopNotificationClicked(sid, nid))
                )
                self._desktop_notifier.start()
            except Exception:
                logger.warning("Could not start desktop notifications", exc_info=True)
        self._set_status("ready")
        self._update_mode_badge()
        self._refresh_hint_bar()
        self._refresh_info_bar()
        self.run_worker(self._check_nova_update(), name="nova-update-check", group="nova-updates")
        self.set_interval(3600, self._schedule_nova_update_check)
        # Automatic dream: checked once, after startup has settled, and only if
        # all three gates (time, sessions, lock) pass. See memory/dream_gates.py.
        if not self.is_headless:
            self.set_timer(45, self._schedule_auto_dream)
        # Background tasks (Ctrl+B): observe the registry so the persistent
        # indicator + notifications update reactively; tick once a second so the
        # runtime clock advances while tasks run.
        try:
            from novacode_cli.shell.jobs import get_registry
            from novacode_cli.tools.waiter_tools import add_waiter_observer

            self._task_registry = get_registry()
            self._task_registry.add_observer(self._on_task_event_threadsafe)
            add_waiter_observer(self._on_waiter_event_threadsafe)
        except Exception:  # noqa: BLE001
            pass
        self._refresh_tasks_bar()
        # Persistent artifacts component: observe the registry + show initial count.
        # bind_session first, so a resumed session's artifacts are back in the
        # registry (and its count) before the component renders.
        try:
            from novacode_cli.artifacts.registry import bind_session as _bind_artifacts
            from novacode_cli.artifacts.registry import get_registry as _get_art_registry

            _restored_artifacts = _bind_artifacts(
                getattr(self.session_state, "session_id", "") or "",
                getattr(self.session_manager, "sessions_dir", None),
            )
            self._artifact_registry = _get_art_registry()
            self._artifact_registry.add_observer(self._on_artifact_event_threadsafe)
            if _restored_artifacts:
                self._log(
                    Text(
                        f"◈ restored {_restored_artifacts} artifact(s) from this session",
                        style="dim",
                    )
                )
                self.run_worker(
                    self._auto_start_artifact_share(
                        getattr(self.session_state, "session_id", "") or ""
                    ),
                    group="artifact_share",
                    exclusive=True,
                )
        except Exception:  # noqa: BLE001
            pass
        self._refresh_artifacts_component()
        # Keep the info bar live: model / branch / sandbox / quota can change
        # outside any single command (e.g. the agent runs `git checkout`), so
        # refresh on a slow timer (branch git runs off-thread, so it's cheap).
        self.set_interval(3.0, self._refresh_info_bar)
        self.set_interval(2.0, self._refresh_phone_badge)
        self.set_interval(2.0, self._refresh_home_dashboard)
        self.theme_changed_signal.subscribe(self, lambda _theme: self._refresh_home_dashboard())
        # Load slash commands contributed by enabled plugins (TUI dispatch).
        self._load_plugin_commands()
        # Poll slowly while idle; animate focused active turns at 10 Hz.
        self._schedule_status_tick()
        self.query_one("#prompt", PromptInput).focus()
        self.run_worker(self._load_input_history(), group="input_history", exclusive=True)
        # Show ASCII art banner on home screen
        self._show_home_banner()
        # Initialize explicitly enabled voice; native models remain lazy.
        await self._eager_voice_warmup()
        # Replay prior conversation when resuming a session.
        self._replay_history()
        # `nova --resume` asked to resume from a summary.
        if getattr(self.session_state, "compact_on_resume", False):
            self.session_state.compact_on_resume = False
            self.run_worker(self._run_compact(""), exclusive=False)
        # ...and measure what that history costs, so a continued session opens
        # with a real ctx% instead of the empty-window baseline. No-ops when
        # there is no history. on_mount is sync, so this runs as a worker.
        self.run_worker(self._update_context_breakdown(), exclusive=False)
        # Route remote bridge status messages into the transcript (not stdout).
        mgr = getattr(self.session_state, "_remote_bridge_manager", None)
        if mgr is not None:

            async def _status_cb(m: str) -> None:
                self._log(Text(f"↗ Remote: {m}", style="dim"))

            try:
                mgr.set_status_callback(_status_cb)
                self._remote_status_callback = _status_cb
            except Exception:  # noqa: BLE001
                pass
        # Consume remote (Discord/Telegram) messages and render them in the TUI.
        if getattr(self.session_state, "_remote_message_queue", None) is not None:
            self._ensure_remote_consumer()
        # Register tool output callback for live terminal/command execution streaming
        try:
            from novacode_cli.events import register_tool_output_callback

            register_tool_output_callback(self._on_tool_output)
        except Exception:
            pass

    def _post_to_ui(self, callback: Any, *args: Any) -> None:
        """Run ``callback(*args)`` on the UI thread WITHOUT waiting for it.

        Textual's ``call_from_thread`` blocks the calling thread until the UI has
        run the callback. The callers here are the shell's shared background
        loop and tool threads: blocking them on the UI paced every running
        command and background task to the UI's speed, and stalled them all
        whenever the UI was busy. Order is preserved (FIFO scheduling). During
        shutdown the update is dropped rather than run off the UI thread.
        """
        if getattr(self, "_thread_id", None) == threading.get_ident():
            callback(*args)
            return
        loop = getattr(self, "_loop", None)
        if loop is None or loop.is_closed():
            return

        def run() -> None:
            try:
                with self._context():
                    callback(*args)
            except Exception:  # noqa: BLE001 — a UI update must never kill the caller
                logger.debug("UI update failed", exc_info=True)

        # A plain loop callback: run_coroutine_threadsafe built a coroutine,
        # Future and Task per post, which a chatty producer paid thousands of
        # times a second on both threads.
        with suppress(RuntimeError):  # loop closed between the check and the call
            loop.call_soon_threadsafe(run)

    def _on_tool_output(self, call_id: str, text: str) -> None:
        """Queue a chunk of live tool output; it is painted in batches (<=20/s)."""
        with self._tool_out_lock:
            if getattr(self, "_output_stopped", False):
                return
            buffer = self._tool_out_pending.get(call_id)
            if buffer is None:
                if len(self._tool_out_pending) >= MAX_PENDING_CALLS:
                    # Only the live display is trimmed; final tool results
                    # still arrive through the normal event/session path.
                    self._tool_out_pending.pop(next(iter(self._tool_out_pending)))
                buffer = self._tool_out_pending[call_id] = OutputTail()
            # Parse at flush, not here: per-chunk ANSI parsing on the producer
            # thread burns the GIL on text the 20K display tail will discard
            # anyway, and at build-output rates that starved the UI loop.
            buffer.append(text)
            if self._tool_out_scheduled:
                return
            self._tool_out_scheduled = True
        self._post_to_ui(self.set_timer, 0.05, self._flush_tool_output)

    def _flush_tool_output(self) -> None:
        with self._tool_out_lock:
            pending, self._tool_out_pending = self._tool_out_pending, {}
            self._tool_out_scheduled = False
        if not pending:
            return
        expanded = self._tools_expanded
        painter = self._stream_painter()
        for call_id, buffer in pending.items():
            # The bounding + ANSI parse + tail split run off the UI loop: at
            # build-output rates they cost ~2 ms per flush per log on the
            # thread that owns every keystroke. The painter coalesces bursts
            # per call and posts the ready content back.
            painter.submit(call_id, buffer.drain(), expanded)

    def _stream_painter(self) -> _ToolStreamPainter:
        painter = getattr(self, "_tool_stream_painter", None)
        if painter is None:
            painter = self._tool_stream_painter = _ToolStreamPainter(self)
        return painter

    def _write_tool_output(self, call_id: str, text: str | Text) -> None:
        """Append live output to the widget showing ``call_id`` (UI thread)."""
        if call_id in self._tool_components:
            comp, body, base = self._tool_components[call_id]
            if isinstance(body, OutputLog):
                body.write(text)
        elif call_id in self._subagent_tool_to_task:
            subagent_cid = self._subagent_tool_to_task[call_id]
            if subagent_cid in self._subagent_widgets:
                comp, body, stype, start_time = self._subagent_widgets[subagent_cid]
                try:
                    log_widget = body.query_one("#subagent-log", OutputLog)
                    if not log_widget.has_class("active"):
                        log_widget.add_class("active")
                    log_widget.write(text)
                    plain = text.plain if isinstance(text, Text) else text
                    comp._log_lines = getattr(comp, "_log_lines", 0) + plain.count("\n")
                    self._set_log_height(log_widget, min(max(comp._log_lines + 2, 5), 8))
                except Exception:
                    pass
        elif self._tool_group_body is not None:
            try:
                log_widget = self._tool_group_body.query_one("#tool-group-log", OutputLog)
                if log_widget.has_class("active"):
                    log_widget.write(text)
                    plain = text.plain if isinstance(text, Text) else text
                    self._tool_group_log_lines += plain.count("\n")
                    self._set_log_height(log_widget, min(max(self._tool_group_log_lines + 2, 5), 8))
            except Exception:
                pass

    @staticmethod
    def _set_log_height(log_widget: Any, new_h: int) -> None:
        """Set a log pane's height only when it actually changes.

        This runs on every 50ms flush; an unconditional assignment dirties the
        style each time and schedules a layout for a value that is usually the
        same. ``styles.height`` reads back as a ``Scalar`` after an assignment,
        so compare its numeric ``value`` (``Scalar(6) != 6``).
        """
        current = getattr(log_widget.styles, "height", None)
        if getattr(current, "value", current) != new_h:
            log_widget.styles.height = new_h

    # -- OS focus handlers ----------------------------------------------------
    # Keep focus bookkeeping separate from visible animation and progress.

    def _matrix_rain(self) -> MatrixRain | None:
        """Return the MatrixRain widget if it is mounted, else None."""
        try:
            return self.query_one("#matrix-rain", MatrixRain)
        except NoMatches:
            return None

    def _set_mouse_over(self, widget: Any, hover_widget: Any) -> None:  # noqa: ANN401
        """Textual's hover bookkeeping, restyling only the widgets whose hover changed.

        Textual restyles each widget whose ``:hover`` changes together with its
        whole subtree, so that a rule like ``Card:hover Label`` can apply. Nova
        has no such rule (every hover selector styles the hovered widget itself),
        so a mouse move across the chat restyled card subtrees for nothing:
        freeze.log showed 1-7 s per move. If a descendant hover rule is ever
        loaded, Textual's full restyle is used again.
        """
        self._hover_restyle = not self._has_descendant_hover_rule()
        try:
            super()._set_mouse_over(widget, hover_widget)
        finally:
            self._hover_restyle = False

    _restyle_batch: dict[Any, bool] | None = None

    def update_styles(self, node: Any, animate: bool = True) -> None:  # noqa: ANN401
        """See :meth:`_set_mouse_over`: a hover change restyles the node alone."""
        if self._restyle_batch is not None and node is not self:
            self._restyle_batch[node] = animate
            return
        if getattr(self, "_hover_restyle", False) and node is not self:
            self.stylesheet.update_nodes([node], animate=animate)
            return
        super().update_styles(node, animate=animate)

    def _has_descendant_hover_rule(self) -> bool:
        """Whether any loaded rule styles a widget's descendants on ``:hover``."""
        rules = self.stylesheet.rules
        key = (id(rules), len(rules))
        if getattr(self, "_hover_rules_key", None) != key:
            self._hover_rules_key = key
            self._descendant_hover = any(
                "hover" in selector.pseudo_classes and index < len(chain.selectors) - 1
                for rule in rules
                for chain in rule.selector_set
                for index, selector in enumerate(chain.selectors)
            )
        return self._descendant_hover

    def _watch_app_focus(self, focus: bool) -> None:
        """Textual's focus bookkeeping, minus its whole-screen restyle.

        The base watcher starts with ``self.screen.update_node_styles()``, which
        re-applies the stylesheet to every widget on screen so that rules keyed
        on ``App:focus`` / ``App:blur`` can take effect. Nova has no such rule,
        and with a long transcript that pass froze the UI for up to 5.4 s on
        every alt-tab (freeze.log). The focused widget still restyles itself
        through ``set_focus``.

        ponytail: shadows one method for the duration of the call instead of
        copying Textual's body; add an ``App:blur`` rule and this must go.
        """
        screen = self.screen
        screen.update_node_styles = lambda animate=True: None  # type: ignore[method-assign]
        try:
            super()._watch_app_focus(focus)
        finally:
            del screen.update_node_styles

    def on_app_blur(self) -> None:
        """Keep visible progress moving when another terminal has OS focus."""
        self._os_focused = False
        self._schedule_status_tick()
        # The user just looked away: the one moment a full GC pass is invisible.
        from novacode_cli.tui import gc_tuning

        gc_tuning.collect_while_idle(busy=self._turn_active)

    def on_app_focus(self) -> None:
        """Resume MatrixRain when the terminal regains OS focus."""
        from novacode_cli.tui.windows_input import restore_input_mode

        restore_input_mode(getattr(self, "_driver", None), force=True)
        self._os_focused = True
        self._schedule_status_tick()
        rain = self._matrix_rain()
        if rain is not None:
            vp = getattr(self, "_voice_pipeline", None)
            if vp is None or not vp.tts_active:
                rain.resume()

    # -- helpers --------------------------------------------------------------
    def _w(self, selector: str, kind: Any) -> Any:
        """Return a cached singleton widget, resolving (and caching) on first use.

        Avoids a `query_one` DOM walk on every delta / keystroke / status tick.
        Raises NoMatches (like query_one) if the widget isn't mounted yet — hot
        callers that may run before mount guard with try/except.
        """
        w = self._w_cache.get(selector)
        if w is None:
            try:
                w = self.query_one(selector, kind)
            except NoMatches:
                if self.screen_stack:
                    w = self.screen_stack[0].query_one(selector, kind)
                else:
                    raise
            self._w_cache[selector] = w
        return w

    def _transcript(self) -> VerticalScroll:
        """The active session's scroll region.

        Resolved through the active pane rather than the ``_w`` cache: that cache
        keys on the selector, so after a tab switch it would keep handing back
        the previous pane's widget and content would land in the wrong session.
        """
        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.scroll is not None:
            return pane.scroll
        return self._w("#transcript", VerticalScroll)

    # ── session panes ────────────────────────────────────────────────────

    def _init_root_pane(self) -> None:
        """Register the in-process session as pane 0.

        Called once at mount. With a single session this changes nothing the user
        can see: the pane simply wraps the existing ``#transcript`` widget.
        """
        from novacode_cli.tui.session_pane import SessionPane

        try:
            scroll = self.query_one("#transcript", VerticalScroll)
        except NoMatches:  # pragma: no cover - compose always yields it
            return
        from novacode_cli.config.config import settings

        pane = SessionPane(
            sid="root",
            title="Main",
            scroll=scroll,
            kind="root",
            project_root=settings.get_workspace_root(),
        )
        self._panes: list = [pane]
        self._root_pane = pane
        self._active_pane = pane
        self._status_tail = None
        # Seed the (hidden) tab bar now so it is never empty when a session is
        # spawned later. See _refresh_tabs for why an empty bar is a problem.
        self._refresh_tabs()

    def _pane_for(self, sid: str):
        """The pane owning session *sid*, or None."""
        for pane in getattr(self, "_panes", []):
            if pane.sid == sid:
                return pane
        return None

    async def _deliver(self, pane, event) -> None:
        """Route one stream event to *pane*: render if visible, else buffer.

        A hidden pane must not draw, because the app's widget references
        (``_stream_msg``, ``_tool_group``, …) belong to whichever pane is
        currently swapped in — rendering into a hidden pane would scribble into
        the visible one. Transient deltas are dropped rather than buffered: the
        authoritative text arrives as ``AssistantMessage``, so replaying a
        thousand keystroke-sized fragments on switch would be pure cost.
        """
        self._feed_remote(pane, event)
        if pane is None:  # before panes exist (early mount) — render directly
            await self._render(event)
            return
        pane.status = _status_for_event(event, pane.status)
        self._sync_child_activity(pane)
        if (
            isinstance(event, ev.InterruptRequest)
            and event.kind in {"tool", "plan"}
            and pane is not getattr(self, "_active_pane", pane)
            and NovaApp._remote_approval_origin(self, pane)
        ):
            await self._handle_interrupt(event, pane=pane)
            return
        async with self._pane_render_lock:
            if pane is getattr(self, "_active_pane", pane):
                if pane.buffer:
                    # Preserve order while history catches up. The pipe reader
                    # need not wait for the entire transcript to be mounted.
                    self._queue_pane_event(pane, event)
                    self._ensure_pane_replay(pane)
                else:
                    await self._render(event)
            elif not isinstance(event, (ev.TextDelta, ev.ReasoningDelta, ev.StatusUpdate)):
                pane.buffer.append(event)
                _cap_pane_buffer(pane)
                pane.unread += 1

    @staticmethod
    def _queue_pane_event(pane, event) -> None:
        """Coalesce queued live previews so tokens cannot evict real history."""
        if pane.buffer and isinstance(event, (ev.TextDelta, ev.ReasoningDelta, ev.StatusUpdate)):
            previous = pane.buffer[-1]
            if type(previous) is type(event):
                if isinstance(event, ev.StatusUpdate):
                    pane.buffer[-1] = event
                else:
                    limit = _LIVE_PREVIEW_CHARS if isinstance(event, ev.TextDelta) else 2000
                    pane.buffer[-1] = type(event)(
                        text=(previous.text[-limit:] + event.text[-limit:])[-limit:]
                    )
                return
        pane.buffer.append(event)
        _cap_pane_buffer(pane)

    async def _switch_to(self, pane) -> None:
        """Make *pane* the visible session, swapping conversation state with it."""
        self._tab_switch_generation += 1
        generation = self._tab_switch_generation
        self._refresh_tabs()
        # add_tab() finishes asynchronously. Its first-tab auto-activation
        # must finish before we select the requested session.
        mounts = [mount for mount in self._tab_mounts.values() if not mount.is_done]
        if mounts:
            self._tab_switch_pending += 1
            try:
                await asyncio.gather(*mounts)
            finally:
                self._tab_switch_pending -= 1
        async with self._pane_render_lock:
            if generation == self._tab_switch_generation and pane in self._panes:
                self._select_pane(pane)

    def _select_pane(self, pane) -> None:
        """Switch the viewport immediately; replay history in a separate worker."""
        current = getattr(self, "_active_pane", None)
        if pane is current:
            return
        if current is not None:
            current.save_from(self)
        if pane.has_state:
            pane.load_into(self)

        self._active_pane = pane
        if pane.state.get("_home_visible", False):
            self._show_home_banner()
        else:
            self._set_home_visible(visible=False)
        self._refresh_terminal_title()
        try:
            self.query_one("#panes", ContentSwitcher).current = pane.scroll.id
        except NoMatches:  # pragma: no cover - switcher always present
            pass
        # Keep the tab highlight in sync with the pane that is actually active.
        # Re-entry is harmless: the TabActivated handler no-ops when the pane is
        # already active.
        with contextlib.suppress(Exception):
            tabs = self.query_one("#session-tabs", Tabs)
            if tabs.active != pane.sid:
                tabs.active = pane.sid

        # History can contain thousands of mounts. It must never hold the tab
        # switch handler open or interleave state swaps with an awaited mount.
        self._ensure_pane_replay(pane)
        pane.unread = 0

        # The todo dock is app-global but its data is per-pane, so repaint
        # it for the pane now on screen — otherwise the previous session's
        # checklist sits under this one.
        self._paint_todos(getattr(self, "_todos", None), getattr(self, "_todos_agent", None))
        self._refresh_status()
        self._update_mode_badge()
        self._refresh_tasks_bar()
        self._schedule_status_tick()
        self._scroll_end(force=False)
        self._update_jump_latest(measure=True)
        self._refresh_tabs()
        if self._stream_msg is not None or self._reason_msg is not None:
            self._schedule_stream_flush()
        if self._tool_group_entries:
            self._schedule_tool_group_refresh(running=self._tool_group_running)
        if pane.kind == "child" and pane.pending_interrupt is not None:
            self._handle_child_interrupt(pane)

    def _ensure_pane_replay(self, pane) -> None:
        if not pane.buffer or pane.sid in self._pane_replay_workers:
            return
        self._pane_replay_workers[pane.sid] = self.run_worker(
            self._replay_pane_events(pane), name=f"history-{pane.sid}", group="session-history"
        )

    async def _replay_pane_events(self, pane) -> None:
        """Render a few history events per frame, allowing input between batches."""
        completed = False
        try:
            while pane.buffer and pane is self._active_pane:
                async with self._pane_render_lock:
                    if pane is not self._active_pane:
                        break
                    # Approval modals must paint while waiting for the user;
                    # never keep Textual's batch-update context open around one.
                    if isinstance(pane.buffer[0], ev.InterruptRequest):
                        await self._render(pane.buffer.popleft())
                        continue
                    deadline = time.monotonic() + 0.008
                    # Deferring paint/scroll together avoids a layout and an
                    # auto-scroll for every individual historical message.
                    with self.batch_update():
                        self._replaying_history = True
                        try:
                            for _ in range(2):
                                if not pane.buffer:
                                    break
                                if isinstance(pane.buffer[0], ev.InterruptRequest):
                                    break
                                await self._render(pane.buffer.popleft())
                                if time.monotonic() >= deadline:
                                    break
                        finally:
                            self._replaying_history = False
                    self._scroll_end(force=False)
                    self._sync_child_activity(pane)
                await asyncio.sleep(0.005)
            completed = True
        finally:
            self._pane_replay_workers.pop(pane.sid, None)
            # A switch may have returned to this pane while the old worker was
            # finishing. Leave no active backlog without a renderer.
            if completed and pane.buffer and pane is self._active_pane and self.is_running:
                self._ensure_pane_replay(pane)

    def _bind_notification_source(self, pane):
        state = self.session_state if pane.kind == "root" else pane.state.get("session_state")
        if state is not None:
            state._notification_callback = lambda notification: self._desktop_notification(
                pane.sid, notification
            )

    def _desktop_notification(self, sid, notification):
        notifier = self._desktop_notifier
        if notifier is not None:
            pane = self._pane_for(sid)
            title = f"NovaCode · {pane.title if pane else sid} · {notification.title}"
            notifier.show(sid, notification.id, title, notification.message)
            return not notifier.closed.is_set()
        return False

    async def on_desktop_notification_clicked(self, event: DesktopNotificationClicked):
        pane = self._pane_for(event.sid)
        if pane is None or pane.status in ("crashed", "exited"):
            self.notify("That session has ended.", title="NovaCode")
            return
        await self._switch_to(pane)
        state = self.session_state
        notification = (
            self._find_notification(state, event.notification_id)
            if hasattr(state, "notifications")
            else None
        )
        if notification is not None:
            self._log(Text(f"{notification.title}\n{notification.message}"), transcript=True)
        self.query_one("#prompt", PromptInput).focus()

    async def _publish_terminal_presence(self) -> None:
        from novacode_cli.tui.command_center import live_sessions

        presence = getattr(self, "_terminal_presence", None)
        if presence is not None:
            fields = ("session_id", "title", "project", "status", "model", "branch", "updated_at")
            rows = [
                {key: getattr(row, key) for key in fields}
                for row in live_sessions(self)
                if row.session_id and row.status != "Inactive"
            ]
            await asyncio.to_thread(presence.publish, rows)

    async def on_unmount(self):
        # A queued coalesced toast must not be silently dropped at exit. Safe to
        # call unconditionally: _flush_toasts no-ops on an empty queue.
        with contextlib.suppress(Exception):
            self._flush_toasts()
        presence = getattr(self, "_terminal_presence", None)
        if presence is not None:
            await asyncio.to_thread(presence.close)
        from novacode_cli.tui.loop_commands import close_loops

        close_loops(self)
        proactive = getattr(self, "_proactive_runtime", None)
        if proactive is not None:
            await proactive.close()
        # Unmount also runs after failed/interrupted tasks and run_test exits,
        # where action_quit may never have been reached.
        self._release_output_observers()
        from novacode_cli.computer.runtime import close_computers

        await asyncio.to_thread(close_computers)
        communication = getattr(self, "_session_communication", None)
        if communication is not None:
            await communication.close()
        panel = getattr(self, "_remote_command_panel", None)
        if panel is not None:
            await panel.close(dismiss=True)
        pending_commands = list(getattr(self, "_remote_command_waiters", ()))
        for task in pending_commands:
            task.cancel()
        if pending_commands:
            await asyncio.gather(*pending_commands, return_exceptions=True)
        watchdog = getattr(self, "_stall_watch", None)
        if watchdog is not None:
            watchdog.stop()
        for pane in getattr(self, "_panes", []):
            await self._finish_remote_mirrors(pane, cancelled=True)
            state = (
                self.session_state if pane is self._active_pane else pane.state.get("session_state")
            )
            if state is not None:
                state._notification_callback = None
        supervisor = getattr(self, "_session_supervisor", None)
        if supervisor is not None:
            with contextlib.suppress(Exception):
                await supervisor.close_all(timeout=1.0)
        from novacode_cli.sessions.scratchpad import cleanup as cleanup_scratchpad

        cleanup_scratchpad(getattr(self.session_state, "session_id", None))
        watcher = getattr(self, "_async_watcher", None)
        if watcher is not None:
            with contextlib.suppress(Exception):
                await watcher.aclose()
        notifier = self._desktop_notifier
        if notifier is not None:
            await asyncio.to_thread(notifier.close)

    def _release_output_observers(self) -> None:
        """Stop producers and release process-global references to this app."""
        owner = self._remote_owner_state()
        manager = getattr(owner, "_remote_bridge_manager", None)
        callback = getattr(self, "_remote_status_callback", None)
        if callback is not None and getattr(manager, "_on_status", None) is callback:
            with contextlib.suppress(Exception):
                manager.set_status_callback(None)
        self._remote_status_callback = None
        for registry_attr, callback in (
            ("_task_registry", self._on_task_event_threadsafe),
            ("_artifact_registry", self._on_artifact_event_threadsafe),
        ):
            registry = getattr(self, registry_attr, None)
            if registry is not None:
                with contextlib.suppress(Exception):
                    registry.remove_observer(callback)
        from novacode_cli.tools.waiter_tools import remove_waiter_observer

        remove_waiter_observer(self._on_waiter_event_threadsafe)
        from novacode_cli.events import unregister_tool_output_callback

        unregister_tool_output_callback(self._on_tool_output)
        with self._tool_out_lock:
            self._output_stopped = True
            self._tool_out_pending.clear()
            self._tool_out_scheduled = False

    async def _dispatch_to_child(self, pane, text: str) -> None:
        """Handle input while a spawned session's tab is active.

        Only session-management commands are interpreted locally; everything else
        is forwarded to the child as a prompt.

        # ponytail: other slash commands operate on self.agent, which a child
        # pane doesn't own. Forward a command channel to the child only if it
        # turns out people want /model, /compact etc. per session.
        """
        stripped = text.strip()
        low = stripped.lower()

        if low in _EXIT_COMMANDS:
            await self.action_quit()
            return
        if low == "/close":
            await self._close_session(pane)
            return
        if low == "/statusline":
            await self._run_statusline(stripped)
            return
        if (low.split(maxsplit=1) or [""])[0].replace("_", "-") == "/auto-approve":
            message = await self._set_auto_approve(stripped, pane=pane)
            self._log(Text(message, style=self._palette.warning))
            return
        if low in ("/tasks", "/jobs"):
            self.open_background_tasks()
            return
        if low in ("/command-center", "/cc"):
            await self._run_command_center()
            return
        if low in ("/tabs", "/session") or low.startswith(("/tabs ", "/session ")):
            await self._run_tabs_command(stripped.replace("/session", "/tabs", 1))
            return
        if stripped.startswith("/") or stripped.startswith("!"):
            self._log(
                Text(
                    f"“{stripped.split()[0]}” isn't available inside a spawned session. "
                    "Use /close, or switch to the main session (alt+1).",
                    style=themed("warning"),
                )
            )
            return

        await self._add_message(self._user_label(), "user", Markdown(stripped))
        if await self._send_child_prompt(pane, stripped) is None:
            self._log(Text("✖ that session is no longer running.", style=themed("bold error")))
            return
        pane.status = "running"
        self._sync_child_activity(pane)
        self._refresh_tabs()
        await self._open_remote_topics(pane)

    async def _run_tabs_command(self, text: str) -> None:
        """``/tabs launch|resume|new|list|close`` for parallel session tabs."""
        parts = text.split(maxsplit=2)
        sub = (parts[1] if len(parts) > 1 else "list").lower()
        rest = parts[2] if len(parts) > 2 else ""

        if sub == "resume":
            await self._resume_tab(rest.strip())
            return

        if sub in ("launch", "pick"):
            await self._launch_project_session(rest)
            return

        if sub == "new":
            name, _, task = rest.partition(":")
            await self.spawn_session(name.strip() or "session", task.strip())
            return

        if sub == "close":
            children = [
                pane
                for pane in self._panes
                if pane.kind == "child" and pane.status not in ("crashed", "exited")
            ]
            if rest.strip():
                pane = self._pane_for(rest.strip())
                if pane is not None and pane.kind == "child":
                    await self._close_session(pane)
                    return
            if not children:
                self._log(Text("There are no running session tabs to close.", style=themed("warning")))
                return
            labels = [f"{pane.title}  [{pane.status}]  ·  {pane.sid}" for pane in children]
            selected = await self.push_screen_wait(
                PickScreen("Close session tab", labels, "Select a running tab to close.")
            )
            if selected is not None and 0 <= selected < len(children):
                await self._close_session(children[selected])
            return

        block = Text()
        for i, pane in enumerate(getattr(self, "_panes", []), 1):
            glyph = self._PANE_GLYPHS.get(pane.status, "●")
            marker = "→" if pane is self._active_pane else " "
            block.append(f"{marker} {i}. {glyph} {pane.title}  [{pane.status}]")
            if pane.branch:
                block.append(f"  {pane.branch}", style="dim")
            block.append("\n")
        block.append(
            "\n/tabs new <name>[: task] · /tabs launch · /tabs resume [id] · /tabs close · alt+<n>",
            style="dim",
        )
        self._log(block, transcript=True)

    async def _rebuild_agent(self, saved: str) -> None:
        """Rebuild the agent on the live model, so a setting read at build time
        (decision pruning, the context budget) applies to this session now."""
        try:
            live_model = getattr(self.session_state, "_model", None)
            if live_model is None:
                self._log(Text(f"{saved} Used from your next session.", style=themed("warning")))
                return
            self.agent, self.backend = await self.session_state.switch_model(live_model)
            self._log(Text(saved, style=themed("success")))
        except Exception:  # noqa: BLE001 — the setting is saved even if rebuilding fails
            self._log(Text(f"{saved} Restart Nova to apply it.", style=themed("warning")))

    async def _run_usage(self) -> None:
        """``/usage``: every plan or key whose usage Nova can read.

        A modal here; from Telegram/Discord, where no modal can show, the same
        bars as text.
        """
        from novacode_cli.remote.command_ui import command_output
        from novacode_cli.tui.screens import USAGE_NOTE, UsageScreen

        if command_output.get() is None:
            self.push_screen(UsageScreen(self.session_state.thread_id))
            return
        from novacode_cli.commands.planner_usage import usage_text
        from novacode_cli.commands.provider_usage import all_usage
        from novacode_cli.tracking.usage_tree import format_usage_report, load_usage_trees

        found, trees = await asyncio.gather(
            asyncio.to_thread(all_usage), load_usage_trees(self.session_state.thread_id)
        )
        block = Text("\n\n").join([usage_text(usage) for usage in found])
        if not found:
            block = Text(
                "No usage to show: no Claude Code, Codex or keyed provider with a usage API."
            )
        block.append("\n\n" + format_usage_report(trees))
        block.append(f"\n\n{USAGE_NOTE}", style="dim")
        self._log(block, transcript=True)

    async def _run_worktree_command(self, text: str) -> None:
        """``/worktree [list] | <name>[: task] | remove <name>``.

        Feature work in isolation: ``<name>`` makes (or reuses) the git worktree
        ``nova/<name>`` and opens a session tab working in it. Unlike ``/tabs
        new``, it never falls back to sharing the current folder.
        """
        from novacode_cli.sessions import worktree as wt

        rest = text.partition(" ")[2].strip()
        sub, _, arg = rest.partition(" ")
        repo = await asyncio.to_thread(wt.repo_root, Path.cwd())
        if repo is None or not await asyncio.to_thread(wt.has_commits, repo):
            self._log(
                Text(
                    "✖ /worktree needs a git repository with at least one commit "
                    "(git init, then commit) — a worktree branches from HEAD.",
                    style=themed("bold error"),
                )
            )
            return

        if sub.lower() in ("", "list"):
            found = await asyncio.to_thread(wt.nova_worktrees, repo)
            block = Text()
            for path, branch in found:
                open_tab = any(p.worktree and Path(p.worktree) == path for p in self._panes)
                block.append(f"• {branch}", style="bold")
                block.append(f"  {path}" + ("  [open tab]" if open_tab else ""), style="dim")
                block.append("\n")
            if not found:
                block.append("No Nova worktrees for this repository.\n", style="dim")
            block.append("\n/worktree <name>[: task] · /worktree remove <name>", style="dim")
            self._log(block, transcript=True)
            return

        if sub.lower() == "remove":
            branch = f"nova/{wt.slugify(arg, fallback='')}"
            found = {b: p for p, b in await asyncio.to_thread(wt.nova_worktrees, repo)}
            path = found.get(branch)
            if not arg.strip() or path is None:
                self._log(Text(f"No worktree on {branch}. See /worktree list.", style=themed("warning")))
                return
            if any(
                p.worktree and Path(p.worktree) == path and p.status not in ("crashed", "exited")
                for p in self._panes
            ):
                self._log(Text("Close its session tab first (/tabs close).", style=themed("warning")))
                return
            outcome = await asyncio.to_thread(wt.remove_worktree, path, repo=repo)
            self._log(Text(f"worktree {outcome}", style="dim"))
            return

        name, _, task = rest.partition(":")
        await self.spawn_session(name.strip(), task.strip())

    def _saved_session_pane(self, session_id: str) -> Any | None:
        """Find an already-owned saved identity before loading a second copy."""
        for pane in self._panes:
            state = (
                self.session_state if pane is self._active_pane else pane.state.get("session_state")
            )
            if getattr(state, "session_id", None) == session_id and pane.status not in (
                "crashed",
                "exited",
            ):
                return pane
        return None

    async def _resume_tab(
        self,
        selector: str = "",
        *,
        compact_on_resume: bool = False,
        expected_directory: Path | None = None,
    ) -> None:
        """Reopen a saved conversation in its own approved project tab."""
        from novacode_cli.sessions.resume import resolve_saved_tab
        from novacode_cli.tui.resume_picker import ResumeSessionScreen

        manager = self.session_manager
        if manager is None:
            self._log(Text("Session resume is unavailable.", style=themed("warning")))
            return
        if not selector:
            live_ids = {
                getattr(
                    self.session_state
                    if pane is self._active_pane
                    else pane.state.get("session_state"),
                    "session_id",
                    None,
                )
                for pane in self._panes
                if pane.status not in ("crashed", "exited")
            }
            sessions = [
                meta
                for meta in await asyncio.to_thread(manager.list_sessions, limit=200)
                if meta.session_id not in live_ids
            ]
            if not sessions:
                self._log(Text("No saved sessions available to reopen as tabs.", style=themed("warning")))
                return
            selected = await self.push_screen_wait(
                ResumeSessionScreen(sessions, title="Resume in a new tab")
            )
            if selected is None or not 0 <= selected < len(sessions):
                return
            selector = sessions[selected].session_id
        try:
            meta = await asyncio.to_thread(resolve_saved_tab, manager, selector)
            if expected_directory is not None and (
                not meta.project_root
                or await asyncio.to_thread(Path(meta.project_root).resolve) != expected_directory
            ):
                message = "The saved workspace changed; select the session again."
                raise ValueError(message)
        except (OSError, ValueError) as exc:
            self._log(Text(f"Could not resume tab: {exc}", style=themed("warning")))
            return
        pane = self._saved_session_pane(meta.session_id)
        if pane is not None:
            await self._switch_to(pane)
            self._log(Text("That session is already open; switched to its tab.", style="dim"))
            return
        pending = getattr(self, "_resuming_session_ids", None)
        if pending is None:
            pending = self._resuming_session_ids = set()
        if meta.session_id in pending:
            self._log(Text("That session is already being resumed.", style=themed("warning")))
            return
        pending.add(meta.session_id)
        try:
            await self.spawn_session(
                f"{Path(meta.project_root).name} · {meta.session_id[:8]}",
                directory=Path(meta.project_root),
                resume_id=meta.session_id,
                **({"compact_on_resume": True} if compact_on_resume else {}),
            )
        except (OSError, ValueError) as exc:
            self._log(Text(f"Could not resume tab: {exc}", style=themed("warning")))
        finally:
            pending.discard(meta.session_id)

    async def _launch_project_session(
        self, arguments: str = "", *, folder: str | None = None, task: str | None = None
    ) -> None:
        """Pick an approved project, collect its task, and require launch approval."""
        from pathlib import Path
        from rich.text import Text

        from novacode_cli.sessions.launch import (
            approved_projects,
            prepare_launch,
            validate_approved_folder,
        )

        projects = await asyncio.to_thread(approved_projects)
        if not projects:
            self._log(
                Text("No existing Nova-approved project folders are available.", style=themed("warning"))
            )
            return

        preferred = folder
        task_value = task or ""
        name = None
        if folder is None:
            task_match = re.search(
                r"(?:^|\s)--task(?:=|\s+)(?:\"([^\"]*)\"|'([^']*)'|(.+?))(?=\s+--|$)",
                arguments,
            )
            name_match = re.search(
                r"(?:^|\s)--name(?:=|\s+)(?:\"([^\"]*)\"|'([^']*)'|([^\s]+))",
                arguments,
            )
            if task is None and task_match:
                task_value = next((part for part in task_match.groups() if part is not None), "")
            if name_match:
                name = next((part for part in name_match.groups() if part is not None), None)
            preferred = (
                re.split(r"\s+--(?:name|task)\b", arguments, maxsplit=1)[0].strip().strip("\"'")
            )

        preferred_path = ""
        if preferred:
            with contextlib.suppress(OSError):
                preferred_path = str(
                    await asyncio.to_thread(Path(preferred).expanduser().resolve, strict=True)
                )
            if not preferred_path:
                basename_matches = [
                    path
                    for path in projects
                    if path.name.casefold() == preferred.strip('"').casefold()
                ]
                if len(basename_matches) == 1:
                    preferred_path = str(basename_matches[0])
        options = [(f"{path.name} — {path.parent}", str(path)) for path in projects]
        choice = await self.push_screen_wait(
            ProjectSessionPicker(
                options,
                task=task_value,
                preferred_folder=preferred_path or preferred,
            )
        )
        if not choice:
            return
        try:
            request = await asyncio.to_thread(
                prepare_launch, choice["folder"], name, choice["task"], str(Path.cwd())
            )
        except Exception as exc:
            self._log(Text(f"Could not prepare session launch: {exc}", style=themed("bold error")))
            return
        try:
            await asyncio.to_thread(validate_approved_folder, request["folder"])
        except (OSError, ValueError):
            self._log(Text("The selected folder is no longer Nova-approved.", style=themed("warning")))
            return
        model = getattr(self, "model_name", "current model")
        telegram_metadata = self._launch_telegram_metadata()
        approval = (
            "auto-approve"
            if getattr(self.session_state, "auto_approve", False)
            else "approval required"
        )
        body = Text(
            f"Folder: {request['folder']}\nName: {request['name']}\n"
            f"Initial task: {request['task'] or '(none)'}\nModel/router: {model} / inherited profile\n"
            f"Tool approval: {approval}\nSandbox: destination default\n"
            f"Telegram: {telegram_metadata['chat_id'] if telegram_metadata else 'not configured'}\n"
            "Folder trust: approved\n\n"
            "Open this folder in a new session tab?",
        )
        if not await self.push_screen_wait(ConfirmModal("Approve new Nova session", body)):
            self._log(Text("Session launch cancelled.", style="dim"))
            return
        try:
            await asyncio.to_thread(validate_approved_folder, request["folder"])
            pane = await self.spawn_session(
                request["name"], request["task"], directory=Path(request["folder"])
            )
        except Exception as exc:
            self._log(Text(f"Session launch failed: {exc}", style=themed("bold error")))
            return
        if pane is not None:
            self._log(Text(f"Opened session tab “{request['name']}”.", style=themed("success")))

    # ── tab bar ──────────────────────────────────────────────────────────

    _PANE_GLYPHS = {
        "idle": "●",
        "running": "◐",
        "needs-approval": "!",
        "starting": "◌",
        "crashed": "✖",
        "exited": "○",
    }

    def _tab_remote_platforms(self, pane) -> list[str]:
        """Report live connections that can route messages to this pane."""
        if pane.status in ("crashed", "exited"):
            return []
        platforms = []
        router = getattr(self, "_remote_router", None)
        for bridge in self._remote_telegram_bridges():
            if getattr(bridge, "is_connected", False) and (
                pane.kind == "root"
                or (router is not None and router.topic_of(bridge._config.chat_id, pane.sid))
            ):
                platforms.append("TG")
                break
        for bridge in NovaApp._remote_discord_bridges(self):
            if getattr(bridge, "is_connected", False) and (
                pane.kind == "root"
                or (router is not None and router.topic_of(bridge._config.chat_id, pane.sid))
            ):
                platforms.append("DC")
                break
        return platforms

    def _refresh_tabs(self) -> None:
        """Redraw session labels and their new/close actions."""
        from novacode_cli.tui.command_center import pane_activity

        self._refresh_terminal_title()
        panes = getattr(self, "_panes", [])
        rows = []
        animated = False
        for i, pane in enumerate(panes, 1):
            status = pane_activity(self, pane)
            glyph = self._PANE_GLYPHS.get(status, "●")
            if status in ("running", "starting"):
                animated = True
                frames = "◐◓◑◒"
                glyph = frames[int(time.monotonic() * 4) % len(frames)]
            platforms = tuple(self._tab_remote_platforms(pane))
            tooltip = f"{pane.title} · {status}"
            if platforms:
                names = {"TG": "Telegram", "DC": "Discord"}
                tooltip += " · " + ", ".join(names[name] for name in platforms) + " connected"
            rows.append((pane.sid, i, glyph, pane.title, pane.unread, platforms, tooltip))

        # Busy sessions animate their activity glyph and terminal title.
        # Idle single sessions need no timer.
        target_period = 0.25 if animated else (1.0 if len(panes) > 1 else None)
        if target_period != self._tab_refresh_period:
            if self._tab_refresh_timer is not None:
                self._tab_refresh_timer.stop()
                self._tab_refresh_timer = None
            self._tab_refresh_period = target_period
            if target_period is not None:
                self._tab_refresh_timer = self.set_interval(target_period, self._refresh_tabs)

        # Most timer ticks during an idle session change nothing. Avoid a DOM
        # query, widget traversal, Text construction, and label comparisons then.
        mount_state = tuple(sid for sid, mount in self._tab_mounts.items() if not mount.is_done)
        signature = (tuple(rows), mount_state, bool(panes), self.size.width)
        if signature == self._tab_render_signature:
            return
        self._tab_render_signature = signature

        try:
            tabs = self.query_one("#session-tabs", Tabs)
            # Timers can fire while Textual dismantles the widget's children.
            tabs.query_one("#tabs-list")
        except NoMatches:  # pragma: no cover - compose always yields it
            self._tab_render_signature = None
            return

        # Keep the root tab mounted so the first child cannot become the
        # implicit selection when it is added.
        tabs.display = bool(panes)
        self.query_one("#session-tab-bar").display = bool(panes)

        # Update INCREMENTALLY; never clear() and rebuild. clear()+add_tab emits
        # a TabActivated for the first tab, delivered asynchronously — so it
        # landed after the rebuild and dragged the user back to pane 1. That is
        # why a freshly spawned session seemed to "do nothing": you were silently
        # returned to the root pane and everything you typed went to the root
        # agent. Adding a tab to a non-empty bar does not change the selection.
        existing = {t.id: t for t in tabs.query(Tab)}
        wanted = {sid for sid, *_ in rows}

        for sid in existing:
            if sid not in wanted:
                pending = self._tab_mounts.get(sid)
                if pending is not None and not pending.is_done:
                    continue
                with contextlib.suppress(Exception):
                    self._tab_mounts[sid] = tabs.remove_tab(sid)

        tab_width = 0
        for sid, i, glyph, title, unread, platforms, tooltip in rows:
            unread_text = f" +{unread}" if unread else ""
            label = Text(f"{i}:{glyph} {title}{unread_text}")
            if platforms:
                label.append(f" [{' / '.join(platforms)}]", style=themed("bold success"))
            closeable = sid != self._root_pane.sid
            if closeable:
                label.append(" \N{MULTIPLICATION SIGN}")
                tooltip += " · \N{MULTIPLICATION SIGN} Close session"
            tab_width += label.cell_len + 2
            tab = existing.get(sid)
            if tab is None:
                mounting = self._tab_mounts.get(sid)
                if mounting is not None and not mounting.is_done:
                    continue
                tab = SessionTab(label, id=sid)
                tab.closeable = closeable
                tab.tooltip = tooltip
                self._tab_mounts[sid] = tabs.add_tab(tab)
            else:
                content = Content.from_text(label)
                if tab.label != content:
                    tab.label = content
                if tab.tooltip != tooltip:
                    tab.tooltip = tooltip
        tabs.styles.width = min(tab_width, max(1, self.size.width - 3))
        self._tab_mounts = {
            sid: mount for sid, mount in self._tab_mounts.items() if not mount.is_done
        }

    def _refresh_terminal_title(self) -> None:
        """Show the active session's name in the terminal window or tab."""
        pane = getattr(self, "_active_pane", None)
        name = getattr(pane, "display_name", None) or getattr(pane, "title", None) or "Main"
        # Session names are user input. OSC titles must contain no escape or
        # control characters that could terminate the title and inject output.
        name = " ".join(
            "".join(char for char in str(name) if char.isprintable() or char.isspace()).split()
        )[:120]
        title = f"NovaCode · {name or 'main'}"
        status = getattr(pane, "status", "idle")
        busy = status in ("running", "starting")
        if getattr(pane, "kind", "root") == "root" and status == "idle":
            busy = busy or getattr(self, "_turn_active", False)
        if busy:
            frames = "◐◓◑◒"
            title = f"{frames[int(time.monotonic() * 4) % len(frames)]} {title}"
        self.title = title
        driver = self._driver
        if driver is None or driver.is_headless or title == getattr(self, "_terminal_title", None):
            return
        try:
            # Write through Textual's driver so this never enters the transcript
            # or bypasses its serialized terminal output (including Windows).
            driver.write(f"\x1b]0;{title}\x07")
            driver.flush()
            self._terminal_title = title
        except Exception:  # noqa: BLE001 — title support must not break a session
            logger.debug("Could not update terminal title", exc_info=True)

    def _refresh_session_identity(self) -> None:
        """Keep the root tab and terminal title in step after resume or clear."""
        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "root":
            pane.title = "Main"
        self._refresh_tabs()

    def on_tabs_tab_activated(self, event) -> None:
        """Clicking / keyboard-selecting a tab switches sessions.

        Ignored while the bar is being rebuilt: adding tabs emits TabActivated
        for the first one, which would otherwise drag the user back to pane 1
        every time a session is spawned or closed.
        """
        if getattr(self, "_rebuilding_tabs", False):
            return
        tab = getattr(event, "tab", None)
        tabs = getattr(event, "tabs", None)
        if self._tab_switch_pending or (
            tabs is not None and tabs.active != getattr(tab, "id", None)
        ):
            return
        pane = self._pane_for(getattr(tab, "id", "") or "")
        if pane is not None and pane is not getattr(self, "_active_pane", None):
            self.run_worker(self._switch_to(pane))

    # ── session actions ──────────────────────────────────────────────────

    def action_new_session(self) -> None:
        self.run_worker(self._prompt_new_session())

    @on(Button.Pressed, "#new-session")
    @work(group="new-session")
    async def _new_session_from_plus(self, event: Button.Pressed) -> None:
        """Open a blank session immediately, using the normal isolated lifecycle."""
        event.stop()
        if event.button.disabled:
            return
        event.button.disabled = True
        try:
            await self.spawn_session(f"Session {len(self._panes) + 1}")
        finally:
            event.button.disabled = False
            self.query_one("#prompt", PromptInput).focus()

    @on(SessionTab.CloseRequested)
    @work(group="close-session")
    async def _close_session_from_tab(self, event: SessionTab.CloseRequested) -> None:
        """Close the clicked session even if the active tab changes meanwhile."""
        event.stop()
        try:
            pane = next((pane for pane in self._panes if pane.sid == event.tab.id), None)
            if pane is not None and pane.kind == "child":
                await self._close_session(pane)
        finally:
            event.tab.close_requested = False

    def action_next_session(self) -> None:
        self._cycle_session(1)

    def action_prev_session(self) -> None:
        self._cycle_session(-1)

    def _cycle_session(self, delta: int) -> None:
        panes = getattr(self, "_panes", [])
        if len(panes) < 2:
            return
        try:
            idx = panes.index(self._active_pane)
        except ValueError:
            idx = 0
        self.run_worker(self._switch_to(panes[(idx + delta) % len(panes)]))

    def action_goto_session(self, number: int) -> None:
        """alt+<n>: jump straight to the nth session."""
        panes = getattr(self, "_panes", [])
        if 1 <= number <= len(panes):
            self.run_worker(self._switch_to(panes[number - 1]))

    # ── spawning child sessions ──────────────────────────────────────────

    def _supervisor(self) -> SessionSupervisor:
        """The child-process manager, created on first use."""
        sup = getattr(self, "_session_supervisor", None)
        if sup is None:
            from novacode_cli.sessions.supervisor import SessionSupervisor

            sup = SessionSupervisor(self._on_child_message)
            self._session_supervisor = sup
        return sup

    async def _prompt_new_session(self) -> None:
        """Ctrl+N: ask for a name + task, then spawn."""
        # QuestionModal comes from the module-level re-export above: the
        # ask_user_question path was the only user of a local re-import, and
        # keeping it shadowed the re-export (ruff F811).
        answer = await self.push_screen_wait(
            QuestionModal(
                {
                    "question": (
                        "New parallel session — name it, optionally with a task:\n"
                        "  fix-parser: add retry logic to the HTTP client"
                    )
                }
            )
        )
        # QuestionModal dismisses with {"response": QuestionResponse}, and
        # QuestionResponse is a TypedDict — so the answer is response["answer"],
        # NOT an attribute. Reading it as an attribute silently stringified the
        # whole dict and named the session "{'answer'".
        raw = ""
        if isinstance(answer, dict):
            response = answer.get("response")
            if isinstance(response, dict):
                raw = str(response.get("answer") or "")
            elif isinstance(response, str):
                raw = response
        elif isinstance(answer, str):
            raw = answer
        if not raw.strip():
            return
        name, _, task = raw.partition(":")
        await self.spawn_session(name.strip() or "session", task.strip())

    async def spawn_session(
        self,
        name: str,
        task: str = "",
        *,
        directory: Path | None = None,
        auto_approve: bool | None = None,
        resume_id: str | None = None,
        compact_on_resume: bool = False,
    ) -> Any | None:
        """Create a child session in a worktree or approved folder and show its tab."""
        import uuid

        from types import SimpleNamespace
        from novacode_cli.sessions import worktree as wt
        from novacode_cli.tui.session_pane import SessionPane

        approval_mode = (
            bool(getattr(self.session_state, "auto_approve", False))
            if auto_approve is None
            else auto_approve
        )
        sup = self._supervisor()
        if sup.at_capacity():
            self._log(
                Text(
                    "! Session limit reached — close one before starting another.",
                    style=themed("bold warning"),
                )
            )
            return

        sid = f"s-{uuid.uuid4().hex[:8]}"
        if directory is None:
            self._log(Text(f"◌ preparing worktree for “{name}”…", style=self._palette.primary))
            try:
                start = Path.cwd()
                info = await asyncio.to_thread(
                    lambda: wt.create_worktree(name, repo=wt.repo_root(start), session_id=sid)
                )
                if info.branch:
                    from novacode_cli.sessions.launch import trust_worktree

                    await asyncio.to_thread(trust_worktree, info.path)
            except Exception as e:  # noqa: BLE001 — surface, don't crash the TUI
                self._log(Text(f"✖ could not create worktree: {e}", style=themed("bold error")))
                return None
        else:
            from novacode_cli.sessions.launch import validate_approved_folder

            try:
                target = await asyncio.to_thread(validate_approved_folder, directory)
            except (OSError, ValueError):
                self._log(Text("✖ session folder is not Nova-approved.", style=themed("bold error")))
                return None
            info = SimpleNamespace(path=target, branch=None, warnings=[])

        for warn in info.warnings:
            self._log(Text(f"! {warn}", style=themed("warning")))

        saved = None
        history = None
        if resume_id:
            from novacode_cli.sessions.resume import resolve_saved_tab

            saved = await asyncio.to_thread(resolve_saved_tab, self.session_manager, resume_id)
            if Path(saved.project_root).resolve() != info.path.resolve():
                raise ValueError("Saved project changed while resuming; retry /tabs resume.")
            history = await asyncio.to_thread(self.session_manager.load_session, saved.session_id)
            if history is None:
                raise ValueError("Nova session was not found.")

        # Mount the pane immediately: agent build takes seconds and the UI must
        # never block on it.
        scroll = TranscriptScroll(id=f"pane-{sid}")
        await self.query_one("#panes", ContentSwitcher).mount(scroll)
        # ContentSwitcher only hides non-current children at COMPOSE time; one
        # mounted later stays visible and renders on top of the active pane. The
        # new (empty) pane then covered the running session's transcript, which
        # looked like everything had vanished. Hide it until switched to.
        scroll.display = False
        pane = SessionPane(
            sid=sid,
            title=name,
            scroll=scroll,
            kind="child",
            status="starting",
            worktree=info.path,
            branch=info.branch,
        )
        # A pane with no saved state inherits whatever is on the app when it is
        # switched to — including the previous pane's live widget refs. _render
        # reuses `_stream_msg` when it isn't None, so the child's reply streamed
        # into the ROOT pane's hidden widget and this tab stayed black. Start it
        # from a blank conversation instead.
        from novacode_cli.states.Session import SessionState
        from novacode_cli.tui.session_pane import fresh_state

        child_state = SessionState(auto_approve=approval_mode, no_splash=True)
        child_state.session_id = saved.session_id if saved else sid
        if saved:
            from novacode_cli.remote.session import connection_payload

            child_state.remote_connections = connection_payload(saved.remote_connections)
        pane.state = fresh_state(
            session_state=child_state,
            assistant_id=saved.assistant_id if saved else self.assistant_id,
            model_name=saved.model_name if saved else self.model_name,
            model_provider=saved.model_provider if saved else None,
        )
        pane.state["_home_visible"] = not (task or saved)
        self._bind_notification_source(pane)
        self._panes.append(pane)
        if history is not None:
            from novacode_cli.tui.scrollback import PAGE_ROWS, conversation_rows, saved_rows
            from novacode_cli.tui.session_transcript import history_card

            messages = history.messages
            rows = await asyncio.to_thread(conversation_rows, messages)
            older, recent = rows[:-PAGE_ROWS], rows[-PAGE_ROWS:]
            manager = self.session_manager
            session_id, thread_id = history.meta.session_id, history.meta.thread_id
            historical = bool(
                older or any(m.additional_kwargs.get("history_files") for m in messages)
            )
            if not historical:
                historical = await asyncio.to_thread(
                    (manager.sessions_dir / session_id / "history.jsonl").is_file
                )
            if historical:
                scroll.set_older_history(
                    lambda: [
                        *saved_rows(manager, session_id, messages, messages, thread_id=thread_id),
                        *older,
                    ]
                )
            if recent:
                await scroll.mount(
                    *(history_card(message, native_scrollback=True) for message in recent)
                )
        self._refresh_tabs()
        self._pending_task_for = getattr(self, "_pending_task_for", {})
        if task:
            # Register before spawning: the worker can emit ``ready`` before
            # Telegram topic creation yields back to this coroutine.
            self._pending_task_for[sid] = task
        # Switch to it. Without this the new tab merely EXISTS while the root
        # session stays active, so everything typed next goes to the root agent
        # and renders in the root transcript — the spawned session just sits
        # there never receiving a prompt, which reads as "the tab does nothing".
        await self._switch_to(pane)
        if pane not in self._panes:
            getattr(self, "_pending_task_for", {}).pop(sid, None)
            return None

        try:
            continuation: dict[str, Any] = {"resume_id": saved.session_id} if saved else {}
            if saved and compact_on_resume:
                continuation["compact_on_resume"] = True
            pane.start_task = asyncio.create_task(
                sup.spawn(
                    session_id=sid,
                    name=name,
                    worktree=info.path,
                    branch=info.branch,
                    assistant_id=(saved.assistant_id if saved else self.assistant_id)
                    or "nova-agent",
                    **continuation,
                )
            )
            child = await pane.start_task
        except asyncio.CancelledError:
            getattr(self, "_pending_task_for", {}).pop(sid, None)
            pane.status = "exited"
            if pane in self._panes:
                self._panes.remove(pane)
            if pane is self._active_pane:
                await self._switch_to(self._root_pane)
            await pane.scroll.remove()
            self._refresh_tabs()
            raise
        except Exception as e:  # noqa: BLE001
            getattr(self, "_pending_task_for", {}).pop(sid, None)
            pane.status = "crashed"
            self._refresh_tabs()
            self._log(Text(f"✖ could not start session: {e}", style=themed("bold error")))
            return None

        pane.child = child
        if pane not in self._panes:
            # A close can hide the tab while process creation is still pending.
            # Its cleanup worker waits for start_task and owns shutdown.
            return None
        if saved:
            from novacode_cli.remote.session import reconnect_remote

            for notice in await reconnect_remote(
                self._remote_owner_state(),
                connections=child_state.remote_connections,
            ):
                self._log(Text(notice, style="dim"))
            self._ensure_remote_consumer()
        await self._open_remote_topics(pane)
        note = Text()
        note.append(f"◆ you are now in session “{name}”\n", style=themed("bold success"))
        note.append(f"   {info.path}", style="dim")
        if info.branch:
            note.append(f"  ·  {info.branch}", style="dim")
        note.append("\n   alt+1 returns to the main session · /close ends this one", style="dim")
        self._log(note)
        return pane

    async def _on_child_message(self, sid: str, msg: dict) -> None:
        """Handle one JSONL frame from a child session."""
        from novacode_cli.sessions import protocol

        pane = self._pane_for(sid)
        if pane is None:
            return
        kind = msg.get("t")
        previous_status = pane.status
        communication = getattr(self, "_session_communication", None)

        if kind == "session_request":
            result = await self._session_messaging().handle(
                sid, msg.get("method", ""), msg.get("payload", {})
            )
            await self._supervisor()._send(
                pane.child,
                {
                    "t": "session_reply",
                    "id": msg.get("id"),
                    "result": result,
                },
            )
            return

        if kind == "ready":
            pane.status = "idle"
            state = (
                self.session_state if pane is self._active_pane else pane.state.get("session_state")
            )
            if state is not None:
                for key in ("session_id", "thread_id"):
                    if isinstance(msg.get(key), str) and msg[key]:
                        setattr(state, key, msg[key])
            if msg.get("model"):
                pane.state["model_name"] = msg["model"]
                if pane is self._active_pane:
                    self.model_name = msg["model"]
            if "model_provider" in msg:
                pane.state["_model_provider"] = msg["model_provider"]
                if pane is self._active_pane:
                    self._model_provider = msg["model_provider"]
            if "reasoning_effort" in msg:
                pane.state["_reasoning_effort"] = msg["reasoning_effort"]
                if pane is self._active_pane:
                    self._reasoning_effort = msg["reasoning_effort"]
                    self._status_tail = None
            if isinstance(msg.get("todos"), list):
                pane.state["_todos"] = msg["todos"]
                if state is not None:
                    state.todos = msg["todos"]
                if pane is self._active_pane:
                    self._todos = msg["todos"]
                    self._paint_todos(self._todos)
            # Send the task it was spawned with, now that it can accept one.
            task = getattr(self, "_pending_task_for", {}).pop(sid, None)
            if task:
                await self._send_child_prompt(pane, task)
                pane.status = "running"

        elif kind == "ev":
            event = protocol.decode_event(msg)
            if event is not None:
                if (
                    communication is not None
                    and isinstance(event, ev.AssistantMessage)
                    and not event.is_subagent
                ):
                    communication.child_answer(sid, event.text, msg.get("prompt_id"))
                pane.event_prompt_id = msg.get("prompt_id")
                try:
                    await self._deliver(pane, event)
                finally:
                    pane.event_prompt_id = None

        elif kind == "interrupt":
            pane.status = "needs-approval"
            pane.pending_interrupt = msg
            # Remote connection alone never authorizes tool execution.
            from_remote = str(msg.get("kind") or "tool") in {
                "tool",
                "plan",
                "question",
            } and NovaApp._remote_approval_origin(self, pane)
            if pane is self._active_pane or from_remote:
                # @work: returns a Worker, not an awaitable. The handler shows
                # approval modals via push_screen_wait, which Textual only
                # permits inside a worker — child interrupts arrive on the
                # supervisor's raw stdout-reader task, so without @work the
                # push raised NoActiveWorker and every child approval failed
                # closed to a silent reject ("User rejected the tool call").
                self._handle_child_interrupt(pane)
            else:
                # Never steal the screen for a background session: flag the tab
                # and present it when the user switches there.
                with contextlib.suppress(Exception):
                    self.session_state.add_notification(
                        "warn",
                        f"{pane.title}: approval needed",
                        "A background session is waiting for a decision.",
                        "sessions",
                    )

        elif kind == "turn_done":
            pane.status = "running" if msg.get("running") else "idle"
            if communication is not None:
                communication.child_done(sid, msg.get("id", ""), bool(msg.get("ok")))
            if not pane.remote_turns or getattr(
                pane.remote_turns[0], "prompt_id", msg.get("id")
            ) == msg.get("id"):
                await self._finish_remote_turn(pane)

        elif kind == "notification":
            from datetime import datetime
            from novacode_cli.states.Session import Notification

            try:
                data = dict(msg["notification"])
                if isinstance(data.get("timestamp"), str):
                    data["timestamp"] = datetime.fromisoformat(data["timestamp"])
                notification = Notification(**data)
                state = pane.state.get("session_state")
                if state is not None:
                    state.notifications.appendleft(notification)
                self._desktop_notification(pane.sid, notification)
            except (KeyError, ValueError, TypeError):
                logger.warning("Invalid child notification frame")

        elif kind == "jobs":
            registry = self._tasks_registry(pane)
            registry.update(msg.get("jobs", []))
            if pane is self._active_pane:
                self._refresh_tasks_bar()

        elif kind == "job_logs":
            future = getattr(pane, "job_log_waiters", {}).get(msg.get("request_id"))
            if future is not None and not future.done():
                future.set_result(str(msg.get("output") or "")[-20000:])

        elif kind == "error":
            await self._deliver(pane, ev.Error(message=str(msg.get("message") or "")))

        elif kind == "exited":
            pane.status = "crashed" if msg.get("crashed") else "exited"
            if communication is not None:
                communication.child_exited(sid)
            self._tasks_registry(pane).mark_exited()
            for future in getattr(pane, "job_log_waiters", {}).values():
                if not future.done():
                    future.set_result(None)
            if pane is self._active_pane:
                self._refresh_tasks_bar()
            while pane.remote_turns:
                await self._finish_remote_turn(pane, error=f"✖ Session “{pane.title}” ended.")

        self._sync_child_activity(pane)
        # The 250ms animation timer handles unread counts and stream activity.
        # Only lifecycle transitions require an immediate tab-bar refresh.
        if kind != "ev" or pane.status != previous_status:
            self._refresh_tabs()

    def _sync_child_activity(self, pane) -> None:
        """Let the selected child drive the same status animation as the main tab."""
        if pane.kind != "child":
            return
        busy = pane.status == "running"
        previous = pane.state.get("_turn_active", False)
        if busy and not previous:
            pane.state["_turn_start"] = time.monotonic()
        pane.state["_turn_active"] = busy
        if not busy:
            pane.state["_activity"] = (
                "awaiting approval" if pane.status == "needs-approval" else "ready"
            )
        elif not previous:
            pane.state["_activity"] = "working"
        if pane is getattr(self, "_active_pane", None):
            self._turn_active = busy
            self._turn_start = pane.state.get("_turn_start", 0.0)
            if not busy or not previous:
                self._activity = pane.state["_activity"]
            if busy != previous:
                self._schedule_status_tick()

    @work
    async def _handle_child_interrupt(self, pane) -> None:
        """Present a child's approval in this UI and send the decision back.

        Reuses ``_handle_interrupt`` verbatim, so a spawned session gets exactly
        the same modals as the local one. ``session_state`` is swapped for the
        duration so "remember for this session" and auto-approve apply to the
        CHILD, not the root conversation.
        """
        msg = pane.pending_interrupt
        if msg is None:
            return
        pane.pending_interrupt = None

        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        request = ev.InterruptRequest(
            kind=str(msg.get("kind") or "tool"), payload=msg.get("payload"), future=fut
        )
        prev_state = self.session_state
        proxy = pane.state.get("session_state")
        from_remote = request.kind in {"tool", "plan", "question"} and (
            NovaApp._remote_approval_origin(self, pane)
        )
        try:
            if from_remote and request.kind == "question":
                fut.set_result(
                    await self._ask_remote_question(request.payload, msg=from_remote, pane=pane)
                )
            elif from_remote:
                await self._handle_interrupt(request, pane=pane)
            else:
                if proxy is not None:
                    self.session_state = proxy
                await self._handle_interrupt(request)
            result = await fut
        except Exception:  # noqa: BLE001 — never leave the child blocked
            result = None
        finally:
            if not from_remote:
                self.session_state = prev_state

        if from_remote and pane.status != "needs-approval":
            return
        await self._supervisor().reply_interrupt(pane.sid, str(msg.get("id")), result)
        pane.status = "running"
        self._sync_child_activity(pane)
        self._refresh_tabs()

    async def _close_session(self, pane) -> None:
        """Close a spawned session and report what happened to its worktree."""
        from novacode_cli.sessions import worktree as wt

        if pane.kind == "root":
            self._log(Text("The main session can't be closed.", style=themed("warning")))
            return

        if pane not in self._panes:
            return
        index = self._panes.index(pane)
        self._panes.remove(pane)
        NovaApp._cancel_remote_approvals(self, pane)
        if pane is self._active_pane:
            self._tab_switch_generation += 1
            async with self._pane_render_lock:
                self._select_pane(self._root_pane)
        self._refresh_tabs()
        # Hide immediately; graceful shutdown and Git cleanup may take seconds.
        # Keep the transcript mounted until shutdown succeeds so a failed stop
        # can restore a visible, controllable tab.
        try:
            if pane.start_task is not None:
                await asyncio.shield(asyncio.gather(pane.start_task, return_exceptions=True))
            child = await self._supervisor().close(pane.sid)
            if child is not None and child.alive:
                raise RuntimeError("the session process is still running")
        except Exception as exc:  # noqa: BLE001 — restore control on failed shutdown
            pending = self._tab_mounts.get(pane.sid)
            if pending is not None and not pending.is_done:
                await pending
            self._panes.insert(min(index, len(self._panes)), pane)
            self._refresh_tabs()
            self._log(
                Text(f"✖ could not close session “{pane.title}”: {exc}", style=themed("bold error"))
            )
            return
        while pane.remote_turns:
            await self._finish_remote_turn(pane, error=f"✖ Session “{pane.title}” was closed.")
        await self._close_remote_topics(pane)

        # Worktree cleanup runs only after the process is gone: on Windows a
        # directory a live process holds open cannot be removed. Work is never
        # destroyed — a dirty or committed worktree is kept and reported.
        outcome = ""
        if pane.worktree is not None and pane.branch:
            with contextlib.suppress(Exception):
                repo = wt.repo_root(Path.cwd())
                if repo is not None:
                    outcome = await asyncio.to_thread(wt.remove_worktree, pane.worktree, repo=repo)

        with contextlib.suppress(Exception):
            await pane.scroll.remove()

        note = f"◆ session “{pane.title}” closed"
        if outcome:
            note += f" — worktree {outcome}"
        if pane.branch and "removed" not in outcome:
            note += f" (branch {pane.branch})"
        self._log(Text(note, style=themed("primary")))

    def _schedule_prune(self) -> None:
        """Coalesce transcript pruning into one pass per refresh cycle.

        ``_prune_transcript`` is called from ``_log`` and ``_mount`` — i.e. once
        per log line and once per mounted widget. Each call that trips the cap
        does a synchronous ``remove_children``, which makes Textual walk the full
        descendant set of every removed node and then re-layout the transcript.
        A burst of log lines therefore paid that cost repeatedly, and because
        ``_log`` mounts without awaiting, a later prune faced every queued mount
        at once. The stall watchdog recorded 30 freezes totalling ~4,188s with
        the loop blocked in ``_prune_transcript -> remove_children ->
        dom.walk_children``.

        Deferring to ``call_after_refresh`` means N mounts in a burst produce ONE
        prune, and it runs after the pending mounts have been processed so the
        child count it sees is accurate. (Not ``set_timer(0, ...)``: Textual's
        timer divides by its interval and raises ZeroDivisionError at 0.)
        """
        if self._prune_scheduled:
            return
        self._prune_scheduled = True
        self.call_after_refresh(self._run_scheduled_prune)

    def _run_scheduled_prune(self) -> None:
        """Callback for :meth:`_schedule_prune`."""
        self._prune_scheduled = False
        self._prune_transcript()

    def _prune_transcript(self) -> None:
        """Cap the transcript: drop the oldest widgets once it grows too large.

        Skips the in-progress widgets we still hold references to (streaming
        answer/reasoning, open tool/subagent cards, todo, /init tracker) so a
        live turn is never disturbed.
        """
        try:
            tr = self._transcript()
        except NoMatches:
            return
        from novacode_cli.tui.scrollback import Scrollback

        children = [child for child in tr.children if not isinstance(child, Scrollback)]
        child_ids = {id(child) for child in children}
        # Fast path: the weight scan below walks every child's whole subtree,
        # and this runs once per refresh cycle while lines stream. When the
        # child set is unchanged and we are comfortably under both caps, skip
        # it — streaming output inside existing children can only drift the
        # cached total by the margin before the next full scan re-syncs.
        if (
            child_ids == getattr(self, "_prune_seen_ids", None)
            and getattr(self, "_prune_cached_total", 0) < _MAX_TRANSCRIPT_CHARS * 0.9
            and len(children) <= int(_MAX_TRANSCRIPT_WIDGETS * 0.9)
            and getattr(self, "_prune_cached_nodes", 0) < _MAX_TRANSCRIPT_NODES * 0.9
        ):
            return
        self._prune_seen_ids = child_ids
        # A widget-count cap alone permits hundreds of large output/markdown
        # bodies. Bound display history by content size as well; agent context
        # and persisted session history are independent of these widgets.
        weights = []
        node_counts = []
        for child in children:
            nodes = 0
            weight = child.unmounted_detail_chars if isinstance(child, CodeModePanel) else 0
            for node in child.walk_children(with_self=True):
                nodes += 1
                if isinstance(node, OutputLog):
                    weight += node._output_chars
                elif isinstance(node, Static):
                    content = node.content
                    if isinstance(content, (str, Text)):
                        weight += len(content)
                    elif isinstance(content, Markdown):
                        weight += len(content.markup)
            weights.append(weight)
            node_counts.append(nodes)
        total_chars = sum(weights)
        total_nodes = sum(node_counts)
        over_count = len(children) > _MAX_TRANSCRIPT_WIDGETS
        over_chars = total_chars > _MAX_TRANSCRIPT_CHARS
        over_nodes = total_nodes > _MAX_TRANSCRIPT_NODES and len(children) > _TRANSCRIPT_MIN_ROWS
        if not over_count and not over_chars and not over_nodes:
            self._prune_cached_total = total_chars
            self._prune_cached_nodes = total_nodes
            return
        protected: set[int] = {
            id(w)
            for w in (
                self._stream_msg,
                self._reason_msg,
                self._tool_group,
                *(t[0] for t in self._tool_components.values()),
                *(s[0] for s in self._subagent_widgets.values()),
            )
            if w is not None
        }
        if self._last_tool is not None:
            protected.add(id(self._last_tool[0]))
        to_remove = []
        # Oldest first; stop once we're back at the low-water mark.
        target_count = _TRANSCRIPT_LOW_WATER if over_count else len(children)
        target_chars = _TRANSCRIPT_CHARS_LOW_WATER if over_chars else total_chars
        target_nodes = _TRANSCRIPT_NODES_LOW_WATER if over_nodes else total_nodes
        remaining = len(children)
        for w, weight, nodes in zip(children, weights, node_counts):
            if (
                remaining <= target_count
                and total_chars <= target_chars
                and (total_nodes <= target_nodes or remaining <= _TRANSCRIPT_MIN_ROWS)
            ):
                break
            if id(w) not in protected and not w.has_class("ralph-active"):
                to_remove.append(w)
                remaining -= 1
                total_chars -= weight
                total_nodes -= nodes
        if not to_remove:
            return
        # ONE batched removal, not N individual ones. Widget.remove() returns an
        # AwaitRemove and posts its own message; calling it in a loop queued one
        # removal per widget, and since this method is sync none were awaited.
        # Under a fast log burst the queue outran the event loop — the
        # transcript reached 800+ widgets against a 400 cap, and Textual could
        # not drain its pending messages. remove_children() does the whole batch
        # in one operation (measured: an 800-line burst 7.4 s -> 2.9 s).
        if isinstance(tr, TranscriptScroll):
            try:
                tr.archive_removed(to_remove)
            except OSError:
                logger.warning("Could not archive transcript scrollback", exc_info=True)
        try:
            tr.remove_children(to_remove)
        except Exception:  # noqa: BLE001 — pruning must never break rendering
            pass
        # The surviving set is the truth after a removal: record its total so
        # the fast path resumes from accurate numbers.
        self._prune_seen_ids = {
            id(child) for child in children if id(child) not in {id(w) for w in to_remove}
        }
        self._prune_cached_total = total_chars
        self._prune_cached_nodes = total_nodes

    def _scroll_end(self, *, force: bool = False) -> None:
        """Scroll the transcript to the newest content.

        Args:
            force: Explicit navigation may pass True to jump to the bottom.
                Automatic updates respect the reader's scroll position by default.
        """
        if self._replaying_history:
            return
        if force or self._follow_tail:
            try:
                transcript = self._transcript()
                if force:
                    transcript.scroll_end(animate=False, immediate=True)
                else:
                    transcript.call_after_refresh(self._follow_latest_after_refresh, transcript)
            except NoMatches:
                pass
        self._update_jump_latest()

    def _follow_latest_after_refresh(self, transcript: TranscriptScroll) -> None:
        """Recheck reader intent before a deferred scroll can move the viewport."""
        if self._follow_tail and transcript is self._transcript():
            transcript.scroll_end(animate=False, immediate=True)

    def _update_jump_latest(self, *, measure: bool = False) -> None:
        """Show the "jump to latest" affordance only while not following the tail.

        Driven by the ``_follow_tail`` intent flag rather than the instantaneous
        scroll geometry: content growth moves the bottom without the user moving,
        so geometry alone would flash the button on every streaming repaint.

        Args:
            measure: Recompute the "N lines below" count. Only pass True from a
                real user scroll. Automatic calls (streaming flushes, new content)
                leave the label alone: the count is measured from the bottom, so
                it would otherwise climb on every flush while the user sits still,
                re-rendering the footer ~10x/sec and reading as the scrollbar
                being pushed toward the button.
        """
        try:
            tr = self._transcript()
        except NoMatches:
            return
        try:
            # The row owns visibility (it is the full-width, transparent strip);
            # the inner button owns the text and click/keyboard interaction.
            row = self._w("#jump-latest-row", Horizontal)
            if not self._follow_tail and measure:
                # Show how far back the user is, so the affordance is informative.
                rows = max(0, int(tr.max_scroll_y - tr.scroll_y))
                label = f"↓ Jump to latest  ({rows} lines below)"
                # Only touch the widget when the text actually changes.
                button = self._w("#jump-latest", Button)
                if label != self._jump_latest_label or button.label.plain != label:
                    self._jump_latest_label = label
                    width_changed = len(label) != len(button.label.plain)
                    button.label = Text(label, style="bold")
                    if width_changed:
                        button.refresh(layout=True)
            row.set_class(not self._follow_tail, "active")
        except NoMatches:
            pass

    def on_transcript_scroll_at_end_changed(self, event: TranscriptScroll.AtEndChanged) -> None:
        """Toggle the jump-to-latest button when the transcript reaches/leaves the end."""
        if event.scroll is self._transcript():
            self._update_jump_latest(measure=True)

    def _track_transcript_scroll(
        self, scroll: TranscriptScroll, old_y: float, new_y: float
    ) -> None:
        """Track scroll intent before any deferred follow-tail callback can run.

        Only the active pane's scroll region counts — a background session
        scrolling must not change what the visible transcript is doing.
        """
        try:
            if scroll is not self._transcript():
                return
        except NoMatches:
            return
        if scroll.is_vertical_scroll_end:
            # Hiding/showing a pane can clamp its scroll offset downward. At
            # the bottom that is layout, not an instruction to stop following.
            self._follow_tail = True
        elif new_y < old_y:
            # The viewport moved up: the user is reading history, so stop
            # auto-scrolling. (Content growth never moves scroll_y, so this can
            # only be a real user scroll.)
            self._follow_tail = False
        self._update_jump_latest(measure=True)

    def action_jump_latest(self) -> None:
        """Scroll the transcript to the newest message (ctrl+end / button click)."""
        self._follow_tail = True
        self._jump_latest_label = ""
        self._scroll_end(force=True)

    @on(Button.Pressed, "#jump-latest")
    def _jump_latest_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_jump_latest()

    async def _mount(self, widget) -> None:
        # Any non-tool content closes the current tool group so transcript order
        # stays correct and the next tool burst starts a fresh group.
        self._close_tool_group()
        await self._transcript().mount(widget)
        self._schedule_prune()
        # Automatic scroll: new content follows the tail only if the user is
        # still following it (see _follow_tail).
        self._scroll_end(force=False)

    def _remote_send(self, text: str) -> None:
        """Send a one-off status line to the remote platform during a remote turn.

        Reserved for low-frequency notices. Per-tool / per-subagent activity goes
        to the session's live status message (see :meth:`_feed_remote`) rather
        than flooding the chat.
        """
        msg = self._remote_msg
        if msg is None:
            return
        try:
            import asyncio

            # Track the task so it isn't garbage-collected mid-send and so
            # exceptions surface rather than vanish (fire-and-forget pitfall).
            task = asyncio.create_task(msg.reply_fn(f"{text}"))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except Exception:  # noqa: BLE001
            pass

    # ── remote: one chat, several sessions ───────────────────────────────

    def _remote_sessions(self) -> dict[str, str]:
        """sid -> name of every live session ("main" is the in-process one)."""
        from novacode_cli.remote.routing import ROOT

        out = {ROOT: "main"}
        for pane in getattr(self, "_panes", []):
            if pane.kind == "child" and pane.status not in ("crashed", "exited"):
                out[pane.sid] = pane.title
        return out

    def _remote_label(self, pane) -> str:
        """The session's name for remote messages, or "" when it is the only one."""
        if len(self._remote_sessions()) < 2:
            return ""
        return "main" if pane is None or pane.kind == "root" else pane.title

    def _feed_remote(self, pane, event) -> None:
        """Feed a stream event to the remote status of the session it belongs to."""
        from novacode_cli.remote.status import feed
        from novacode_cli.remote.streaming import RemoteAnswerStream

        try:
            if isinstance(event, ev.FileOp) and getattr(event.record, "read_image", None):
                self._remote_read_image(pane, str(event.record.read_image))
            owner = pane or getattr(self, "_root_pane", None)
            if owner is not None:
                if getattr(owner, "remote_snapshot", None) is None:
                    owner.remote_snapshot = RemoteAnswerStream(None)
                owner.remote_snapshot.feed(event)
                for _target, status, answer in owner.remote_mirrors.values():
                    feed(status, event)
                    answer.feed(event)
            if pane is None or pane.kind == "root":
                if self._remote_status is not None:
                    feed(self._remote_status, event)
                if self._remote_answer is not None:
                    self._remote_answer.feed(event)
                for _target, status, answer in self._local_remote_streams:
                    feed(status, event)
                    answer.feed(event)
                return
            if pane.remote_turns:
                turn = pane.remote_turns[0]
                event_pid = getattr(pane, "event_prompt_id", None)
                if event_pid is not None and getattr(turn, "prompt_id", event_pid) != event_pid:
                    return
                if turn.status is not None:
                    feed(turn.status, event)
                if getattr(turn, "answer_stream", None) is not None:
                    turn.answer_stream.feed(event)
                if isinstance(event, ev.AssistantMessage) and (event.text or "").strip():
                    turn.answer = event.text  # the last one is the answer
        except Exception:  # noqa: BLE001 — the chat mirror must never break rendering
            pass

    def _remote_read_image(self, pane, path: str) -> None:
        """Send an image the agent read to every remote showing this session.

        The bridges' own turns do this in ``remote.processor``; a TUI turn
        reaches them only through these targets.
        """
        from novacode_cli.config.config import settings

        owner = pane or getattr(self, "_root_pane", None)
        targets = [target for target, _s, _a in getattr(owner, "remote_mirrors", {}).values()]
        if pane is None or pane.kind == "root":
            root = settings.get_workspace_root() or Path.cwd()
            targets += [target for target, _s, _a in self._local_remote_streams]
            if self._remote_msg is not None:
                targets.append(self._remote_msg)
        else:
            root = pane.worktree or getattr(pane.child, "worktree", None)
            event_pid = getattr(pane, "event_prompt_id", None)
            if pane.remote_turns and getattr(pane.remote_turns[0], "prompt_id", event_pid) == event_pid:
                targets.append(pane.remote_turns[0].msg)
        for target in {id(t): t for t in targets}.values():
            send = getattr(target, "read_image_fn", None)
            if send is not None and root is not None:
                task = asyncio.create_task(send(path, str(root)))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

    async def _remote_route(self, msg: Any) -> bool:
        """Send ``msg`` to its session. True when it was handled here (another
        session, or a session command); False when it is for the main session.
        """
        from novacode_cli.remote.routing import ROOT, RemoteRouter

        approvals = getattr(self, "_remote_approvals", None)
        if approvals is not None and await approvals.handle(msg):
            return True
        panel = getattr(self, "_remote_command_panel", None)
        if panel is not None and await panel.handle(msg):
            return True
        router = getattr(self, "_remote_router", None)
        if router is None:
            router = self._remote_router = RemoteRouter()
        sessions = self._remote_sessions()
        text = (getattr(msg, "text", "") or "").strip()
        if text.startswith("/"):
            command, separator, arguments = text.partition(" ")
            text = command.split("@", 1)[0] + separator + arguments
            msg.text = text
        low = text.lower()
        route_ctx = getattr(msg, "route", None)
        if not isinstance(route_ctx, dict):
            route_ctx = {}

        async def reply(body: str) -> None:
            route_ctx["sid"] = route_ctx.get("sid") or ROOT
            with contextlib.suppress(Exception):
                await msg.reply_fn(body)

        async def route_prompt() -> bool:
            from novacode_cli.sessions.messaging import MessageError

            try:
                route = router.resolve(msg, sessions)
            except MessageError as exc:
                await reply(str(exc))
                return True
            if route is None:
                await reply(
                    "This topic's session has ended. Send /sessions to see what is running."
                )
                return True
            msg.text = route.text
            route_ctx["sid"] = route.sid
            if route.sid == ROOT:
                return False
            pane = self._pane_for(route.sid)
            if pane is None:
                return False
            from novacode_cli.remote.processor import is_stop_command

            if is_stop_command(msg.text):  # the phone's Stop button: as Esc in that tab
                if pane.status not in ("running", "needs-approval"):
                    await reply("Nothing is running.")
                    return True
                NovaApp._cancel_remote_approvals(self, pane)
                await self._supervisor().cancel(pane.sid)
                await reply(f"⏹ Stopped **{pane.title}**.")
                return True
            asked = getattr(pane, "remote_question", None)
            if (
                asked is not None
                and not asked.done()
                and not msg.text.startswith("/")
                and not getattr(msg, "images", None)
            ):
                asked.set_result(msg)
                return True
            await self._remote_child_turn(pane, msg)
            return True

        # Captions are prompts, never launch/close confirmations or commands.
        if getattr(msg, "images", None):
            return await route_prompt()

        if (
            getattr(msg, "platform", None) is not None
            and getattr(msg.platform, "value", "") == "telegram"
        ):
            if await self._handle_telegram_launch_message(msg, text):
                return True
            if await self._handle_telegram_tab_close_selection(msg, text):
                return True
            if await self._handle_telegram_project_selection(msg, text):
                return True

        if low in ("/tab close", "/tabs close", "/session close"):
            await self._request_telegram_tab_close(msg)
            return True
        if low in ("/sessions", "/session", "/tabs"):
            await reply(self._remote_sessions_text(msg))
            return True
        if low == "/tab" or low.startswith(("/tab ", "/tab@")):
            command = low.split(maxsplit=1)[1] if len(low.split(maxsplit=1)) > 1 else ""
            if command.split("@", 1)[0] == "close":
                await self._request_telegram_tab_close(msg)
            elif command in ("", "new", "launch"):
                requested = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
                await self._request_telegram_session_launch(msg, requested)
            else:
                await reply("Usage: `/tab` to start a session or `/tab close` to close one.")
            return True
        if low.startswith("/use"):
            name = text[4:].strip()
            sid = router.match(name, sessions) if name else None
            if sid is None:
                await reply(f"No session “{name}”. {self._remote_sessions_text(msg)}")
                return True
            router.default[msg.chat_id] = sid
            await reply(f"● Plain messages here now go to **{sessions[sid]}**.")
            return True
        if low.startswith("/new"):
            name, _, task = text[4:].strip().partition(":")
            if not name.strip():
                await reply("Usage: `/new <name>` or `/new <name>: <task>`")
                return True
            await reply(f"◌ Starting session **{name.strip()}**…")
            await self.spawn_session(name.strip(), task.strip())
            return True

        if low.startswith("/session launch"):
            await self._request_telegram_session_launch(msg, text[len("/session launch") :].strip())
            return True

        natural_launch = self._parse_natural_launch_intent(text)
        if natural_launch:
            phrase, task = natural_launch
            await self._request_telegram_session_launch(msg, phrase, task=task)
            return True

        return await route_prompt()

    async def _handle_telegram_launch_message(self, msg: Any, text: str) -> bool:
        """Consume scoped launch confirmations before they reach an agent turn."""
        match = re.fullmatch(r"\s*(Launch|Cancel)\s+([a-f0-9]{12})\s*", text, re.IGNORECASE)
        if not match:
            return False
        request_id = match.group(2).lower()
        pending = getattr(self, "_remote_launch_approvals", {}).get(request_id)
        if pending is None:
            body = "That launch request has already completed or expired. Send `/tab` to start a new one."
            if NovaApp._has_telegram_picker(self, msg):
                await msg.reply_fn(body)
            else:
                await NovaApp._clear_telegram_keyboard(self, msg, body)
            return True
        if (
            str(msg.sender_id) != pending["sender_id"]
            or str(msg.chat_id) != pending["chat_id"]
            or msg.thread_id != pending["thread_id"]
        ):
            await msg.reply_fn(
                "This confirmation belongs to another requester or topic. Send `/tab` for your own request."
            )
            return True
        if time.monotonic() >= pending["expires"]:
            self._remote_launch_approvals.pop(request_id, None)
            with contextlib.suppress(Exception):
                await NovaApp._clear_telegram_keyboard(
                    self, msg, f"Launch request {request_id} expired. Send `/tab` again."
                )
            return True
        self._remote_launch_approvals.pop(request_id, None)
        if match.group(1).lower() == "cancel":
            await NovaApp._clear_telegram_keyboard(
                self, msg, f"Cancelled launch request {request_id}."
            )
            return True
        # Consume permission and retire the keyboard before awaiting startup.
        # A second click cannot launch twice or leave these buttons active.
        await NovaApp._clear_telegram_keyboard(
            self, msg, "Launch approved. Starting the session tab…"
        )
        try:
            request = pending["request"]
            from novacode_cli.sessions.launch import validate_approved_folder

            folder = await asyncio.to_thread(validate_approved_folder, request["folder"])
            pane = await self.spawn_session(
                request["name"],
                request["task"],
                directory=folder,
                auto_approve=request.get("auto_approve", False),
            )
            if pane is None:
                raise RuntimeError("Nova could not start a tab for that folder.")
            router = getattr(self, "_remote_router", None)
            topic = router.topic_of(msg.chat_id, pane.sid) if router else None
            link = ""
            if topic:
                chat = str(msg.chat_id)
                internal = chat[4:] if chat.startswith("-100") else chat
                link = f"\nTelegram topic: https://t.me/c/{internal}/{topic}"
            await msg.reply_fn(
                f"Opened session tab **{pane.title}** for `{folder}`. "
                f"The initial task is queued for this session.{link}"
            )
        except Exception as exc:
            await msg.reply_fn(f"Could not launch the session: {exc}")
        return True

    async def _request_telegram_session_launch(
        self, msg: Any, requested_folder: str, *, task: str = ""
    ) -> None:
        """Show approved project buttons for a Telegram session launch request."""
        from novacode_cli.sessions.launch import approved_projects

        name = None
        NovaApp._reset_telegram_pickers(self, msg)
        if requested_folder:
            task_match = re.search(
                r"(?:^|\s)--task(?:=|\s+)(?:\"([^\"]*)\"|'([^']*)'|(.+?))(?=\s+--|$)",
                requested_folder,
            )
            name_match = re.search(
                r"(?:^|\s)--name(?:=|\s+)(?:\"([^\"]*)\"|'([^']*)'|([^\s]+))",
                requested_folder,
            )
            if task_match and not task:
                task = next((part for part in task_match.groups() if part is not None), "")
            if name_match:
                name = next((part for part in name_match.groups() if part is not None), None)

        projects = await asyncio.to_thread(approved_projects)
        if not projects:
            await NovaApp._clear_telegram_keyboard(
                self, msg, "There are no existing Nova-approved project folders to choose from."
            )
            return
        if msg.sender_id is None:
            await msg.reply_fn(
                "Telegram did not provide a stable sender ID; launch approval is unavailable."
            )
            return

        labels = {f"{index}. {path.name}": str(path) for index, path in enumerate(projects, 1)}
        key = self._telegram_picker_key(msg)
        pickers = getattr(self, "_remote_project_pickers", None)
        if pickers is None:
            pickers = self._remote_project_pickers = {}
        pickers[key] = {
            "choices": labels,
            "task": task.strip(),
            "name": name,
            "expires": time.monotonic() + 300,
        }
        hint = f"Your task: {task.strip()}\n\n" if task.strip() else ""
        await self._post_telegram_keyboard(
            msg,
            f"{hint}Choose an approved project folder for the new session tab:",
            list(labels),
        )
        NovaApp._arm_telegram_picker_expiry(self, msg, pickers, key)

    @staticmethod
    def _telegram_picker_key(msg: Any) -> tuple[str, str, str]:
        return (str(msg.sender_id), str(msg.chat_id), str(msg.thread_id or ""))

    def _reset_telegram_pickers(self, msg: Any) -> None:
        """A new picker supersedes earlier choices in the same request scope."""
        key = NovaApp._telegram_picker_key(msg)
        for attr in ("_remote_project_pickers", "_remote_tab_closers"):
            getattr(self, attr, {}).pop(key, None)
        approvals = getattr(self, "_remote_launch_approvals", {})
        for request_id, record in list(approvals.items()):
            if (record["sender_id"], record["chat_id"], str(record["thread_id"] or "")) == key:
                approvals.pop(request_id, None)

    def _has_telegram_picker(self, msg: Any) -> bool:
        key = NovaApp._telegram_picker_key(msg)
        if any(
            key in getattr(self, attr, {})
            for attr in ("_remote_project_pickers", "_remote_tab_closers")
        ):
            return True
        return any(
            (record["sender_id"], record["chat_id"], str(record["thread_id"] or "")) == key
            for record in getattr(self, "_remote_launch_approvals", {}).values()
        )

    def _arm_telegram_picker_expiry(self, msg: Any, records: dict, key: Any) -> None:
        """Expire idle keyboards; an old timer cannot clear a replacement picker."""
        if not getattr(self, "is_running", False):
            return
        record = records.get(key)
        if record is None:
            return

        async def expire() -> None:
            if records.get(key) is not record:
                return
            records.pop(key, None)
            with contextlib.suppress(Exception):
                await NovaApp._clear_telegram_keyboard(
                    self, msg, "Tab picker expired. Send `/tab` or `/tab close` again."
                )

        self.set_timer(max(0.01, record["expires"] - time.monotonic()), expire)

    async def _post_telegram_keyboard(self, msg: Any, text: str, choices: list[str]) -> None:
        """Send a keyboard through the current Telegram bridge, with a text fallback."""
        route = getattr(msg, "route", {}) or {}
        for bridge in self._remote_telegram_bridges():
            if str(bridge._config.chat_id) == str(msg.chat_id):
                rows = [choices[index : index + 2] for index in range(0, len(choices), 2)]
                if await bridge.post_keyboard(
                    text,
                    rows,
                    thread_id=msg.thread_id,
                    sid=route.get("sid") or "root",
                    reply_to_message_id=getattr(msg, "message_id", None),
                ):
                    return
        fallback = text + "\n\n" + "\n".join(f"• {choice}" for choice in choices)
        await msg.reply_fn(fallback)

    async def _clear_telegram_keyboard(self, msg: Any, text: str) -> None:
        route = getattr(msg, "route", {}) or {}
        get_bridges = getattr(self, "_remote_telegram_bridges", lambda: [])
        for bridge in get_bridges():
            if str(bridge._config.chat_id) != str(msg.chat_id):
                continue
            try:
                if await bridge.remove_keyboard(
                    text,
                    thread_id=msg.thread_id,
                    sid=route.get("sid") or "root",
                    reply_to_message_id=getattr(msg, "message_id", None),
                ):
                    return
            except Exception:
                logger.warning("Could not remove Telegram tab picker", exc_info=True)
        await msg.reply_fn(text)

    async def _handle_telegram_project_selection(self, msg: Any, text: str) -> bool:
        """Accept a project button only from the requester in the originating topic."""
        if getattr(msg, "sender_id", None) is None:
            return False
        key = self._telegram_picker_key(msg)
        pending = getattr(self, "_remote_project_pickers", {}).get(key)
        if pending is None or text not in pending["choices"]:
            return False
        if time.monotonic() >= pending["expires"]:
            self._remote_project_pickers.pop(key, None)
            await NovaApp._clear_telegram_keyboard(
                self, msg, "Project picker expired. Send `/tab` again."
            )
            return True
        self._remote_project_pickers.pop(key, None)
        await self._queue_telegram_launch_approval(
            msg,
            pending["choices"][text],
            name=pending["name"],
            task=pending["task"],
        )
        return True

    async def _request_telegram_tab_close(self, msg: Any) -> None:
        """Show running child tabs as Telegram buttons for the requesting user."""
        NovaApp._reset_telegram_pickers(self, msg)
        if getattr(msg, "sender_id", None) is None:
            await msg.reply_fn(
                "Telegram did not provide a stable sender ID; tab closing is unavailable."
            )
            return
        panes = [
            pane
            for pane in getattr(self, "_panes", [])
            if pane.kind == "child" and pane.status not in ("crashed", "exited")
        ]
        if not panes:
            await NovaApp._clear_telegram_keyboard(
                self, msg, "There are no running session tabs to close."
            )
            return
        choices = {f"{index}. {pane.title}": pane.sid for index, pane in enumerate(panes, 1)}
        key = self._telegram_picker_key(msg)
        closers = getattr(self, "_remote_tab_closers", None)
        if closers is None:
            closers = self._remote_tab_closers = {}
        closers[key] = {"choices": choices, "expires": time.monotonic() + 300}
        await self._post_telegram_keyboard(
            msg,
            "Choose the running session tab to close:",
            list(choices),
        )
        NovaApp._arm_telegram_picker_expiry(self, msg, closers, key)

    async def _handle_telegram_tab_close_selection(self, msg: Any, text: str) -> bool:
        """Close only the selected live tab, scoped to its requester and topic."""
        if getattr(msg, "sender_id", None) is None:
            return False
        key = self._telegram_picker_key(msg)
        pending = getattr(self, "_remote_tab_closers", {}).get(key)
        if pending is None or text not in pending["choices"]:
            return False
        if time.monotonic() >= pending["expires"]:
            self._remote_tab_closers.pop(key, None)
            await NovaApp._clear_telegram_keyboard(
                self, msg, "Session close picker expired. Send `/tab close` again."
            )
            return True
        self._remote_tab_closers.pop(key, None)
        sid = pending["choices"][text]
        pane = self._pane_for(sid)
        if pane is None or pane.kind != "child" or pane.status in ("crashed", "exited"):
            await NovaApp._clear_telegram_keyboard(
                self, msg, "That session tab has already stopped."
            )
            return True
        title = pane.title
        await NovaApp._clear_telegram_keyboard(self, msg, f"Closing session tab {title}…")
        await self._close_session(pane)
        return True

    async def _queue_telegram_launch_approval(
        self, msg: Any, folder: str, *, name: str | None, task: str
    ) -> None:
        from pathlib import Path
        from novacode_cli.path_approval import PathApprovalManager
        from novacode_cli.sessions.launch import prepare_launch

        try:
            request = prepare_launch(folder, name, task, str(Path.cwd()))
        except Exception as exc:
            await NovaApp._clear_telegram_keyboard(
                self, msg, f"Could not prepare that project session: {exc}"
            )
            return
        if not PathApprovalManager().is_path_approved(Path(request["folder"])):
            await NovaApp._clear_telegram_keyboard(
                self, msg, "That folder is no longer Nova-approved. Choose a project again."
            )
            return
        source = None
        router = getattr(self, "_remote_router", None)
        if router is not None:
            route = router.resolve(msg, self._remote_sessions())
            if route is not None:
                source = self._pane_for(route.sid)
        source_state = (
            source.state.get("session_state")
            if source is not None and source.kind == "child"
            else self._remote_owner_state()
        )
        request["auto_approve"] = bool(getattr(source_state, "auto_approve", False))
        request["telegram"] = self._launch_telegram_metadata(msg.chat_id, msg.thread_id)
        if request["telegram"] is None:
            await NovaApp._clear_telegram_keyboard(
                self,
                msg,
                "I could not verify the Telegram bot configuration for this chat, so I cannot launch a remotely connected session.",
            )
            return
        request_id = uuid.uuid4().hex[:12]
        NovaApp._reset_telegram_pickers(self, msg)
        pending = getattr(self, "_remote_launch_approvals", None)
        if pending is None:
            pending = self._remote_launch_approvals = {}
        while request_id in pending:
            request_id = uuid.uuid4().hex[:12]
        request["request_id"] = request_id
        pending[request_id] = {
            "request": request,
            "sender_id": str(msg.sender_id),
            "chat_id": str(msg.chat_id),
            "thread_id": msg.thread_id,
            "expires": time.monotonic() + 300,
        }
        summary = (
            f"Approve opening a new Nova session tab?\n"
            f"Folder: {request['folder']}\nName: {request['name']}\n"
            f"Initial task: {request['task'] or '(none)'}\n"
            f"Tool approvals: {'auto-approve' if request['auto_approve'] else 'ask'}\n"
            "Workspace trust: already approved\n\n"
            "Choose Launch or Cancel. This confirmation expires in five minutes."
        )
        await self._post_telegram_keyboard(
            msg, summary, [f"Launch {request_id}", f"Cancel {request_id}"]
        )
        NovaApp._arm_telegram_picker_expiry(self, msg, pending, request_id)

    def _remote_sessions_text(self, msg: Any) -> str:
        from novacode_cli.remote.routing import ROOT

        router = getattr(self, "_remote_router", None)
        chat = getattr(msg, "chat_id", None)
        current = router.default.get(chat, ROOT) if router else ROOT
        lines = ["**Sessions**"]
        for pane in getattr(self, "_panes", []):
            sid = ROOT if pane.kind == "root" else pane.sid
            name = "main" if pane.kind == "root" else pane.title
            where = " · has its own topic" if router and router.topic_of(chat, sid) else ""
            mark = " ← default here" if sid == current else ""
            lines.append(f"- **{name}** · {pane.status}{where}{mark}")
        lines.append(
            "\nTalk to one: post in its topic, reply to its message, "
            "`@name <text>`, or `/use <name>`. Start with `/tab`; close with `/tab close`."
        )
        return "\n".join(lines)

    async def _send_child_prompt(self, pane, text: str, *, images=None, prompt_id=None):
        """Send the tab's explicit approval preference with each prompt."""
        from novacode_cli.remote.streaming import RemoteAnswerStream

        pane.state["_home_visible"] = False
        if pane is self._active_pane:
            self._set_home_visible(visible=False)

        if getattr(pane, "remote_snapshot", None) is None:
            pane.remote_snapshot = RemoteAnswerStream(None)
        state = pane.state.get("session_state")
        options = {"auto_approve": bool(getattr(state, "auto_approve", False))}
        if pane.status == "running" and not images and not text.lstrip().startswith("/"):
            options["steer"] = True
        if prompt_id is not None:
            options["prompt_id"] = prompt_id
        if images:
            options["images"] = images
        result = await self._supervisor().send_prompt(pane.sid, text, **options)
        if result is not None and prompt_id is None:
            pane.remote_prompt = text
            for target, _status, _answer in list(pane.remote_mirrors.values()):
                await self._mirror_terminal_prompt(target, text)
        return result

    async def _remote_child_turn(self, pane, msg: Any) -> None:
        """Run a remote prompt in a spawned session; answer at its turn_done."""
        import uuid
        from types import SimpleNamespace

        from novacode_cli.remote.status import RemoteStatusLine

        if pane.child is None or pane.status in ("crashed", "exited"):
            with contextlib.suppress(Exception):
                await msg.reply_fn(f"✖ Session “{pane.title}” is not running.")
            return
        command = (msg.text.strip().split(maxsplit=1) or [""])[0].lower().replace("_", "-")
        if command == "/auto-approve":
            await msg.reply_fn(await self._set_auto_approve(msg.text, pane=pane))
            return
        live_followup = (
            pane.status == "running"
            and not getattr(msg, "images", None)
            and not msg.text.lstrip().startswith("/")
        )
        with contextlib.suppress(Exception):
            await self._add_message(
                Text(f"↗ {msg.user_name} → {pane.title}", style=themed("bold primary")),
                "user",
                self._remote_user_body(msg),
            )
        turn = SimpleNamespace(
            msg=msg,
            status=None,
            answer="",
            answer_stream=None,
            prompt_id="remote-" + uuid.uuid4().hex,
        )
        if getattr(msg, "edit_fn", None) is not None:
            turn.status = RemoteStatusLine(
                msg.edit_fn, label=self._remote_label(pane), send_fn=getattr(msg, "reply_fn", None)
            )
        if getattr(msg, "answer_edit_fn", None) is not None:
            from novacode_cli.remote.streaming import RemoteAnswerStream

            turn.answer_stream = RemoteAnswerStream(msg.answer_edit_fn)
        pane.remote_turns.append(turn)
        if (
            await self._send_child_prompt(
                pane, msg.text, images=getattr(msg, "images", None), prompt_id=turn.prompt_id
            )
            is None
        ):
            pane.remote_turns.remove(turn)
            with contextlib.suppress(Exception):
                await msg.reply_fn(f"✖ Session “{pane.title}” is no longer running.")
            return
        if turn.status is not None:
            turn.status.start()
        if turn.answer_stream is not None:
            turn.answer_stream.start()
        if live_followup:
            with contextlib.suppress(Exception):
                await msg.reply_fn(f"↗ Sent to **{pane.title}** for its next model step.")
        elif len(pane.remote_turns) > 1:
            with contextlib.suppress(Exception):
                await msg.reply_fn(
                    f"◌ Queued for **{pane.title}** behind {len(pane.remote_turns) - 1} more."
                )
        self._remote_react("🤔", msg)
        pane.status = "running"
        self._sync_child_activity(pane)
        self._refresh_tabs()

    async def _finish_remote_turn(self, pane, error: str | None = None) -> None:
        """Settle the oldest remote turn of a spawned session and send its answer."""
        NovaApp._cancel_remote_approvals(self, pane)
        await self._finish_remote_mirrors(pane, error=error)
        if not pane.remote_turns:
            return
        turn = pane.remote_turns.popleft()
        if turn.status is not None:
            with contextlib.suppress(Exception):
                await turn.status.finalize(outcome="failed" if error else "done")
        reply = error or turn.answer or "✅ Task completed."
        if self._remote_label(pane) and not error:
            reply = f"**[{pane.title}]** {reply}"
        with contextlib.suppress(Exception):
            stream = getattr(turn, "answer_stream", None)
            if stream is None or not await stream.finalize(reply):
                await turn.msg.reply_fn(reply)
        self._remote_react("✖" if error else "✅", turn.msg)

    def _remote_telegram_bridges(self) -> list:
        from novacode_cli.remote.bridge import RemotePlatform

        mgr = getattr(self.session_state, "_remote_bridge_manager", None)
        if mgr is None:
            root = getattr(self, "_root_pane", None)
            state = root.state.get("session_state") if root is not None else None
            mgr = getattr(state, "_remote_bridge_manager", None)
        try:
            return mgr.bridges(RemotePlatform.TELEGRAM) if mgr is not None else []
        except Exception:  # noqa: BLE001
            return []

    def _launch_telegram_metadata(
        self, chat_id: str | int | None = None, thread_id: int | None = None
    ) -> dict | None:
        """Capture bot identity and destination only; never copy its token."""
        import hashlib

        from novacode_cli.remote.config import get_telegram_config

        config = get_telegram_config() or {}
        token = config.get("token")
        configured_chat = config.get("chat_id")
        for bridge in self._remote_telegram_bridges():
            bridge_chat = bridge._config.chat_id
            if chat_id is not None and str(bridge_chat) != str(chat_id):
                continue
            token = bridge._config.token
            configured_chat = bridge_chat
            break
        if not token or not configured_chat:
            return None
        if chat_id is not None and str(configured_chat) != str(chat_id):
            return None
        return {
            "chat_id": str(configured_chat),
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "origin_thread_id": thread_id,
        }

    def _remote_discord_bridges(self) -> list:
        from novacode_cli.remote.bridge import RemotePlatform

        state = getattr(self, "session_state", None)
        manager = getattr(state, "_remote_bridge_manager", None)
        if manager is None:
            root = getattr(self, "_root_pane", None)
            state = root.state.get("session_state") if root is not None else None
            manager = getattr(state, "_remote_bridge_manager", None)
        return (
            manager.bridges(RemotePlatform.DISCORD)
            if manager is not None and hasattr(manager, "bridges")
            else []
        )

    def _remote_topic_bridges(self) -> list:
        """Adapters implementing per-session topics or Discord threads (and NovaConnect's sessions)."""
        return [
            *self._remote_telegram_bridges(),
            *NovaApp._remote_discord_bridges(self),
            *NovaApp._remote_mobile_bridges(self),
        ]

    def _remote_mobile_bridges(self) -> list:
        """NovaConnect phone bridges: each session is a task, like a Telegram topic."""
        from novacode_cli.remote.bridge import RemotePlatform

        try:
            manager = getattr(self._remote_owner_state(), "_remote_bridge_manager", None)
            return manager.bridges(RemotePlatform.MOBILE) if manager is not None else []
        except Exception:  # noqa: BLE001 - no session yet, or no remote manager
            return []

    def _remote_owner_state(self) -> SessionState:
        """The root owns the connection even while a child tab is visible."""
        root = getattr(self, "_root_pane", None)
        if root is not None and root is not getattr(self, "_active_pane", root):
            return cast("SessionState", root.state.get("session_state", self.session_state))
        return cast("SessionState", self.session_state)

    async def _sync_remote_topics(self, *, attach_running: bool = True) -> None:
        self._schedule_remote_command_menu()
        for pane in getattr(self, "_panes", []):
            if pane.kind == "root" or pane.status not in ("crashed", "exited"):
                await self._open_remote_topics(pane, attach_running=attach_running)

    def _schedule_remote_command_menu(self) -> None:
        """Refresh menus off the prompt path, with at most one worker."""
        if not getattr(self, "is_running", False) or not (
            self._remote_telegram_bridges() or NovaApp._remote_mobile_bridges(self)
        ):
            return
        self._remote_menu_dirty = True
        worker = getattr(self, "_remote_menu_worker", None)
        if worker is None or worker.is_finished:

            async def refresh():
                while self._remote_menu_dirty:
                    self._remote_menu_dirty = False
                    await self._sync_remote_command_menu()

            self._remote_menu_worker = self.run_worker(refresh(), group="remote_menu")

    async def _sync_remote_command_menu(self) -> None:
        """Keep Telegram's native slash menu aligned with commands and enabled skills."""
        from novacode_cli.remote.command_menu import build_command_menu
        from novacode_cli.skills.skills_prefs import effective_disabled

        bridges = [
            bridge
            for bridge in (*self._remote_telegram_bridges(), *NovaApp._remote_mobile_bridges(self))
            if hasattr(bridge, "sync_command_menu")
        ]
        if not bridges:
            return
        try:

            def enabled_skills():
                disabled = effective_disabled()
                return [name for name in self._collect_skill_names() if name not in disabled]

            try:
                skills = await asyncio.to_thread(enabled_skills)
            except Exception:
                logger.debug("Could not discover skills for Telegram menu", exc_info=True)
                skills = []
            commands = [(name, spec.help) for name, spec in TUI_COMMANDS.items()]
            commands.extend((name, "Plugin command") for name in self._plugin_commands)
            commands.extend(
                [
                    ("tab", "Choose a project or close a session tab"),
                    ("use", "Choose which session receives messages"),
                    ("choose", "Select a numbered panel action"),
                    ("set", "Fill a numbered panel field"),
                    ("input", "Fill and submit a numbered panel field"),
                    ("panel", "Show the current command panel or another page"),
                    ("back", "Close the current command panel"),
                ]
            )
            menu = build_command_menu(commands, skills)
            for bridge in bridges:
                await bridge.sync_command_menu(menu)
        except Exception:
            logger.debug("Telegram command menu refresh failed", exc_info=True)

    async def _open_remote_topics(self, pane, *, attach_running: bool = True) -> None:
        """Bind every live session to a stable Telegram topic or Discord thread."""
        from novacode_cli.remote.routing import RemoteRouter

        router = getattr(self, "_remote_router", None)
        if router is None:
            router = self._remote_router = RemoteRouter()
        state = (
            self._remote_owner_state() if pane.kind == "root" else pane.state.get("session_state")
        )
        session_id = str(getattr(state, "session_id", "") or pane.sid)
        for bridge in NovaApp._remote_topic_bridges(self):
            platform = getattr(getattr(bridge._config, "platform", None), "value", "telegram")
            if platform == "mobile":
                bridge.app = self  # the phone's mode switches act on this terminal
            try:
                tid = await bridge.ensure_session_topic(pane.sid, session_id, pane.display_name)
                if tid is None:
                    if platform == "telegram":
                        self.notify(
                            "Enable Telegram Topics (or private bot topic mode), and grant Manage Topics permission in groups.",
                            severity="warning",
                        )
                    continue
                previous = router.topic_of(bridge._config.chat_id, pane.sid)
                router.topics[(bridge._config.chat_id, pane.sid)] = tid
                if previous != tid:
                    await bridge.post(
                        f"Session **{pane.display_name}** connected. Messages in this "
                        f"{'thread' if platform == 'discord' else 'topic'} go to this session.",
                        thread_id=tid,
                        sid=pane.sid,
                    )
                if attach_running:
                    await self._attach_running_remote_topic(pane, bridge, tid)
            except Exception as error:
                self.notify(
                    f"{platform.title()} session {'thread' if platform == 'discord' else 'topic'} could not connect: {error}",
                    severity="warning",
                )

    async def _attach_running_remote_topic(self, pane, bridge, tid: int) -> None:
        """Join the current turn, without waiting for the next local prompt."""
        from novacode_cli.remote.status import RemoteStatusLine
        from novacode_cli.remote.streaming import RemoteAnswerStream

        if getattr(pane, "status", "idle") not in ("running", "needs-approval"):
            return
        async with pane.remote_attach_lock:
            if pane.status not in ("running", "needs-approval"):
                return
            key = (bridge, tid)
            if key in pane.remote_mirrors:
                return

            def same_topic(target):
                route = getattr(target, "route", None) or {}
                return (
                    str(getattr(target, "chat_id", "")) == str(bridge._config.chat_id)
                    and route.get("thread") == tid
                )

            existing = [turn.msg for turn in pane.remote_turns]
            if pane.kind == "root":
                existing += [target for target, _status, _answer in self._local_remote_streams]
                if self._remote_msg is not None:
                    existing.append(self._remote_msg)
            if any(same_topic(target) for target in existing):
                return
            snapshot = getattr(pane, "remote_snapshot", None)
            if snapshot is None:
                return
            target = await bridge.stream_target(sid=pane.sid)
            # The turn may finish while a bridge prepares its destination.
            if (
                target is None
                or pane.status not in ("running", "needs-approval")
                or pane.remote_snapshot is not snapshot
            ):
                return
            if prompt := getattr(pane, "remote_prompt", None):
                await self._mirror_terminal_prompt(target, prompt)
                if (
                    pane.status not in ("running", "needs-approval")
                    or pane.remote_snapshot is not snapshot
                ):
                    return
            status = RemoteStatusLine(
                target.edit_fn, label=f"NOVA · {pane.title}", send_fn=target.reply_fn
            )
            answer = RemoteAnswerStream(target.answer_edit_fn)
            if snapshot is not None:
                answer.text = snapshot.text
                answer.dirty = bool(answer.text)
                answer.truncated = snapshot.truncated
                answer.error = snapshot.error
                answer.cancelled = snapshot.cancelled
            pane.remote_mirrors[key] = (target, status, answer)
            status.start()
            answer.start(immediate=True)

    async def _finish_remote_mirrors(self, pane, *, error=None, cancelled=False) -> None:
        if pane is None:
            return
        streams = list(pane.remote_mirrors.values())
        pane.remote_mirrors.clear()
        pane.remote_snapshot = None
        pane.remote_prompt = None
        for _target, _status, answer in streams:
            if error:
                answer.error = error
            if cancelled:
                answer.cancelled = True
        await self._finish_remote_streams(streams)

    async def _close_remote_topics(self, pane) -> None:
        router = getattr(self, "_remote_router", None)
        if router is None:
            return
        gone = router.forget(pane.sid)
        for bridge in NovaApp._remote_topic_bridges(self):
            for chat, tid in gone:
                if chat != bridge._config.chat_id:
                    continue
                with contextlib.suppress(Exception):
                    await bridge.post(f"○ Session **{pane.title}** closed.", thread_id=tid)
                with contextlib.suppress(Exception):
                    await bridge.close_topic(tid)

    async def _defer_remote_image_turn(self, msg: Any, queue: Any) -> None:
        """Keep attachments intact until the root is ready for another turn."""

        async def enqueue_when_ready() -> None:
            while True:
                root = getattr(self, "_root_pane", None)
                busy = (
                    self._turn_active
                    if root is self._active_pane or root is None
                    else root.state.get("_turn_active", False)
                )
                lock = getattr(self._remote_owner_state(), "_remote_message_lock", None)
                if not busy and (lock is None or not lock.locked()):
                    await queue.put(msg)
                    return
                await asyncio.sleep(0.1)

        task = asyncio.create_task(enqueue_when_ready())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        if not msg.route.get("image_queued"):
            msg.route["image_queued"] = True
            with contextlib.suppress(Exception):
                await msg.reply_fn(
                    "Image queued — Nova will inspect it after the current task finishes."
                )

    async def _remote_steer_drain(self, queue: Any) -> None:
        """While a remote turn runs, treat further remote messages as live steers.

        Lets a remote user "add extra stuff to the previous prompt": a message
        arriving mid-turn is injected as a live steer the running agent picks
        up at its next step, instead of queuing a whole new turn behind the
        current one. ``/steer …`` routes through the same subcommand handling
        as the TUI-native ``_run_steer`` (a bare ``/steer rule`` is STANDING);
        other slash commands get a "busy" note. Cancelled when the turn ends.
        """
        while True:
            try:
                m = await queue.get()
            except asyncio.CancelledError:
                return
            try:
                # Another session's message, or a session command: not a steer.
                if await self._remote_route(m):
                    continue
                if getattr(m, "images", None):
                    await self._defer_remote_image_turn(m, queue)
                    continue
                if (
                    self._remote_question_future is not None
                    and not self._remote_question_future.done()
                    and not (getattr(m, "text", "") or "").lstrip().startswith("/")
                ):
                    react_fn = getattr(m, "react_fn", None)
                    if react_fn is not None:
                        try:
                            await react_fn("📥")
                        except Exception:  # noqa: BLE001
                            pass
                    self._remote_question_future.set_result(m)
                    continue

                text = (getattr(m, "text", "") or "").strip()
                low = text.lower()
                if (low.split(maxsplit=1) or [""])[0].replace("_", "-") == "/auto-approve":
                    await m.reply_fn(await self._set_auto_approve(text))
                    continue
                if low.startswith("/steer"):
                    # Same subcommand handling as the TUI-native /steer:
                    # add/list/clear behave identically, and a bare
                    # "/steer some rule" adds a STANDING instruction (it
                    # persists across turns), not a one-shot live steer.
                    await self._run_steer(text)
                    react_fn = getattr(m, "react_fn", None)
                    reply_fn = getattr(m, "reply_fn", None)
                    if react_fn is not None:
                        try:
                            await react_fn("↗")
                        except Exception:  # noqa: BLE001
                            pass
                    elif reply_fn is not None:
                        try:
                            await reply_fn(
                                "↗ Steering updated — send /steer list for the current rules"
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    continue
                elif text.startswith("/"):
                    await self._defer_remote_slash(m, queue)
                    continue
                if not text:
                    continue
                self._add_live_steer(text)
                react_fn = getattr(m, "react_fn", None)
                reply_fn = getattr(m, "reply_fn", None)
                if react_fn is not None:
                    try:
                        await react_fn("↗")
                    except Exception:  # noqa: BLE001
                        pass
                elif reply_fn is not None:
                    try:
                        await reply_fn(f"↗ Added to the running task: {text}")
                    except Exception:  # noqa: BLE001
                        pass

            finally:
                with suppress(ValueError):
                    queue.task_done()

    async def _defer_remote_slash(self, msg, queue) -> None:
        """Queue commands without mutating a running agent or losing skill invocations."""
        pending = getattr(self, "_remote_command_waiters", None)
        if pending is None:
            pending = self._remote_command_waiters = set()
        if len(pending) >= 32:
            await msg.reply_fn("Command queue is full. Try again after the current task.")
            return

        async def enqueue():
            while self._turn_active or (
                getattr(self, "_remote_turn_task", None) is not None
                and not self._remote_turn_task.done()
            ):
                await asyncio.sleep(0.1)
            await queue.put(msg)

        task = asyncio.create_task(enqueue())
        pending.add(task)
        self._bg_tasks.add(task)
        task.add_done_callback(pending.discard)
        task.add_done_callback(self._bg_tasks.discard)
        await msg.reply_fn("Command queued — it will run after the current task.")

    def _remote_react(self, emoji: str, msg: Any = None) -> None:
        """Add a reaction emoji to the remote user's message (best-effort).

        ``msg`` defaults to the active remote message, but callers can pass it
        explicitly (e.g. the error handler, which runs after ``_remote_msg`` has
        already been cleared).
        """
        msg = msg if msg is not None else self._remote_msg
        if msg is None or getattr(msg, "react_fn", None) is None:
            return
        try:
            import asyncio

            task = asyncio.create_task(msg.react_fn(emoji))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except Exception:  # noqa: BLE001
            pass

    def _log(
        self,
        renderable: Any,  # noqa: ANN401 -- Rich/Textual output and remote command renderables.
        *,
        classes: str = "logline",
        transcript: bool = False,
    ) -> None:
        """Show brief notices as toasts; retain explicitly requested output in the transcript."""
        from novacode_cli.remote.command_ui import command_output, plain

        captured = command_output.get()
        if captured is not None:
            captured.append(renderable)
        if not transcript:
            if isinstance(renderable, Text):
                message = renderable.plain
            elif isinstance(renderable, str):
                message = renderable
            else:
                message = plain(renderable)
            if message.strip():
                self._queue_toast(message)
            return
        self._close_tool_group()
        self._transcript().mount(Static(renderable, classes=classes))
        self._schedule_prune()
        # Automatic scroll: don't yank a user who is reading history.
        self._scroll_end(force=False)

    def _queue_toast(self, message: str) -> None:
        """Queue a non-transcript notice; flush the queue as ONE combined toast.

        A burst of background tasks completing otherwise mounts one toast per
        task in the same second, stacking overlapping toasts over the composer.
        A 0.5s debounce collapses them (see _combine_toasts). Only transcript-
        path messages and direct ``self.notify`` callers bypass this queue;
        every non-transcript ``_log`` notice coalesces here, on the debounce.
        """
        self._toast_queue.append(message)
        if self._toast_flush_timer is None:
            try:
                self._toast_flush_timer = self.set_timer(
                    _TOAST_COALESCE_SECONDS, self._flush_toasts
                )
            except Exception:  # noqa: BLE001 — no UI loop; show it right away
                self._flush_toasts()

    def _flush_toasts(self) -> None:
        self._toast_flush_timer = None
        queue, self._toast_queue = self._toast_queue, []
        if not queue:
            return
        self.notify(_combine_toasts(queue), timeout=4, markup=False)

    # _init step-tracker widget removed — /init progress is now shown via _log only.

    def _user_label(self, name: str = "You") -> Text:
        """The transcript header for the user's own turn, in the theme's colours.

        Was a literal ``Text("You", style="bold cyan")`` at every call site. ANSI
        cyan is not themeable, so ``/theme`` left the user's own label on a fixed
        terminal colour while everything around it moved.
        """
        from novacode_cli.tui.palette import user_label_style

        return Text(name, style=user_label_style(self._palette))

    @staticmethod
    def _remote_user_body(msg: Any) -> Text:
        """Show remote attachments alongside the caption without exposing image data."""
        body = Text(msg.text or "")
        count = len(getattr(msg, "images", None) or [])
        if count:
            if body.plain:
                body.append("\n\n")
            label = "Image attached" if count == 1 else f"{count} images attached"
            body.append(f"↳ {label}", style="dim")
        return body

    def _agent_label(self, name: str, agent_color: str | None = None) -> Text:
        """The transcript header for the agent's own turn.

        Follows the theme, unless the assistant is a named subagent with an
        explicit identity colour from its ``agent.md`` frontmatter — that colour
        is what keeps such a subagent visually distinct from the main agent.

        The main agent is recognised by *name* rather than by its caller-supplied
        colour, because the agent loop still hands down a legacy hardcoded green
        (``COLORS["success"]``) for it. Trusting that would reintroduce the exact
        bug this replaced: a pinned colour that ``/theme`` can never move.
        """
        from novacode_cli.tui.palette import agent_label_style

        return Text(name, style=agent_label_style(self._palette, name, agent_color))

    def _journal(self, entry: dict[str, Any]) -> None:
        """Record a transcript item the message history does not hold.

        See ``session/transcript_journal.py``. A no-op during a replay (the
        entries being rendered came *from* the journal) and without a session.
        """
        if self._replaying:
            return
        sessions_dir = getattr(self.session_manager, "sessions_dir", None)
        session_id = getattr(self.session_state, "session_id", None)
        if not sessions_dir or not session_id:
            return
        from novacode_cli.session import transcript_journal

        transcript_journal.append(sessions_dir, str(session_id), entry)

    async def _add_message(self, label: Text, role_class: str, body: Any) -> ChatMessage:
        if role_class == "user":
            # A marker per prompt: what lets journal entries be put back after
            # the right turn on resume.
            text = getattr(body, "markup", None) or getattr(body, "plain", None) or ""
            self._journal({"k": "user", "text": str(text)})
        msg = ChatMessage(label, role_class)
        await self._mount(msg)
        msg.update_body(body)
        animate_entrance(msg, "slide")
        return msg

    @staticmethod
    def _message_text(msg: Any) -> str:
        """Extract displayable text from a LangChain message's content."""
        content = getattr(msg, "content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(block.get("text", ""))
                elif isinstance(block, str):
                    parts.append(block)
            return "\n".join(parts)
        return str(content)

    def _format_breadcrumbs(self, path: Path) -> str:
        """Convert an absolute path into a condensed breadcrumb format.

        Example: B:\\Summer Project 2026\\Nova-Code\\nova-code-cli
                 -> .../Nova-Code/nova-code-cli
        """
        parts = path.parts
        if len(parts) <= 3:
            return str(path)

        # Keep the last 2 segments and prefix with .../
        breadcrumb = "/".join(parts[-2:])
        return f".../{breadcrumb}"

    @work
    async def _replay_history(self) -> None:
        """Replay restored conversation turns into the transcript on resume.

        Renders the prior Human/AI turns *and* the tool calls they made (with
        their results) so a resumed session shows the same transcript it had
        before. The agent's own state is restored separately via the
        checkpointer / continuation prompt.
        """
        self._replaying = True
        try:
            await self._replay_history_inner()
        finally:
            self._replaying = False
        # Restarted by /update's "Update now" in the middle of a turn: pick it up.
        from novacode_cli.updates import CONTINUE_ENV

        if os.environ.pop(CONTINUE_ENV, None):
            self._dispatch(
                "Nova was restarted to install an update while you were working. "
                "Continue the task where you left off."
            )

    async def _replay_history_inner(self) -> None:
        from novacode_cli.session.imported_context import MESSAGE_ID, ImportedContext
        from novacode_cli.tui.session_transcript import show_imported_history
        from novacode_cli.compaction import COMPACTION_SUMMARY_MARKER, is_compaction_summary
        from novacode_cli.core.streaming import is_internal_context_text
        from novacode_cli.session import transcript_journal

        journal: list[dict[str, Any]] = []
        sessions_dir = getattr(self.session_manager, "sessions_dir", None)
        session_id = getattr(self.session_state, "session_id", None)

        # As in Claude Code, the chat opens at the last compaction: its summary,
        # collapsed, in place of the messages it replaced. Those stay on disk
        # (history.jsonl, conversation_history/), they are just not drawn.
        restored = list(self._restored_messages)
        last = max(
            (
                i
                for i, m in enumerate(restored)
                if getattr(m, "additional_kwargs", {}).get("lc_source") == "summarization"
                or is_compaction_summary(self._message_text(m))
            ),
            default=-1,
        )
        summary = restored[last] if last >= 0 else None
        # The initial view is small. Earlier turns and compaction originals
        # are read separately when this pane asks for older scrollback.
        msgs = replay_window(restored[last + 1 :], 40)
        prefix = restored[: len(restored) - len(msgs)]
        manager = self.session_manager
        transcript = self._transcript()
        thread_id = getattr(self.session_state, "thread_id", None)
        historical = bool(prefix)
        if not historical and sessions_dir and session_id:
            historical = await asyncio.to_thread(
                (Path(sessions_dir) / str(session_id) / "history.jsonl").is_file
            )
        if historical and isinstance(transcript, TranscriptScroll) and transcript.is_mounted:
            from novacode_cli.tui.scrollback import saved_rows

            transcript.set_older_history(
                lambda: saved_rows(manager, session_id, prefix, msgs, thread_id=thread_id)
            )

        if sessions_dir and session_id:
            journal = await asyncio.to_thread(
                transcript_journal.load, sessions_dir, str(session_id)
            )
            try:
                imported = await asyncio.to_thread(
                    ImportedContext.load, sessions_dir, str(session_id)
                )
            except (OSError, ValueError, KeyError, TypeError):
                imported = None
            if imported is not None:
                await show_imported_history(self, imported.session)
        if not msgs and not journal and summary is None:
            return
        self._set_home_visible(visible=False)
        if summary is not None:
            text = summary.additional_kwargs.get("nova_summary") or self._message_text(
                summary
            ).replace(COMPACTION_SUMMARY_MARKER, "", 1)
            card = Collapsible(
                Static(Markdown(text.strip())),
                title="⟳ Conversation compacted · expand for the summary",
                collapsed=True,
            )
            card.add_class("tool")
            await self._mount(card)

        from novacode_cli.bootstrap.steering import QUEUED_SOURCE

        def shown_text(m: Any) -> str:
            if getattr(m, "id", None) == MESSAGE_ID:
                return ""
            # A queued message arrived mid-turn: drawn inline below, not a turn.
            if getattr(m, "additional_kwargs", {}).get("lc_source") in (
                "pinned_skill",
                QUEUED_SOURCE,
            ):
                return ""
            text = self._message_text(m).strip()
            if text and (is_compaction_summary(text) or is_internal_context_text(text)):
                return ""
            return text

        humans = [t for m in msgs if getattr(m, "type", "") == "human" and (t := shown_text(m))]
        per_turn, leading = transcript_journal.place(journal, humans)
        turn = -1  # index into `humans` of the turn being rendered
        for entry in leading:
            await self._replay_journal_entry(entry)

        # Tool results arrive as separate ToolMessages; index them by call id so
        # an AIMessage's tool_calls can be paired with their output.
        results: dict[str, Any] = {}
        for m in msgs:
            if getattr(m, "type", "") == "tool":
                cid = getattr(m, "tool_call_id", None)
                if cid:
                    results[cid] = m

        # Only render real conversation turns, oldest first.
        shown = 0
        for m in msgs:
            role = getattr(m, "type", "") or ""
            if getattr(m, "id", None) == MESSAGE_ID:
                continue
            if getattr(m, "additional_kwargs", {}).get("lc_source") == "pinned_skill":
                snapshot = m.additional_kwargs.get("skill", {})
                await self._add_message(
                    Text("Skill", style=themed("bold primary")),
                    "system",
                    Text(f"Pinned: {snapshot.get('name', 'skill')}", style=themed("dim primary")),
                )
                continue
            if getattr(m, "additional_kwargs", {}).get("lc_source") == QUEUED_SOURCE:
                await self._add_message(
                    Text("↗ you, while it worked", style=themed("bold primary")),
                    "user",
                    Markdown(str(m.additional_kwargs.get("queued_text") or "")),
                )
                shown += 1
                continue
            text = self._message_text(m).strip()
            # /compact rewrites history into a single synthetic HumanMessage
            # holding the summary (compaction.py). Replaying it verbatim shows
            # the whole summarized context as though the USER had typed it.
            if text and (is_compaction_summary(text) or is_internal_context_text(text)):
                continue
            if role == "human":
                if not text:
                    continue
                # The previous turn is complete: show what the user ran after it.
                if turn >= 0:
                    for entry in per_turn[turn]:
                        await self._replay_journal_entry(entry)
                        shown += 1
                turn += 1
                await self._add_message(
                    self._user_label(), "user", _user_message_body(text, markdown=True)
                )
                shown += 1
            elif role == "ai":
                # Draw saved calls using the same cards as live events.
                for tc in getattr(m, "tool_calls", None) or []:
                    await self._replay_tool_call(tc, results)
                if text:
                    await self._add_message(self._agent_label("Nova"), "nova", Markdown(text))
                    shown += 1
        if 0 <= turn < len(per_turn):
            for entry in per_turn[turn]:
                await self._replay_journal_entry(entry)
                shown += 1
        shown += len(leading)
        if shown:
            self._log(
                Text(
                    f"⟲ Resumed — {shown} earlier message(s) restored above",
                    style="dim",
                )
            )

    async def _replay_journal_entry(self, entry: dict[str, Any]) -> None:
        """Draw one restored journal entry (a ``!`` command or a background job)."""
        kind = entry.get("k")
        pal = self._palette
        self._close_tool_group()
        if kind == "bash":
            exit_code = entry.get("exit")
            row = Text()
            row.append("! ", style=f"bold {pal.accent}")
            row.append(str(entry.get("cmd", "")))
            if not entry.get("fg", True):
                row.append("   background", style="dim")
            if exit_code is None:
                row.append("   cancelled", style=f"bold {pal.error}")
            elif exit_code != 0:
                row.append(f"   exit {exit_code}", style=f"bold {pal.error}")
            log_widget = OutputLog(
                classes="bash-inline-log",
                highlight=False,
                markup=False,
                wrap=True,
                max_lines=_LOG_MAX_LINES,
            )
            await self._transcript().mount(
                Vertical(Static(row, classes="bash-inline-head"), log_widget, classes="bash-inline")
            )
            lines = entry.get("lines") or []
            for n, line in enumerate(lines or ["(no output)"]):
                out = Text("  └  " if n == 0 else "     ", style="dim")
                out.append(str(line), style="" if lines else "dim")
                log_widget.write(out)
        elif kind == "team":
            await self._show_team_note(
                ev.TeamNote(
                    str(entry.get("from") or "nova"),
                    str(entry.get("to") or "team"),
                    str(entry.get("text") or ""),
                    str(entry.get("kind") or "message"),
                )
            )
        elif kind == "bgagent":
            ok = entry.get("status") == "done"
            head = Text()
            head.append("● " if ok else "✖ ", style=pal.success if ok else pal.error)
            head.append(
                f"background agent · {self._oneline(str(entry.get('prompt', '')))}", style="bold"
            )
            self._log(head, transcript=True)
            summary = str(entry.get("summary") or "").strip()
            if summary:
                await self._add_message(self._agent_label("Nova"), "nova", Markdown(summary))

    async def _replay_tool_call(self, tc: dict, results: dict[str, Any]) -> None:
        """Mount a saved call without registering it as a live tool."""
        from novacode_cli.session.adapters.harness_native import tool_row
        from novacode_cli.tui.session_transcript import saved_tool_card

        await self._mount(saved_tool_card(tool_row(tc, results.get(tc.get("id")))))

    def _reset_streaming(self) -> None:
        """Drop any in-progress streaming/reasoning widgets at a turn boundary."""
        for ref in (self._stream_msg, self._reason_msg):
            if ref is not None:
                try:
                    ref.remove()  # fire-and-forget
                except Exception:  # noqa: BLE001
                    pass
        self._stream_msg = None
        self._reason_msg = None
        self._live_buf = ""
        self._reasoning_buf = ""
        self._reasoning_started_at = None
        self._stream_flush_scheduled = False
        self._settle_open_tools()
        self._tool_components.clear()
        self._last_tool = None
        self._close_tool_group()
        # Cancellation resets streaming before the turn finalizer marks local
        # delegates stopped. Keep their handles until that status is painted.
        self._inline_subagents = {
            key: widget
            for key, widget in self._inline_subagents.items()
            if key in self._subagent_widgets
        }
        self._subagent_count = 0
        self._subagent_tool_to_task.clear()
        # NB: the docked checklist is deliberately NOT cleared here — this
        # runs at the start of every turn, and the point of docking is that
        # the list survives. /clear and /resume clear it explicitly.
        self._current_assistant_id = None
        self._accumulated_reply = ""

    @staticmethod
    def _rope_join(parts: list[str]) -> str:
        """Collapse accumulated fragments into one string, in place.

        Joining is deferred until a read, so a stream pays one O(n) copy per
        repaint instead of one per delta, and collapsing the list keeps later
        reads O(1). Appending to a list is amortised O(1), which is the point.
        """
        if len(parts) > 1:
            joined = "".join(parts)
            parts.clear()
            parts.append(joined)
        return parts[0] if parts else ""

    @staticmethod
    def _rope_tail(parts: list[str], max_chars: int) -> str:
        """Read the live preview without copying the growing full transcript."""
        tail = []
        remaining = max_chars
        for part in reversed(parts):
            if remaining <= 0:
                break
            tail.append(part[-remaining:])
            remaining -= len(tail[-1])
        return "".join(reversed(tail))

    # Streamed text is appended one fragment per model delta, so this is the
    # hottest write in the TUI. A plain `self._buf += fragment` is quadratic:
    # CPython's in-place-resize optimisation only applies to a *local* with a
    # refcount of 1, never to an attribute, so each delta copies the whole
    # buffer. Measured on this machine (10-char deltas, best of 3):
    #
    #     2,000 deltas   20k chars    0.74 ms    (0.37 ms per 1k deltas)
    #     8,000 deltas   80k chars    9.29 ms    (1.16 ms per 1k deltas)
    #    20,000 deltas  200k chars   55.13 ms    (2.76 ms per 1k deltas)
    #
    # The per-1k cost rising with N is the quadratic term; the local-variable
    # equivalent stays flat at ~0.09 ms per 1k. A list append plus a join on
    # read makes the same work linear.

    @property
    def _live_buf(self) -> str:
        """Streamed answer prose (rope; see _rope_join)."""
        return self._rope_join(self._live_buf_parts)

    @_live_buf.setter
    def _live_buf(self, value: str) -> None:
        self._live_buf_parts = [value] if value else []

    @property
    def _reasoning_buf(self) -> str:
        """Streamed reasoning trace (rope; see _rope_join)."""
        return self._rope_join(self._reasoning_buf_parts)

    @_reasoning_buf.setter
    def _reasoning_buf(self, value: str) -> None:
        self._reasoning_buf_parts = [value] if value else []

    def _flush_stream(self) -> None:
        """Coalescing-timer callback: repaint, then clear the pending latch."""
        self._stream_flush_scheduled = False
        self._paint_stream()

    @staticmethod
    def _stream_renderable(text: str) -> Any:
        """Markdown for the live answer: all of it when short, else its recent end.

        A long answer is split at a paragraph break (so a heading, list or
        table is not cut open); an open code fence is re-opened in the window.
        """
        if len(text) <= _LIVE_MARKDOWN_CHARS:
            return Markdown(text)
        cut = text.find("\n\n", len(text) - _LIVE_MARKDOWN_CHARS)
        cut = len(text) - _LIVE_MARKDOWN_CHARS if cut < 0 else cut + 2
        head, tail = text[:cut], text[cut:]
        if head.count("```") % 2:
            tail = "```\n" + tail
        return Group(Text(head, no_wrap=False), Markdown(tail))

    def _paint_stream(self) -> None:
        """Repaint the in-progress stream/reasoning widgets from their buffers.

        Updates both live widgets in one pass and scrolls once. Called by
        :meth:`_flush_stream` on a coalescing 100ms timer, so a fast token stream
        triggers ~10 repaints/sec instead of one per token, and called directly
        at the start of a stream so the first fragment appears immediately.
        """
        painted = False
        if self._stream_msg is not None:
            msg = self._stream_msg
            if sum(map(len, self._live_buf_parts)) <= _STREAM_BLOCKS_MAX_CHARS:
                # Finished blocks are committed once; only the open tail repaints
                # (see StreamingMarkdown), so a flush costs the last block.
                text = self._rope_join(self._live_buf_parts)
                stream = getattr(msg, "_streaming", None)
                if stream is None:
                    stream = msg._streaming = StreamingMarkdown(self._stream_renderable)
                    msg.update_body(stream)
                stream.update_text(text)
                msg.raw_text = text
            else:
                # A runaway answer: show a bounded tail rather than growing the
                # transcript by a widget per paragraph forever. The full text is
                # committed as markdown on AssistantMessage.
                msg._streaming = None
                msg.update_body(
                    self._stream_renderable(
                        self._rope_tail(self._live_buf_parts, _LIVE_PREVIEW_CHARS)
                    )
                )
            painted = True
        if self._reason_msg is not None:
            self._reason_msg.update_body(
                Text(self._rope_tail(self._reasoning_buf_parts, 2000), style="dim italic")
            )
            painted = True
        if painted:
            # Automatic scroll: a user who scrolled up to read must not be
            # dragged back to the bottom by the next ~100ms repaint.
            self._scroll_end(force=False)

    def _schedule_stream_flush(self) -> None:
        """Ensure a flush happens soon, coalescing bursts of deltas into one."""
        if self._stream_flush_scheduled:
            return
        self._stream_flush_scheduled = True
        self._set_pane_timer(0.1, self._flush_stream, "_stream_flush_scheduled")

    def _set_pane_timer(self, delay, callback, latch) -> None:
        """A deferred repaint belongs to the pane that scheduled it."""
        from functools import wraps

        pane = getattr(self, "_active_pane", None)

        @wraps(callback)
        def flush():
            if pane is None or pane is self._active_pane:
                callback()
            else:
                pane.state[latch] = False

        self.set_timer(delay, flush)

    def _theme_color(self, name: str, fallback: str) -> str:
        """Resolve a theme variable to a hex string for a Rich ``Text`` style.

        Rich styles are built as plain strings, so a Textual ``$variable``
        cannot be used directly; this reads the active theme instead. Falls
        back to *fallback* if the theme (or the variable) is unavailable.
        """
        raw = None
        try:
            raw = getattr(self.app.current_theme, name, None)
        except Exception:  # noqa: BLE001 — never break rendering on a theme read
            raw = None
        if not raw:
            try:
                raw = self.app.theme_variables.get(name)
            except Exception:  # noqa: BLE001
                raw = None
        raw = (raw or fallback).strip()
        return raw.removeprefix("ansi_")

    def _render_todos(
        self, todos: list, agent_name: str | None, *, collapsed: bool = False
    ) -> Text:
        """Native todo list: status glyphs + content (no legacy panel).

        The header carries the done/total count and a collapse affordance,
        because when collapsed it is the only row on screen.
        """
        glyphs = {
            "completed": ("✓", themed("success")),
            "in_progress": ("▸", themed("warning")),
            "pending": ("☐", "dim"),
        }
        items = todos or []
        done = sum(1 for td in items if isinstance(td, dict) and td.get("status") == "completed")
        t = Text()
        name = f"{agent_name} · Todos" if agent_name else "Todos"
        caret = "▸" if collapsed else "▾"
        # The "Todos" word carries the theme's accent color (the dock itself has
        # no accent bar), so the header still reads as themed and recolors with
        # /theme.
        t.append(f"{caret} ", style="bold")
        t.append(name, style=f"bold {self._theme_color('accent', '#bb9af7')}")
        t.append(" ", style="bold")
        t.append(
            f"{done}/{len(items)}",
            style=themed("success") if items and done == len(items) else "dim",
        )
        t.append("  click to collapse" if not collapsed else "  click to expand", style="dim")
        t.append("\n")
        if collapsed:
            return t
        for td in todos or []:
            if isinstance(td, dict):
                content = td.get("content", "")
                status = td.get("status", "pending")
            else:
                content, status = str(td), "pending"
            glyph, color = glyphs.get(status, ("☐", "dim"))
            t.append(f"  {glyph} ", style=color)
            t.append(
                f"{content}\n",
                style="strike dim" if status == "completed" else "",
            )
        return t

    def _paint_todos(self, todos: list | None, agent_name: str | None = None) -> None:
        """Repaint the docked checklist, or hide it when there is nothing to show.

        The single place the dock is written. Called on TodoUpdate, on session
        switch (the widget is app-global but ``_todos`` is per-pane, so a switch
        must repaint or pane A's list would sit under pane B), and on resume.

        A fully-completed list is dismissed automatically: the checklist has
        served its purpose and should not keep costing rows above the prompt.
        """
        try:
            dock = self._w("#todo-dock", Static)
            scroll = self._w("#todo-scroll", VerticalScroll)
        except NoMatches:
            return
        items = todos or []
        # Everything checked off -> dismiss. Nothing to track any more, and a
        # stale all-green list is pure noise above the input.
        if not items or all(
            isinstance(td, dict) and td.get("status") == "completed" for td in items
        ):
            dock.remove_class("active")
            scroll.remove_class("active")
            scroll.scroll_home(animate=False)
            _paint(dock, "")
            return
        collapsed = getattr(self, "_todos_collapsed", False)
        # rstrip: every row ends in a newline, which would leave a blank line
        # inside a dock sized to its content.
        text = self._render_todos(items, agent_name, collapsed=collapsed)
        text.rstrip()
        _paint(dock, text)
        dock.set_class(collapsed, "collapsed")
        dock.add_class("active")
        scroll.set_class(collapsed, "collapsed")
        scroll.add_class("active")
        if collapsed:
            scroll.scroll_home(animate=False)

    def action_toggle_todos(self) -> None:
        """Collapse/expand the todo checklist (click the dock, or alt+t)."""
        self._todos_collapsed = not getattr(self, "_todos_collapsed", False)
        self._paint_todos(getattr(self, "_todos", None), getattr(self, "_todos_agent", None))

    def action_toggle_expand(self) -> None:
        """Expand/collapse every tool surface (ctrl+o), like other coding CLIs.

        The toggle is session-sticky: it stays on across turns until pressed
        again. Live streaming keeps the group open while a tool is running.
        """
        self._tools_expanded = not self._tools_expanded
        transcript = self._transcript()
        cards = [
            widget for widget in transcript.query(Collapsible) if widget is not self._tool_group
        ]
        if self._tools_expanded:
            for card in cards:
                card.collapsed = False
            if self._tool_group is not None:
                self._tool_group.collapsed = False
            self.notify("Tool output expanded", timeout=2)
        else:
            for card in cards:
                card.collapsed = True
            if self._tool_group is not None and self._tool_group_running is None:
                self._tool_group.collapsed = True
            self.notify("Tool output collapsed", timeout=2)
        if self._tool_group is not None:
            self._refresh_tool_group(running=self._tool_group_running)

    # ── subagent tracking (local inline text, remote task panel) ────────────────────────────────

    def _ingest_subagent_task(self, task: ev.SubagentTask) -> None:
        """Upsert one dispatch row, then repaint.

        A dispatch arrives twice: once when it is launched (type, label, start
        time) and once when it finishes (status, duration, error). Neither event
        carries all the fields, so the later one inherits what it does not have
        rather than blanking the row.
        """
        existing = self._subagent_rows.get(task.task_id)
        if existing is None and self._subagents_stale:
            # A new turn drops finished history, but background tasks can
            # still be running independently of the previous foreground turn.
            self._subagent_rows = {
                key: row for key, row in self._subagent_rows.items() if row.status == "running"
            }
            phases = {row.phase_id for row in self._subagent_rows.values()}
            self._subagent_phase_order = [p for p in self._subagent_phase_order if p in phases]
            self._subagent_collapsed_phases.intersection_update(phases)
            self._subagent_previews = {
                key: log
                for key, log in self._subagent_previews.items()
                if key in self._subagent_rows
            }
            self._subagent_details = {
                key: details
                for key, details in self._subagent_details.items()
                if key in self._subagent_rows
            }
            self._inline_subagents = {
                key: widget
                for key, widget in self._inline_subagents.items()
                if key in self._subagent_widgets
            }
            self._subagents_stale = False
        if existing is not None:
            for field in (
                "phase_id",
                "subagent_type",
                "label",
                "description",
                "started_at",
                "model",
            ):
                if not getattr(task, field, None):
                    setattr(task, field, getattr(existing, field, None))
        if task.model is None:
            # Resolved by role, not blanket-inherited: a subagent or async row may
            # run on a model of its own now. Falls back to the session model when
            # the role is unset, which is what this used to always show.
            task.model = self._panel_model_for(task.phase_kind)
        if task.phase_id and task.phase_id not in self._subagent_phase_order:
            self._subagent_phase_order.append(task.phase_id)
        self._subagent_rows[task.task_id] = task
        # Completed and stopped rows disappear from the live panel.
        self._subagents_collapsed = not any(
            row.status == "running" for row in self._subagent_rows.values()
        )
        self._schedule_subagents_paint()

    def _panel_model_for(self, phase_kind: str) -> str:
        """Resolve a panel row's MODEL by role, memoized, without blocking the UI.

        ``panel_row_model`` builds a NovaConfig when no config is passed, and
        that construction reads the keychain (~8 ms, seconds when the keychain
        is slow) — so a cache miss resolves on a thread. The row shows the
        session model until the answer arrives; the cache is cleared when the
        model screen writes role models back.
        """
        key = (phase_kind, self.model_name)
        cached = self._panel_model_cache.get(key)
        if cached is not None:
            return cached
        if key not in self._panel_model_pending:
            self._panel_model_pending.add(key)
            generation = self._panel_model_generation
            config = self._panel_config

            def resolve() -> None:
                from novacode_cli.config.role_models import panel_row_model

                try:
                    if config is None:
                        from novacode_cli.config.nova_config import NovaConfig

                        built = NovaConfig()
                    else:
                        built = config
                    model = panel_row_model(phase_kind, key[1], built)
                except Exception:  # noqa: BLE001 — the row keeps the session model
                    logger.debug("Panel model lookup failed", exc_info=True)
                    built, model = None, None
                self._post_to_ui(self._panel_model_ready, key, built, model, generation)

            threading.Thread(target=resolve, name="nova-panel-model", daemon=True).start()
        return self.model_name

    def _panel_model_ready(
        self, key: tuple[str, str], config: object, model: str | None, generation: int
    ) -> None:
        """Adopt a resolved role model and relabel the rows that showed the placeholder."""
        self._panel_model_pending.discard(key)
        if model is None or generation != self._panel_model_generation:
            return  # Failed, or role models were rewritten while it ran.
        if self._panel_config is None:
            self._panel_config = config
        self._panel_model_cache[key] = model
        relabelled = False
        for row in self._subagent_rows.values():
            if row.phase_kind == key[0] and row.model == key[1] and row.model != model:
                row.model = model
                relabelled = True
        if relabelled:
            self._schedule_subagents_paint()

    def _subagent_task_list(self) -> list[Any]:
        """Active rows in arrival order, capped for a runaway fan-out.

        The dock lists background work — async tasks, Code-Mode delegations
        (``phase_kind == "code"``) and compacting rows. Foreground dispatches
        (direct/eval) render inline in the transcript instead.
        """
        rows = [
            row
            for row in self._subagent_rows.values()
            if row.status == "running" and (row.phase_kind in ("async", "code") or row.compacting)
        ]
        if len(rows) > subagent_tasks.MAX_ROWS:
            rows = rows[-subagent_tasks.MAX_ROWS :]
        return rows

    def _schedule_subagents_paint(self) -> None:
        """Coalesce repaints: a fan-out delivers its start events in a burst.

        Gated on a deadline, not on the timer handle: the handle can only be
        cleared by the callback, so a one-shot timer that never runs would block
        every later repaint for the rest of the session. A deadline expires, so
        the worst case is one skipped frame.
        """
        now = time.monotonic()
        if now < self._subagents_paint_due:
            return
        self._subagents_paint_due = now + 0.1
        self._subagents_paint_timer = self.set_timer(0.1, self._paint_subagents)

    def _paint_subagents(self) -> None:
        """The single place the panel is written."""
        self._subagents_paint_timer = None
        self._subagents_paint_due = 0.0
        try:
            dock = self._w("#subagents-dock", SubagentsDock)
            title = self._w("#subagents-title", Static)
            body = self._w("#subagents-body", Static)
        except NoMatches:
            return

        rows = self._subagent_task_list()
        dock.set_class(self._subagents_collapsed, "collapsed")
        if not rows:
            dock.remove_class("active")
            _paint(title, "")
            _paint(body, "")
            self._subagents_rows_by_line = []
            self._subagents_body_rendered = False
            self._stop_subagents_tick()
            return

        now = time.time()
        _paint(title, subagent_tasks.panel_title(rows, collapsed=self._subagents_collapsed))
        if self._subagents_collapsed:
            # The CSS hides the body while collapsed, so its render — O(rows)
            # per tick — is pure waste. Clear it once; the next expand repaints.
            self._subagents_rows_by_line = []
            self._subagents_task_column = 0
            if getattr(self, "_subagents_body_rendered", True):
                _paint(body, "")
                self._subagents_body_rendered = False
            self._stop_subagents_tick()
            return
        self._subagents_body_rendered = True
        rendered = subagent_tasks.panel_body(
            rows,
            width=self._subagents_width(dock),
            now=now,
            phase_order=self._subagent_phase_order,
            collapsed_phases=self._subagent_collapsed_phases,
        )
        _paint(body, Text("\n").join(rendered.lines) if rendered.lines else "")
        self._subagents_rows_by_line = [
            (rendered.row_phases[index], rendered.row_tasks[index])
            for index in range(len(rendered.lines))
        ]
        self._subagents_task_column = rendered.task_column
        dock.add_class("active")
        # Only a running row's TIME moves, so the 1s repaint is only worth having
        # while something runs.
        if any(row.status == "running" for row in rows):
            self._start_subagents_tick()
        else:
            self._stop_subagents_tick()

    def _subagents_width(self, dock: Widget) -> int:
        """Cells available to a panel line.

        From the dock's own size minus its horizontal padding (``0 2`` each
        side): ``content_size`` does not subtract padding, and rendering at the
        un-padded width made every row long enough to wrap its TIME column, which
        is the one thing a column layout must never do.
        """
        try:
            width = int(dock.size.width) - 4
        except Exception:  # noqa: BLE001 — not laid out yet
            width = 0
        if width <= 0:
            try:
                width = int(self.size.width or 0) - 6
            except Exception:  # noqa: BLE001
                width = 0
        return max(40, width)

    def _start_subagents_tick(self) -> None:
        if self._subagents_tick is None:
            self._subagents_tick = self.set_interval(1.0, self._paint_subagents)

    def _stop_subagents_tick(self) -> None:
        if self._subagents_tick is not None:
            with suppress(Exception):
                self._subagents_tick.stop()
            self._subagents_tick = None

    def _reset_subagents(self) -> None:
        """Drop the last run's rows, so a new turn starts from an empty panel."""
        self._stop_subagents_tick()
        if self._subagents_paint_timer is not None:
            self._subagents_paint_timer.stop()
            self._subagents_paint_timer = None
        self._subagents_paint_due = 0.0
        self._subagent_rows.clear()
        self._inline_subagents.clear()
        self._subagent_widgets.clear()
        self._subagent_phase_order.clear()
        self._subagent_collapsed_phases.clear()
        self._subagent_previews.clear()
        self._subagent_details.clear()
        self._subagents_collapsed = False
        self._subagents_stale = False
        self._subagents_rows_by_line = []

    def _stop_foreground_subagents(self) -> None:
        """Freeze unfinished sync rows when their owning turn ends."""
        now = time.time()
        for row in self._subagent_rows.values():
            if row.status == "running" and row.phase_kind not in {"async", "team"}:
                row.duration_ms = int(subagent_tasks.elapsed_for(row, now) * 1000)
                row.status = "stopped"
                widget = self._inline_subagents.get(row.task_id)
                if widget is not None:
                    _paint(widget, self._inline_subagent_text(row))
                self._subagent_widgets.pop(row.task_id, None)
        # A dispatch can be interrupted before its detailed task event arrives.
        for task_id, (widget, _, name, started) in list(self._subagent_widgets.items()):
            row = self._subagent_rows.get(task_id)
            if row is not None and row.phase_kind == "team":
                continue  # Teammates outlive the lead's current turn.
            _paint(
                widget,
                self._inline_subagent_text(
                    ev.SubagentTask(
                        task_id=task_id,
                        subagent_type=name,
                        status="stopped",
                        duration_ms=int(max(0, now - started) * 1000),
                    )
                ),
            )
            self._subagent_widgets.pop(task_id, None)
        self._subagents_stale = True
        self._paint_subagents()

    def _ingest_async_tasks(self, tasks: object) -> None:
        """Show remote async subagents in the same panel.

        They refresh on the watcher's existing cadence (it polls the runs every
        few seconds), so these rows are near-live rather than live, and they carry
        no duration. Their model belongs to the server rather than to this session,
        so the row names the stored async role, or the server's own default.
        """
        if not isinstance(tasks, dict):
            return
        now = time.time()
        changed = False
        seen_async: set[str] = set()
        for entry in tasks.values():
            row = subagent_tasks.task_from_async_entry(entry, now=now, model=None)
            if row is None:
                continue
            # Same fallback key task_from_async_entry uses, so an entry that
            # lacks task_id but has thread_id maps to the SAME row on every
            # poll instead of flickering between a seen/missing id.
            if isinstance(entry, dict):
                seen_async.add(str(entry.get("task_id") or entry.get("thread_id") or ""))
            # The server decides this one's model, so naming the async role (or
            # the server default) is the honest label. It was blanked as unknown,
            # which was right only while a local model was all a row could mean.
            row.model = self._panel_model_for("async")
            existing = self._subagent_rows.get(row.task_id)
            if (
                existing is not None
                and row.status != "running"
                and existing.status == row.status
                and existing.duration_ms is not None
            ):
                # The finished entry stays in graph state, so re-deriving the
                # duration from created_at inflated the TIME column forever.
                row.duration_ms = existing.duration_ms
            self._subagent_rows[row.task_id] = row
            if row.phase_id and row.phase_id not in self._subagent_phase_order:
                self._subagent_phase_order.append(row.phase_id)
            changed = True
        stale = [
            task_id
            for task_id in self._subagent_rows
            if task_id.startswith("async:") and task_id[len("async:") :] not in seen_async
        ]
        for task_id in stale:
            del self._subagent_rows[task_id]
            changed = True
        if changed:
            self._subagents_collapsed = not any(
                row.status == "running" for row in self._subagent_rows.values()
            )
            self._schedule_subagents_paint()

    def _open_image_preview(self, path: str) -> None:
        """Inspect an image the agent read (Sixel/TGP or half-block fallback)."""
        # Agent-side reads use virtual roots ("/.shots/x.png" lives at
        # "<workspace>/.shots/x.png"); resolve against the workspace like the
        # remote bridges do, so a click doesn't hit a nonexistent root path.
        try:
            from novacode_cli.config.config import settings
            from novacode_cli.remote.images import resolve_workspace_image

            root = str(settings.get_workspace_root() or Path.cwd())
            resolved = resolve_workspace_image(path, root)
            if resolved is not None:
                path = str(resolved)
        except Exception:  # noqa: BLE001 — the preview shows its own load error
            pass
        self.push_screen(ImagePreviewScreen(path))

    def _open_subagent_preview(self, task_id: str) -> None:
        """Show what one row is doing, updating while it runs."""
        opened = self._subagent_rows.get(task_id)
        if opened is None or opened.phase_kind == "team":
            return

        # The same header the main page gives the agent's own turns.
        label = self._agent_label(opened.subagent_type or "subagent")
        label.stylize("bold")

        def snapshot() -> tuple[Text, str, list, dict]:
            row = self._subagent_rows.get(task_id, opened)
            title = Text()
            title.append(f"{subagent_tasks.status_glyph(row.status)} ", style=themed("primary"))
            title.append_text(label)
            if row.phase_id == subagent_tasks.PROFILE_PHASE:
                title.append(f" · {task_id[:8]}", style="dim")
            elapsed = subagent_tasks.format_elapsed(subagent_tasks.elapsed_for(row))
            title.append(f"  {row.status} · {elapsed} · {row.model or '—'}", style="dim")
            # An async row's description is its thread id, not a prompt.
            task = "" if row.phase_kind == "async" else (row.description or row.label)
            return (
                title,
                task,
                self._subagent_previews.get(task_id) or [],
                self._subagent_details.get(task_id) or {},
            )

        screen = SubagentPreviewScreen(snapshot, label=label, palette=self._palette)
        self.push_screen(screen)
        if opened.phase_kind == "async":
            self._follow_async_preview(task_id, screen)

    @work(group="subagent-preview")
    async def _follow_async_preview(self, task_id: str, screen: SubagentPreviewScreen) -> None:
        """Poll a remote agent's thread while its preview is open.

        An async agent runs on the agent server, so nothing it does reaches this
        process's stream: its messages are read from the thread's state instead.
        That is checkpointed per step, so this is step-by-step rather than
        token-by-token. One worker per open preview: ``exclusive`` in a shared
        group cancelled the first preview's poller the moment a second was
        opened, freezing it at its last snapshot.
        """
        from langgraph_sdk import get_client

        from novacode_cli.agents.default_subagents.async_subagents import retrieve_async_subagents

        row = self._subagent_rows.get(task_id)
        if row is None or row.phase_kind != "async":
            return
        spec = next((s for s in retrieve_async_subagents() if s["name"] == row.subagent_type), None)
        if spec is None:
            self._subagent_previews[task_id] = [("error", "The agent server is not available.", "")]
            return
        client = get_client(url=spec.get("url"), headers=spec.get("headers") or {})
        thread_id = row.description or task_id.removeprefix("async:")
        shown: object = None
        while screen in self.screen_stack:
            try:
                state = await client.threads.get_state(thread_id)
                messages = (state.get("values") or {}).get("messages")
                # A step takes seconds; most polls return the thread unchanged,
                # and rebuilding the whole preview is O(messages) on the UI loop.
                if task_id not in self._subagent_previews or messages != shown:
                    self._subagent_previews[task_id] = subagent_tasks.remote_preview(messages)
                    self._subagent_details[task_id] = subagent_tasks.remote_details(messages)
                    shown = messages
            except Exception as exc:  # noqa: BLE001 — a preview must never break the session
                shown = None
                self._subagent_previews[task_id] = [
                    ("error", f"Could not read the agent's thread: {exc}", "")
                ]
            if self._subagent_rows.get(task_id, row).status != "running":
                return
            await asyncio.sleep(2.0)

    def action_toggle_subagents(self) -> None:
        """Collapse/expand the subagents panel (click the dock, or alt+s)."""
        self._subagents_collapsed = not self._subagents_collapsed
        self._paint_subagents()

    def _on_subagents_click(self, y: int, x: int | None = None) -> None:
        """A click on a task previews it, on a phase folds it; elsewhere folds the panel.

        ``y`` is dock-relative, so line 0 is the header and the table starts one
        line below it. ``x`` is body-relative and says which pane a line was
        clicked in, since a phase and a task share a line; without it the phase
        wins.
        """
        row = y - 1
        if 0 <= row < len(self._subagents_rows_by_line):
            phase_id, task_id = self._subagents_rows_by_line[row]
            if task_id and x is not None and x >= self._subagents_task_column:
                self._open_subagent_preview(task_id)
                return
            if phase_id and (x is None or x < self._subagents_task_column):
                if phase_id in self._subagent_collapsed_phases:
                    self._subagent_collapsed_phases.discard(phase_id)
                else:
                    self._subagent_collapsed_phases.add(phase_id)
                self._paint_subagents()
                return
        self.action_toggle_subagents()

    def _pop_tool(self, call_id: str | None) -> "tuple[Collapsible, Static | None, str] | None":
        """Find (and stop tracking) the tool component for a result."""
        entry = None
        if call_id and call_id in self._tool_components:
            entry = self._tool_components.pop(call_id)
        elif self._last_tool is not None:
            entry = self._last_tool
        if entry is not None and entry is self._last_tool:
            self._last_tool = None
        return entry

    @staticmethod
    def _render_diff_text(diff: str, max_lines: int = 500, path: str | None = None) -> Text:
        """Render a unified diff natively with +/- coloring (no legacy capture).

        When ``path`` resolves to a known language, syntax token colours are
        overlaid on the diff-marker colour (foreground only), so added/removed
        lines stay visually distinct.
        """
        from novacode_cli.ui.diff_highlight import highlight_line, lexer_for_path

        lexer = lexer_for_path(path)
        t = Text()
        lines = diff.splitlines()
        for line in lines[:max_lines]:
            if line.startswith(("+++", "---")):
                t.append(line + "\n", style="dim")
            elif line.startswith("@@"):
                t.append(line + "\n", style=themed("primary"))
            elif line.startswith(("+", "-")):
                # Use an explicit background so the add/remove signal is a
                # filled block (matching the Rich path's "white on dark_green"
                # / "white on dark_red"), not just coloured text. Syntax token
                # colours overlay the foreground only.
                bg = "dark_green" if line.startswith("+") else "dark_red"
                base = f"white on {bg}"
                marker, code = line[0], line[1:]
                t.append(marker, style=base)
                for text, style in highlight_line(code, lexer):
                    t.append(text, style=f"{style} on {bg}" if style else base)
                t.append("\n")
            else:
                for text, style in highlight_line(line, lexer):
                    t.append(text, style=style or "dim")
                t.append("\n")
        if len(lines) > max_lines:
            t.append(f"… {len(lines) - max_lines} more lines\n", style="dim italic")
        return t

    def _fileop_body(self, rec, full_output: str) -> Text:
        """Native body for a file-op component: diff for writes/edits, content for reads."""
        diff = self._fileop_diff(rec)
        path = getattr(rec, "display_path", None) if rec is not None else None
        if diff:
            return self._render_diff_text(diff, path=path)
        out = (
            full_output
            or (getattr(rec, "read_output", None) if rec is not None else None)
            or "(no output)"
        )
        if len(out) > 6000:
            out = out[:6000] + "\n… (truncated)"
        return Text(out)

    @staticmethod
    def _fileop_diff(rec: FileOperationRecord | None) -> str | None:
        """Use the recorded change, including writes without a unified diff."""
        diff = getattr(rec, "diff", None)
        after = getattr(rec, "after_content", None)
        return diff or ("\n".join("+" + line for line in after.splitlines()) if after else None)

    def _set_diff_preview_style(self, style: str) -> None:
        """Apply the selected diff layout to current and hidden session previews."""
        self._diff_preview_style = diff_preview_style(style)
        for preview in self.query(DiffPreview):
            preview.set_preview_style(self._diff_preview_style)

    def _attach_nested_file_op(self, event: ev.FileOp) -> None:
        """Show a Code Mode edit's diff inside the eval card that performed it.

        A snippet's writes have no card of their own — the eval call is the only
        row the transcript has — so an eval that edited twelve files otherwise
        said nothing about any of them. The first few diffs are drawn in full;
        the rest only count, because one measured session ran 47 edits across
        240 snippets and a wall of diffs is not read.
        """
        rec = event.record
        summary = self._fileop_summary(rec)
        entry = self._tool_components.get(event.parent_call_id or "")
        panel = entry[0] if entry is not None else None
        if not isinstance(panel, CodeModePanel):
            # The eval card is gone (trimmed, or a resumed turn): keep the fact,
            # drop the diff.
            self._mark_tool_group_result(event.parent_call_id, is_error=False, detail=summary)
            return
        if not summary:
            return
        if panel.diff_block_count >= _CODE_MODE_FILE_NOTES_MAX:
            return
        path = getattr(rec, "display_path", None)
        block = Text(f"• {path or 'file'}  {summary}", style="dim")
        if panel.diff_block_count < _CODE_MODE_DIFF_MAX_FILES and (diff := self._fileop_diff(rec)):
            block.append("\n")
            block.append_text(
                self._render_diff_text(diff, max_lines=_CODE_MODE_DIFF_MAX_LINES, path=path)
            )
        panel.attach_diff_block(block)
        if panel.diff_block_count == 1:
            # Open once, when the first change lands: a diff inside a collapsed
            # card is the same as no diff.
            panel.collapsed = False
            self._scroll_end()

    def _fileop_summary(self, rec) -> str:
        """A concise '+A / -D' (or 'Read N lines') summary for a file-op title."""
        if rec is None:
            return ""
        tn = getattr(rec, "tool_name", "")
        m = getattr(rec, "metrics", None)
        added = getattr(m, "lines_added", 0) or 0
        removed = getattr(m, "lines_removed", 0) or 0
        if tn == "read_file":
            # Reads populate `lines_read` (file_ops.py), never `lines_written`;
            # reading the wrong field made every read summarize as bare "Read".
            n = getattr(m, "lines_read", 0) or 0
            return f"Read {n} lines" if n else "Read"
        return f"+{added} / -{removed}"

    # -- condensed tool group -------------------------------------------------

    @staticmethod
    def _oneline(s: str, limit: int = 110) -> str:
        """Collapse whitespace/newlines and truncate to a single short line."""
        s = " ".join((s or "").split())
        return s if len(s) <= limit else s[: limit - 1] + "…"

    async def _ensure_tool_group(self) -> None:
        """Create + mount the condensed tool-group panel if one isn't open."""
        if self._tool_group is not None:
            return
        self._tool_group_entries = []
        self._tool_group_lines = {}
        self._tool_group_last_idx = None
        self._tool_group_log_lines = 0
        body = Vertical(classes="toolbody")
        comp = Collapsible(body, title="● tool calls", collapsed=True)
        comp.add_class("tool")
        animate_entrance(comp, "zoom")
        self._tool_group = comp
        self._tool_group_body = body
        # Mount directly (not via _mount) so we don't immediately close the group
        # we're creating.
        await self._transcript().mount(comp)
        await body.mount(Static("", id="tool-group-list"))
        await body.mount(
            OutputLog(
                id="tool-group-log",
                classes="terminal-log",
                highlight=True,
                markup=True,
                max_lines=_LOG_MAX_LINES,
            )
        )
        hint = Static(
            Text("Ctrl+B · run in background", style="dim"), id="tool-group-background-hint"
        )
        hint.display = False
        await body.mount(hint)
        self._prune_transcript()
        self._scroll_end()

    def _close_tool_group(self) -> None:
        """Detach the current tool group so the next burst starts fresh."""
        # Paint any coalesced state BEFORE detaching: a pending timer would
        # otherwise fire after _tool_group is None and drop the final result,
        # leaving the last call showing as still-running.
        if self._tool_group_refresh_scheduled:
            self._tool_group_refresh_scheduled = False
            self._refresh_tool_group(running=self._tool_group_running)
        self._tool_group_running = None
        if self._tool_group_body is not None:
            with contextlib.suppress(NoMatches):
                self._tool_group_body.query_one(
                    "#tool-group-background-hint", Static
                ).display = False
        self._tool_group = None
        self._tool_group_body = None
        self._tool_group_entries = []
        self._tool_group_lines = {}
        self._tool_group_last_idx = None
        self._tool_group_log_lines = 0

    def _render_tool_line(self, entry: dict) -> Text:
        """One compact line for a single tool call in the group body.

        The status mark is a bullet coloured from the active theme rather than an
        emoji: ``⏳``/``✓``/``✗`` are painted by the terminal's own font, so
        ``/theme`` could not move them and they sat at a different weight and
        baseline from the rest of the line. A ``•`` in the theme's success/error/
        warning colour reads as one piece with the text around it.
        """
        pal = self._palette
        err = entry["error"]
        mark = entry["mark"]
        if err:
            mark_style = f"bold {pal.tool_fail}"
        elif mark == "done":
            mark_style = f"bold {pal.tool_ok}"
        else:
            mark_style = f"bold {pal.tool_pending}"
        body_style = pal.tool_fail if err else pal.dim
        t = Text()
        t.append("• ", style=mark_style)
        t.append(entry["base"], style=body_style)
        if entry["detail"]:
            t.append(f"  — {entry['detail']}", style=body_style)
        return t

    def _render_error_detail(self, detail: str) -> Text:
        """A failed call's full output, indented under its line.

        Rendered as a bordered, indented block rather than a nested
        ``Collapsible``: the group body is a single ``Static`` holding one
        ``Text``, so a real widget cannot be mounted inside it without rebuilding
        the whole panel as a container. The block is capped so one enormous
        traceback cannot push the rest of the group off screen, and the cap is
        stated in the text rather than applied silently.
        """
        pal = self._palette
        lines = detail.splitlines() or [detail]
        cap = _TOOL_ERROR_MAX_LINES
        shown = lines[:cap]
        out = Text()
        for line in shown:
            out.append("    │ ", style=pal.faint)
            out.append(line, style=pal.tool_fail)
            out.append("\n")
        if len(lines) > cap:
            out.append("    │ ", style=pal.faint)
            out.append(f"… {len(lines) - cap} more lines", style=pal.dim)
            out.append("\n")
        # Drop the trailing newline; the caller adds its own separator.
        if out.plain.endswith("\n"):
            out = out[:-1]
        return out

    def _schedule_tool_group_refresh(self, *, running: str | None = None) -> None:
        """Coalesce a burst of tool events into one repaint (~100ms), like
        :meth:`_schedule_stream_flush` does for token deltas.

        A tool-heavy turn fires two events per call (start + result), each of
        which repainted the group immediately. Ten quick calls meant twenty
        repaints of the same widget within a few hundred ms, and a repaint at
        120 entries costs ~4 ms. Deferring collapses that to one paint per
        window while the entries themselves stay updated synchronously, so no
        state is lost — only redundant paints.
        """
        # Keep the most recent running label: the last event in the window is
        # the one whose state the paint should show.
        self._tool_group_running = running
        if self._tool_group_refresh_scheduled:
            return
        self._tool_group_refresh_scheduled = True
        self._set_pane_timer(0.1, self._flush_tool_group_refresh, "_tool_group_refresh_scheduled")

    def _flush_tool_group_refresh(self) -> None:
        """Paint the coalesced tool-group state (see _schedule_tool_group_refresh)."""
        self._tool_group_refresh_scheduled = False
        self._refresh_tool_group(running=self._tool_group_running)

    def _refresh_tool_group(self, *, running: str | None = None) -> None:
        """Repaint the group body + title from the current entries.

        Entries are grouped under a category heading (``Explored``, ``Edited``,
        ``Ran``, …) with a count, so a long run of tools reads as a few labelled
        sections rather than one flat list. Categories keep the order they first
        appear in, so the panel mirrors the order the agent actually worked.

        Each line is rendered once and cached on its entry: this runs on EVERY
        tool call and every tool result, and re-rendering all ~100 lines each
        time made tool events O(n) — measured at 4.4 ms per call at 20 calls
        rising to 10.1 ms at 120, the dominant per-event cost on a tool-heavy
        turn. Only the entry that actually changed is re-rendered; the cache is
        dropped by the two mutators (_add_tool_group_call /
        _mark_tool_group_result), so it cannot go stale.
        """
        if self._tool_group is None or self._tool_group_body is None:
            return
        entries = self._tool_group_entries[-100:]

        # Bucket by category, preserving first-seen order.
        sections: dict[str, list[dict]] = {}
        for entry in entries:
            sections.setdefault(entry.get("category") or _OTHER_CATEGORY, []).append(entry)

        body = Text()
        heading_style = f"bold {self._palette.tool_heading}"
        first_section = True
        for cat, items in sections.items():
            if not first_section:
                body.append("\n")
            first_section = False
            # Heading: "→ Explored — 3 reads"
            body.append(f"{_category_glyph(cat)} ", style=heading_style)
            body.append(cat, style=heading_style)
            body.append(f" — {len(items)} {self._category_noun(cat, len(items))}\n", style="dim")
            for entry in items:
                line = entry.get("_line")
                if line is None:
                    line = self._render_tool_line(entry)
                    entry["_line"] = line
                body.append_text(line)
                body.append("\n")
                # A failed call's full output, indented under its line. The
                # one-line detail is a 110-char summary; a traceback is what the
                # user actually needs, and truncating it away was the reason
                # failures were hard to diagnose from the transcript.
                detail = entry.get("error_detail")
                if detail:
                    body.append_text(self._render_error_detail(detail))
                    body.append("\n")
        # Drop the trailing newline from the last line.
        if body.plain.endswith("\n"):
            body = body[:-1]

        try:
            _paint(self._tool_group_body.query_one("#tool-group-list", Static), body)
        except Exception:
            pass
        n = len(self._tool_group_entries)
        title = motion.tool_group_title(n, running, self._spinner_frame, self._palette)
        if self._tool_group.collapsed and not self._tools_expanded:
            title.append("   ctrl+o to expand", style=self._palette.dim)
        self._tool_group.title = title

    @staticmethod
    def _category_noun(cat: str, count: int) -> str:
        """A pluralised noun for a category heading (``3 reads``, ``1 edit``)."""
        nouns = {
            "Explored": ("read", "reads"),
            "Edited": ("edit", "edits"),
            "Ran": ("command", "commands"),
            "Delegated": ("task", "tasks"),
            "Planned": ("step", "steps"),
            "Remembered": ("memory", "memories"),
            "Produced": ("artifact", "artifacts"),
            "Tasks": ("check", "checks"),
            _OTHER_CATEGORY: ("call", "calls"),
        }
        singular, plural = nouns.get(cat, ("call", "calls"))
        return singular if count == 1 else plural

    def _add_tool_group_call(self, call_id: str | None, base: str, name: str) -> None:
        """Append a 'running' line for a new tool call."""
        entry = {
            "base": self._oneline(base),
            "mark": "running",
            "detail": "",
            "error": False,
            "category": _tool_category(name),
            "backgroundable": name in {"shell", "bash", "execute", "execute_bash", "run_command"},
        }
        idx = len(self._tool_group_entries)
        self._tool_group_entries.append(entry)
        if call_id:
            self._tool_group_lines[call_id] = idx
        self._tool_group_last_idx = idx

        # If running a shell command execution, activate and clear the live log widget
        if (
            name
            in {
                "shell",
                "bash",
                "execute",
                "execute_bash",
                "run_command",
                "run_tests",
                "start_dev_server",
            }
            and self._tool_group is not None
        ):
            # Guard against a concurrently-closed group: _ensure_tool_group sets
            # self._tool_group before its awaits complete, so _close_tool_group
            # (a turn boundary, a queued non-tool event) can null it while this
            # path still runs. Mirrors the guard in _mark_tool_group_result.
            self._tool_group.collapsed = False
            try:
                log_widget = self._tool_group_body.query_one("#tool-group-log", OutputLog)
                log_widget.clear()
                log_widget.add_class("active")
                log_widget.write(Text(f"$ {base}\n"))
                self._tool_group_log_lines = 1 + base.count("\n")
                log_widget.styles.height = min(max(self._tool_group_log_lines + 2, 5), 8)
            except Exception:
                pass

        self._schedule_tool_group_refresh(running=name)
        self._refresh_shell_hint()

    def _refresh_shell_hint(self) -> None:
        """Offer the shortcut only while an execution tool remains in flight."""
        if self._tool_group_body is None:
            return
        with contextlib.suppress(NoMatches):
            hint = self._tool_group_body.query_one("#tool-group-background-hint", Static)
            hint.display = any(
                entry.get("backgroundable") and entry.get("mark") == "running"
                for entry in self._tool_group_entries
            )

    def _trim_tool_group_history(self) -> None:
        """Bound completed tool rows while preserving any still-running calls."""
        entries = self._tool_group_entries
        if len(entries) <= 200:
            return
        keep_from = len(entries) - 200
        kept_indices = [
            index
            for index, entry in enumerate(entries)
            if index >= keep_from or entry.get("mark") == "running"
        ]
        if len(kept_indices) == len(entries):
            return
        remap = {old: new for new, old in enumerate(kept_indices)}
        self._tool_group_entries = [entries[index] for index in kept_indices]
        self._tool_group_lines = {
            call_id: remap[index]
            for call_id, index in self._tool_group_lines.items()
            if index in remap
        }
        if self._tool_group_last_idx is not None:
            self._tool_group_last_idx = remap.get(self._tool_group_last_idx)

    def _mark_tool_group_result(self, call_id: str | None, *, is_error: bool, detail: str) -> None:
        """Finalize the matching tool line with its status + a short result."""
        idx: int | None = None
        if call_id is not None and call_id in self._tool_group_lines:
            idx = self._tool_group_lines[call_id]
        elif self._tool_group_last_idx is not None:
            idx = self._tool_group_last_idx
        if idx is None or idx >= len(self._tool_group_entries):
            # No open group line (group already closed) — compact fallback line.
            if detail:
                self._log(
                    Text(
                        f"  ⎿  {self._oneline(detail)}",
                        style=self._palette.tool_fail if is_error else self._palette.dim,
                    ),
                    transcript=True,
                )
            return
        entry = self._tool_group_entries[idx]
        entry["mark"] = "failed" if is_error else "done"
        entry["error"] = is_error
        entry["detail"] = self._oneline(detail)
        entry["_line"] = None  # fields changed → drop the cached render
        self._refresh_shell_hint()
        # Surface failures: pop the group open so the error isn't hidden — and
        # paint NOW rather than on the coalescing timer, or the group would
        # expand to show content that is still up to 100 ms stale.
        if is_error and self._tool_group is not None:
            self._tool_group.collapsed = False
            self._tool_group_refresh_scheduled = False
            self._refresh_tool_group()
        else:
            self._schedule_tool_group_refresh()

    def _set_tool_error_detail(self, call_id: str | None, full_output: str) -> None:
        """Attach a failed call's full output so the group can expand it.

        The one-line ``detail`` is a 110-char summary; a traceback or a compiler
        error is far longer and is exactly what the user needs to read. Storing
        the full text on the entry lets :meth:`_refresh_tool_group` render it
        under a nested ``Collapsible`` instead of truncating it away.
        """
        idx: int | None = None
        if call_id is not None and call_id in self._tool_group_lines:
            idx = self._tool_group_lines[call_id]
        elif self._tool_group_last_idx is not None:
            idx = self._tool_group_last_idx
        if idx is None or idx >= len(self._tool_group_entries):
            return
        text = (full_output or "").strip()
        if not text:
            return
        if len(text) > _TOOL_ERROR_MAX_CHARS:
            text = text[:_TOOL_ERROR_MAX_CHARS] + "\n… (truncated)"
        self._tool_group_entries[idx]["error_detail"] = text

    def _settle_open_tools(self) -> None:
        """Finish rows whose result will never come, or each ticks every second forever."""
        moved = getattr(self, "_detach_cancelling", False)
        rows = {id(entry[0]): entry[0] for entry in self._tool_components.values()}
        if self._last_tool is not None:
            rows[id(self._last_tool[0])] = self._last_tool[0]
        for row in rows.values():
            if isinstance(row, CodeModePanel) and row.is_attached:
                for hint in row.query(".background-shell-hint"):
                    hint.display = False
                row.finish(
                    "", is_error=False, preview="Moved to background" if moved else "Interrupted"
                )

    def _finalize_tool(
        self, call_id: str | None, preview: str, full_output: str, *, is_error: bool
    ) -> None:
        entry = self._pop_tool(call_id)
        if entry is None:
            self._log(
                Text(
                    f"  ⎿  {preview}",
                    style=self._palette.tool_fail if is_error else self._palette.dim,
                ),
                transcript=True,
            )
            return
        comp, body, base = entry
        for hint in comp.query(".background-shell-hint"):
            hint.display = False
        pal = self._palette
        if isinstance(comp, CodeModePanel):
            comp.finish(full_output or "", is_error=is_error, preview=preview)
            if isinstance(body, OutputLog):
                final = full_output or preview or "(no output)"
                if not is_error and body.tail_matches(final):
                    # Live output already painted exactly this; skip the
                    # clear()+write() rebuild of up to 200k chars.
                    body.scroll_end(animate=False)
                    return
                body.clear()
                body.write(
                    Text(
                        final,
                        style=pal.tool_fail if is_error else "",
                    )
                )
                body.scroll_end(animate=False)
            return
        mark = "•"
        comp.title = f"{base}  {mark} {_esc(preview)}"
        out = full_output or "(no output)"
        if len(out) > _TOOL_ERROR_MAX_CHARS:
            out = out[:_TOOL_ERROR_MAX_CHARS] + "\n… (truncated)"
        body_style = pal.tool_fail if is_error else ""
        if isinstance(body, OutputLog):
            if not is_error and body.tail_matches(out):
                # Live output already painted exactly this; skip the rebuild.
                # Unlike the CodeModePanel branch above, `out` was head-truncated
                # to _TOOL_ERROR_MAX_CHARS, so the avoided clear()+write() is
                # bounded by that cap — the untruncated-200k-char rebuild-skip
                # win is only real in the CodeModePanel branch.
                body.scroll_end(animate=False)
                return
            body.clear()
            body.write(Text(out, style=body_style))
            body.scroll_end(animate=False)
        else:
            body.update(Text(out, style=body_style))

    @staticmethod
    def _inline_subagent_text(task: ev.SubagentTask) -> Text:
        """Literal, compact status text; no markup links or disclosure controls."""
        name = " ".join((task.subagent_type or "subagent").split())
        status = {"done": "completed", "failed": "failed", "stopped": "stopped"}.get(
            task.status, "running"
        )
        style = "dim" if status == "running" else (themed("primary") if status == "completed" else themed("warning"))
        text = Text(f"  {name} · {status}", style=style)
        label = " ".join(task.label.split())
        if label and label != name:
            text.append(f" — {label[:120]}", style="dim")
        if task.duration_ms is not None:
            text.append(f" ({task.duration_ms / 1000:.1f}s)", style="dim")
        if task.error:
            error = " ".join(task.error.split())
            text.append(f" — {error[:180]}", style=themed("warning"))
        return text

    async def _show_team_note(self, note: ev.TeamNote) -> None:
        """Put Team mode in the chat: each agent speaks under its own name.

        A teammate's own words read as an ordinary chat message from that agent;
        a brief or message between agents reads quietly as "A → B"; a status
        (waiting, stopped) is a single dim line. Very long ones start folded.
        """
        from novacode_cli.agents.profiles import AGENT_COLORS

        def name(agent: str) -> Text:
            colour = AGENT_COLORS.get(agent.lower()) or self._palette.accent
            return Text(agent.title(), style=f"bold {colour}")

        body = note.text.strip()
        # Kept for resume: the agents' own history does not hold the team's chat.
        self._journal(
            {"k": "team", "from": note.sender, "to": note.to, "kind": note.kind, "text": body}
        )
        if note.kind == "status":
            # "Serena · Stopped (failed): ..." / "Nova · Waiting for Nora." — one quiet line.
            await self._mount(Static(Text.assemble(name(note.sender), (f"  ·  {body}", "dim"))))
            self._scroll_end()
            return
        if note.kind in {"speech", "report"}:
            # A teammate speaking for itself: a chat message under its own name.
            label = name(note.sender)
        else:
            label = Text.assemble(name(note.sender), ("  →  ", "dim"), name(note.to))
        long = body.count("\n") >= _TEAM_NOTE_FOLD_LINES
        row = ChatMessage(label, "team" if note.kind == "message" else "nova", collapsible=long)
        await self._mount(row)
        row.update_body(Markdown(body))
        if long:
            row.set_collapsed(collapsed=True)
        self._scroll_end()

    async def _show_inline_subagent(self, task: ev.SubagentTask) -> None:
        widget = self._inline_subagents.get(task.task_id)
        if widget is None:
            widget = (
                Static(classes="subagent-inline", markup=False)
                if task.phase_kind == "team"
                else SubagentStatus(task.task_id)
            )
            self._inline_subagents[task.task_id] = widget
            # Like _log, a status line must not hold up the agent stream while
            # Textual drains mount/layout callbacks.
            self._close_tool_group()
            self._transcript().mount(widget)
            self._schedule_prune()
            self._scroll_end(force=False)
        _paint(widget, self._inline_subagent_text(task))
        if task.status == "running":
            self._subagent_widgets.setdefault(
                task.task_id,
                (
                    widget,
                    widget,
                    task.subagent_type or "subagent",
                    task.started_at or time.time(),
                ),
            )
        else:
            self._subagent_widgets.pop(task.task_id, None)

    async def _handle_subagent(self, e: ev.SubagentActivity) -> None:
        """Local delegates get a compact row linking to their activity preview."""
        if e.kind not in {"dispatched", "completed"}:
            return
        cid = e.call_id or ""
        if not cid:
            cid = next(
                (
                    key
                    for key, entry in self._subagent_widgets.items()
                    if entry[2] == e.subagent_type
                ),
                "",
            )
        if not cid:
            return
        # Detailed SubagentTask events update the same line immediately after
        # these legacy activity events. Never mount a second copy of a dispatch.
        if e.kind == "dispatched" and cid in self._inline_subagents:
            return
        entry = self._subagent_widgets.get(cid)
        await self._show_inline_subagent(
            ev.SubagentTask(
                task_id=cid,
                subagent_type=e.subagent_type or "subagent",
                status="running" if e.kind == "dispatched" else "done",
                phase_kind="direct",
                label=(e.detail or "") if e.kind == "dispatched" else "",
                started_at=entry[3] if entry else time.time(),
                duration_ms=(
                    int((time.time() - entry[3]) * 1000)
                    if entry and e.kind == "completed"
                    else None
                ),
            )
        )

    async def _remove_reasoning(self) -> None:
        """Finalize reasoning: collapse and retitle with elapsed time."""
        if self._reason_msg is not None:
            try:
                self._reason_msg.update_body(Text(self._reasoning_buf, style="dim italic"))
                elapsed = 0.0
                if self._reasoning_started_at is not None:
                    elapsed = time.monotonic() - self._reasoning_started_at
                self._reason_msg.update_header(
                    Text(f"Thought - {elapsed:.1f}s", style="dim italic")
                )
                self._reason_msg.set_collapsed(collapsed=True)
            except Exception:  # noqa: BLE001 — finalizing must never break the turn
                pass
            self._reason_msg = None
        self._reasoning_buf = ""
        self._reasoning_started_at = None

    #: Cached right-docked status counts (see _refresh_status). Class-level so a
    #: read before the first tail rebuild yields an empty Text, not AttributeError.
    _status_right: Text | None = None
    _status_timer: Timer | None = None

    def _set_status(self, activity: str) -> None:
        self._activity = activity
        self._refresh_status()
        self._schedule_status_tick()

    def _schedule_status_tick(self) -> None:
        """Use the chosen animation rate while busy, 2 Hz otherwise."""
        if self._status_timer is not None:
            self._status_timer.stop()
        if not self.is_mounted:
            self._status_timer = None
            return
        if self._home_style != "signal" and self._home_scene_can_animate():
            delay = 1 / min(HOME_SCENE_FPS, self._animation_fps)
        elif self._turn_active:
            delay = 0.2 if self._low_resource_mode else 1 / self._animation_fps
        else:
            delay = 0.5
        self._status_timer = self.set_timer(delay, self._status_tick)

    def _status_tick(self) -> None:
        """Poll background state and schedule the next adaptive refresh."""
        from novacode_cli.tui.windows_input import restore_input_mode

        restore_input_mode(getattr(self, "_driver", None))
        self._tick()
        self._schedule_status_tick()

    def _event_color(self, name: str) -> str:
        """Map a Nova event's semantic colour name to the active theme's palette.

        The learning feature emits events with an ANSI colour name (``"cyan"``,
        ``"green"``, …). Those resolve against the *terminal's* 16-colour palette,
        not the Textual theme, so a ``/theme`` switch left every learning notice
        the same colour while the CSS border around it recoloured. Mapping the
        name here — the one place that has a theme — keeps the two in step.

        Args:
            name: The event's colour name, or any unrecognised string.

        Returns:
            A palette colour, falling back to the theme's accent.
        """
        pal = self._palette
        return {
            "cyan": pal.accent,
            "green": pal.success,
            "yellow": pal.warning,
            "red": pal.error,
            "magenta": pal.agent_label,
            "dim": pal.dim,
        }.get(name, pal.accent)

    def _set_nova_indicator(
        self, text: str, *, style: str = "dim", auto_clear: float | None = None
    ) -> None:
        """Show the Nova learning status (review cycle) inline in the status line.

        The status renders beside the context % (see :meth:`_refresh_status`) so
        it never overlaps the input box. Empty ``text`` clears it.

        Args:
            text: Message to display. Empty string clears the status.
            style: Rich style for the text.
            auto_clear: If set, clear the status after this many seconds.
        """
        # Cancel any pending auto-clear so a new message isn't wiped early.
        if self._nova_indicator_timer is not None:
            try:
                self._nova_indicator_timer.stop()
            except Exception:  # noqa: BLE001
                pass
            self._nova_indicator_timer = None

        self._nova_status = text or None
        self._nova_status_style = style
        self._refresh_status()

        if text and auto_clear is not None:
            self._nova_indicator_timer = self.set_timer(
                auto_clear, lambda: self._set_nova_indicator("")
            )

    def _start_compaction_indicator(self) -> None:
        """Animate context compaction as a row in the chat, where it happens.

        The row stays where it was mounted, between the steps before and after
        the summary, and :meth:`_stop_compaction_indicator` turns it into the
        outcome. The summary's own text is never shown.
        """
        frames = ("◐", "◓", "◑", "◒")
        self._compaction_indicator_frame = 0
        row = getattr(self, "_compaction_row", None)
        if row is None or not row.is_mounted:
            self._close_tool_group()  # keep transcript order, as other events do
            row = Static(Text(""), classes="nova-event nova-compaction")
            self._transcript().mount(row)
            self._compaction_row = row
            self._scroll_end()

        def animate() -> None:
            frame = frames[self._compaction_indicator_frame % len(frames)]
            self._compaction_indicator_frame += 1
            with contextlib.suppress(Exception):  # the row may be pruned mid-animation
                # _paint skips identical content and only re-lays-out when the
                # spinner's (unchanged) size changes — never every 0.16s tick.
                _paint(row, Text(f"{frame} Compacting context…", style=themed("dim primary")))

        animate()
        timer = getattr(self, "_compaction_indicator_timer", None)
        if timer is not None:
            timer.stop()
        self._compaction_indicator_timer = self.set_interval(0.16, animate)

    def _stop_compaction_indicator(self, message: str = "", *, ok: bool = True) -> None:
        """Stop the animation; the chat row shows ``message``, or goes if there is none.

        No message means the turn ended (cancelled, errored) before compaction
        said how it went, so a spinner left behind would claim it still runs.
        """
        timer = getattr(self, "_compaction_indicator_timer", None)
        if timer is not None:
            timer.stop()
            self._compaction_indicator_timer = None
        row = getattr(self, "_compaction_row", None)
        self._compaction_row = None
        if row is not None:
            with contextlib.suppress(Exception):
                if message:
                    row.update(Text(f"⟳ {message}", style=themed("success") if ok else themed("warning")))
                else:
                    row.remove()
        if getattr(self, "_nova_status", None) and "Context is compacting" in self._nova_status:
            self._set_nova_indicator("")

    def _ctx_gauge(self, percent: float, pal: FooterPalette | None = None, width: int = 12) -> Text:
        """A two-tone fill meter for *percent* across *width* cells.

        Returns a :class:`rich.text.Text` rather than a bare string because the
        filled cells and the empty track MUST be styled differently. The old
        version returned one string that the caller painted in a single colour,
        so at 6% the roughly ten empty cells were as bright as the filled one
        and the bar read as full while the number beside it said 6%.

        Palette colours are taken from the active theme (see
        :mod:`novacode_cli.tui.palette`) so the meter recolours with ``/theme``.

        Args:
            percent: Context-window fill, 0-100.
            pal: A :class:`~novacode_cli.tui.palette.FooterPalette`, or None to
                resolve the active theme's palette.
            width: Number of cells in the track.

        Returns:
            The meter as a styled ``Text``.
        """
        if pal is None:
            pal = self._palette
        percent = max(0.0, min(100.0, percent))
        color = (
            pal.error
            if percent >= _PCT_CRITICAL
            else (pal.warning if percent >= _PCT_WARN else pal.success)
        )
        # One even-weight line: the fill in the meter colour over the same glyph
        # in a faint track, with a half cell for the remainder. Lighter than the
        # old block bar in brackets, and it reads as a gauge at any fill.
        filled = percent / 100.0 * width
        full = int(filled)
        half = filled - full >= 0.5  # noqa: PLR2004
        t = Text()
        if full == 0 and not half:
            t.append("╸", style=color)  # never an empty-looking track
            full, half = 0, True
        else:
            t.append("━" * full, style=color)
            if half and full < width:
                t.append("╸", style=color)
        used = full + (1 if half else 0)
        if used < width:
            t.append("━" * (width - used), style=pal.faint)
        return t

    def _refresh_status(self) -> None:
        pal = self._palette
        line = Text()
        compact_ui = self._home_style in CONVERSATION_STYLES

        # Activity segment — animated spinner + elapsed while live, else a ● dot.
        # Rebuilt every animation frame; the heavier state below is cached.
        if "activity" not in self._statusline_fields:
            pass
        elif compact_ui:
            prefix = f"{motion.spinner(self._spinner_frame)} " if self._turn_active else ""
            elapsed = f" · {time.monotonic() - self._turn_start:0.1f}s" if self._turn_active else ""
            line.append(
                f"{prefix}{str(self._activity).lower()}{elapsed}", style=pal.activity or pal.muted
            )
        elif self._turn_active:
            elapsed = time.monotonic() - self._turn_start
            # A single-glyph spinner (so the label never jitters) plus a light
            # band sweeping across the words. The motion says "working" without
            # moving the text, which is the difference between polish and noise.
            line.append(
                f"{motion.spinner(self._spinner_frame)} ",
                style=f"bold {pal.activity or pal.accent}",
            )
            line.append_text(
                motion.shimmer(
                    str(self._activity).upper(),
                    self._spinner_frame,
                    pal,
                    base=pal.activity,
                )
            )
            line.append(f"  {elapsed:0.1f}s", style=pal.muted)
        else:
            # A soft pill: the state reads at a glance without shouting.
            tint = _mix(pal.success, pal.surface, 0.82)
            line.append(" ● ", style=f"bold {pal.success} on {tint}")
            line.append(f"{str(self._activity).upper()} ", style=f"bold {pal.success} on {tint}")

        # Heavy tail (ctx gauge, bridge, notifs) and the right-aligned counts
        # change slowly. Rebuild them at most ~4x/sec so the per-frame spinner
        # update stays cheap; _tick drops the cache to None when a notif/bridge
        # change must show at once.
        now = time.monotonic()
        ttl = 0.25  # rebuild the heavy tail at most ~4x/sec
        last = getattr(self, "_status_tail_ts", 0.0)
        if getattr(self, "_status_tail", None) is None or now - last > ttl:
            self._status_tail, self._status_right = self._build_status_tail()
            self._status_tail_ts = now
        if self._status_tail is not None:
            line.append_text(self._status_tail)

        # layout=False: this bar is `width: 1fr; height: 1`, so no content can
        # change its size. Static.update() defaults to layout=True, and a layout
        # pass re-arranges the WHOLE screen — this call runs up to 60x/sec while a
        # turn is live, so the default cost two full reflows per frame (the
        # freeze log: 1,000 of 1,822 frozen seconds were this reflow).
        try:
            self._w("#prompt-hint-bar", Static).update(line, layout=False)
        except NoMatches:
            pass
        # The counts live in their own right-docked widget. A Rich Text cannot
        # right-align itself, but a Horizontal with a `1fr` left cell and an
        # `auto` right cell does — so the counts sit flush against the edge
        # instead of trailing the status text wherever it happens to end.
        right = self._status_right
        if self._narrow or self._compact:
            right = Text()
        right = right if right is not None else Text()
        # `width: auto`, so a layout IS needed — but only when the width actually
        # changes, and nothing at all when the text is identical (it is rebuilt
        # ~4x/sec and usually comes out the same).
        try:
            _paint(self._w("#status-counts", Static), right)
        except NoMatches:
            pass

    def _build_status_tail(self, fields: Collection[str] | None = None) -> tuple[Text, Text]:
        """Slow-changing status segments, cached on a short TTL by _refresh_status.

        Returns ``(left, right)``: the left segment follows the activity text and
        the right one is right-docked by the status row's layout. Split out so
        the 20fps spinner refresh doesn't rebuild the ctx gauge, bridge scan,
        notification counts, and skill/file counts every frame.
        """
        pal = self._palette
        selected = set(self._statusline_fields if fields is None else fields)
        line = Text()
        right = Text()
        compact_ui = self._home_style in CONVERSATION_STYLES

        def _divider() -> None:
            if line or "activity" in selected:
                line.append("  ·  " if compact_ui else "   │   ", style=pal.rail)

        for key, value in self._statusline_values(selected).items():
            if key in selected and value:
                _divider()
                line.append(value, style=pal.muted)

        # Context segment — a filling gauge that recolors green→amber→red.
        if "context" in selected and self.token_tracker is not None:
            try:
                bd = self.token_tracker.get_breakdown()
            except Exception:  # noqa: BLE001
                bd = None
            if bd is not None:
                p = bd.usage_percentage
                ctx_color = _pct_color(p, pal.success, pal)
                _divider()
                if compact_ui:
                    line.append(f"ctx {p:.0f}%", style=_pct_color(p, pal.muted, pal))
                else:
                    line.append("CTX ", style=pal.dim)
                    line.append_text(self._ctx_gauge(p, pal))
                    line.append(f"  {p:.0f}%", style=f"bold {ctx_color}")

        if "cache" in selected and self.token_tracker is not None:
            cache_summary_fn = getattr(self.token_tracker, "cache_summary", None)
            cache_summary = (
                cache_summary_fn(compact=self._narrow or self._compact)
                if callable(cache_summary_fn)
                else None
            )
            if cache_summary:
                _divider()
                hit_rate = getattr(self.token_tracker, "cache_hit_percentage", None)
                cache_color = pal.muted if compact_ui else (pal.success if hit_rate else pal.dim)
                cache_style = cache_color if compact_ui else f"bold {cache_color}"
                line.append(cache_summary, style=cache_style)

        # Nova learning status (review cycle).
        if "learning" in selected and self._nova_status:
            _divider()
            line.append("◆ ", style=pal.accent)
            line.append(self._nova_status, style=self._nova_status_style)

        # Remote bridge indicator — platform abbreviations when a bridge is live.
        try:
            mgr = getattr(self.session_state, "_remote_bridge_manager", None)
            if "bridges" in selected and mgr is not None:
                _active = [
                    b for b in mgr.active_bridges if b.get("status") in ("running", "connecting...")
                ]
                if _active:
                    _divider()
                    line.append("↗ ", style=f"bold {pal.accent}")
                    _labels = []
                    for _b in _active:
                        _plat = str(_b.get("platform", "")).lower()
                        _label = "TG" if _plat == "telegram" else _plat[:3].upper()
                        _status = _b.get("status", "")
                        _style = pal.dim if _status == "connecting..." else f"bold {pal.primary}"
                        _labels.append((_label, _style))
                    for _i, (_lbl, _sty) in enumerate(_labels):
                        if _i:
                            line.append(" · ", style=pal.rail)
                        line.append(_lbl, style=_sty)
        except Exception:  # noqa: BLE001
            pass

        notif = self._unread_count()
        if "notifications" in selected and notif:
            _divider()
            line.append("◆ ", style=f"bold {pal.warning}")
            line.append(str(notif), style=f"bold {pal.warning}")

        pending = self._pending_approval_count()
        if "notifications" in selected and pending:
            _divider()
            line.append("◇ ", style=f"bold {pal.warning}")
            line.append(str(pending), style=f"bold {pal.warning}")

        # Right-docked counts. Skills shows the *enabled* set so it reflects
        # /skills toggles, not the full installed list. Dropped on narrow
        # terminals where there is no room for them.
        skill_count = (
            self._cached_enabled_skill_count()
            if "skills" in selected and not (self._narrow or self._compact)
            else 0
        )
        file_count = (
            self._cached_agent_md_count()
            if "files" in selected and not (self._narrow or self._compact)
            else 0
        )

        if file_count:
            right.append(
                f"{file_count} NOVA.md file{'s' if file_count != 1 else ''}", style=pal.muted
            )
        if skill_count:
            if file_count:
                right.append("  ·  ", style=pal.rail)
            right.append("✦ ", style=pal.accent)
            right.append(f"{skill_count} skill{'s' if skill_count != 1 else ''}", style=pal.muted)

        return line, right

    def _unread_count(self) -> int:
        """Unread notification count (0 on any error)."""
        try:
            return self.session_state.unread_notification_count()
        except Exception:  # noqa: BLE001
            return 0

    def _pending_approval_count(self) -> int:
        """Pending approval count (0 on any error)."""
        try:
            return self.session_state.pending_approval_count()
        except Exception:  # noqa: BLE001
            return 0

    def _refresh_hint_bar(self) -> None:
        """Populate the hint bar above the input (delegates to _refresh_status)."""
        self._refresh_status()

    def _refresh_info_bar(self) -> None:
        """Refresh the info-bar columns below the input.

        Workspace / sandbox / model / quota update synchronously; the git branch
        is read off-thread (``_refresh_branch_worker``) so a slow repo can't stall
        the UI. Safe to call repeatedly — used at mount and on a refresh timer, so
        a model switch, branch change, or sandbox change shows up live.

        Colours come from the active theme's palette so ``/theme`` recolours the
        footer like every other surface (these were hardcoded tokyo-night hexes,
        which stayed neon under any other theme).
        """
        from novacode_cli.config.config import settings

        pal = self._palette
        self._set_info(
            "#info-workspace", Text(str(settings.get_workspace_root()), style=f"bold {pal.text}")
        )

        sandbox_type = getattr(self.session_state, "_sandbox_type", None)
        if sandbox_type:
            sandbox_text = Text(str(sandbox_type), style=f"bold {pal.warning}")
        else:
            sandbox_text = Text("no sandbox", style=pal.warning)
        self._set_info("#info-sandbox", sandbox_text)

        router_enabled = bool(getattr(self, "_router_mode_enabled", False))
        label, model = _router_model_display(
            router_enabled, self.model_name, getattr(self, "_routed_model_name", None)
        )
        label_color = pal.accent if router_enabled else pal.muted
        self._set_info("#info-model-label", Text(label, style=f"bold {label_color}"))
        self._set_info("#info-model", Text(model, style=f"bold {pal.primary}"))
        self._refresh_quota()
        # The artifacts cell is otherwise only repainted by its registry observer,
        # so a /theme switch left it carrying the previous theme's colour while
        # every cell beside it recoloured.
        self._refresh_artifacts_component()
        self._refresh_branch_worker()
        self._refresh_composer_info()
        self._refresh_composer_modes()

    def _composer_strip_visible(self) -> bool:
        """The compact strip replaces the info-bar columns in live chat only."""
        if self._home_style not in CONVERSATION_STYLES:
            return False
        try:
            if self.screen.has_class("tiny") or self.screen.has_class("short"):
                return False
        except Exception:  # noqa: BLE001 — no active screen yet during mount
            return False
        return True

    def _model_accepts_effort(self) -> bool:
        """Whether the current provider/model consumes the configured effort.

        Cached per (provider, model): the footer refreshes often and the
        predicate walks the construction branches each time otherwise.
        """
        provider = getattr(self, "_model_provider", None)
        model = self.model_name or ""
        key = (provider, model)
        cache = getattr(self, "_effort_accepts_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1]
        try:
            from novacode_cli.config.model_create import model_accepts_effort

            accepted = model_accepts_effort(provider, model)
        except Exception:  # noqa: BLE001 — the footer must never crash on this
            accepted = False
        self._effort_accepts_cache = (key, accepted)
        return accepted

    def _refresh_composer_info(self) -> None:
        """Line 1 of the composer footer: model · context · cwd · branch · version."""
        from novacode_cli._version import __version__
        from novacode_cli.agents.profiles import profile_identity
        from novacode_cli.config.config import settings

        pal = self._palette
        profile = getattr(self.session_state, "agent_profile", None) or "nova"
        name, color = profile_identity(profile)
        with contextlib.suppress(NoMatches):
            self._w("#agent-toggle", Button).label = Text(
                f"{name} ▾", style=f"bold {color or pal.accent}"
            )
        visible = self._composer_strip_visible()
        with contextlib.suppress(NoMatches):
            self._w("#info-bar", Horizontal).display = not visible
        with contextlib.suppress(NoMatches):
            self._w("#composer-info", Static).display = visible
        if not visible:
            return
        router_enabled = bool(getattr(self, "_router_mode_enabled", False))
        _label, model = _router_model_display(
            router_enabled, self.model_name, getattr(self, "_routed_model_name", None)
        )
        effort = getattr(self, "_reasoning_effort", None)
        # Only advertise effort when the built model actually consumes it —
        # several providers silently drop the field (model_accepts_effort).
        if (
            effort in ("off", "low", "medium", "high", "xhigh", "max")
            and self._model_accepts_effort()
        ):
            head = f"{model} with {effort}"
        else:
            head = model
        window = used = 0
        with contextlib.suppress(Exception):
            breakdown = self.token_tracker.get_breakdown()
            window = int(getattr(breakdown, "context_window_size", 0) or 0)
            used = int(getattr(breakdown, "total_tokens", 0) or 0)
        ctx = subagent_tasks.format_context(used, window)
        pane = getattr(self, "_active_pane", None)
        session_label = getattr(pane, "title", None) or self.assistant_id or "Nova"
        workspace = Path(str(settings.get_workspace_root()))
        try:
            display_cwd = str(workspace.relative_to(Path.cwd()))
        except ValueError:
            display_cwd = str(workspace)
        if len(display_cwd) > 60:
            display_cwd = "…" + display_cwd[-59:]
        line = " · ".join(
            [
                head,
                ctx,
                display_cwd,
                f"branch: {self._status_branch or '—'}",
                str(session_label),
                f"v{__version__}",
            ]
        )
        with contextlib.suppress(NoMatches):
            _paint(self._w("#composer-info", Static), Text(line, style=pal.muted))

    def _refresh_composer_modes(self) -> None:
        """Line 2 of the composer footer: permission mode + shortcut hints."""
        pal = self._palette
        visible = self._composer_strip_visible()
        with contextlib.suppress(NoMatches):
            self._w("#composer-modes", Static).display = visible
        if not visible:
            return
        if getattr(self.session_state, "plan_mode_enabled", False):
            mode = Text("plan mode", style=f"bold {pal.warning}")
        elif getattr(self.session_state, "auto_approve", False):
            mode = Text("✗ accept edits on", style=f"bold {pal.success}")
        else:
            mode = Text("⏵ accept edits off", style=pal.muted)
        line = Text.assemble(mode, Text(" (shift+tab) · ? for shortcuts", style=pal.muted))
        if getattr(self.session_state, "serena_mode_enabled", False):
            line.append(" · serena: mcp only", style=f"bold {pal.success}")
        if self.tasks_bar_active():
            line.append(" · ↓ tasks", style=pal.dim)
        if getattr(self, "_caveman_enabled", False):
            line.append(" · lite: on", style=pal.muted)
        with contextlib.suppress(NoMatches):
            _paint(self._w("#composer-modes", Static), line)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Leave shift+tab to a focused terminal, whose hint says it returns to chat.

        The edit-mode binding has priority, so it would otherwise take the key
        first and turn on accept edits without the user asking for it.
        """
        if action == "cycle_edit_mode":
            from novacode_cli.tui.terminal_view import InlineTerminal

            return not isinstance(self.focused, InlineTerminal)
        return super().check_action(action, parameters)

    async def action_cycle_edit_mode(self) -> None:
        """shift+tab: normal → accept edits → plan mode → normal.

        The same three states the composer's mode line shows, cycled without
        touching the draft. Plan mode goes through the shared /plan handler so
        the plan agent and badge follow exactly the button's path.
        """
        state = self.session_state
        prompt = self._w("#prompt", PromptInput)
        active = getattr(self, "_active_pane", None)
        child = active if active is not None and active.kind == "child" else None

        def repaint() -> None:
            self._status_tail = None
            self._refresh_status()
            self._update_mode_badge(prompt.text)
            self._refresh_composer_modes()

        if getattr(state, "plan_mode_enabled", False):
            await self._run_plan("/plan off")
        elif getattr(state, "auto_approve", False):
            await self._apply_auto_approve(state, False, pane=child)
            if getattr(self, "_freehand_enabled", False):  # plan mode is off-limits
                repaint()
                return
            state.plan_mode_enabled = True
            await self._run_plan("/plan")
        else:
            if not await self._apply_auto_approve(state, True, pane=child):
                self.notify("Could not reach this session's worker.", severity="warning")
                return
            repaint()
            self.notify("Accept edits on", timeout=2)
            return
        prompt.focus()
        repaint()

    def _set_info(self, selector: str, renderable: Text) -> None:
        """Update an info-bar Static, ignoring it if not mounted yet."""
        if selector == "#info-branch":
            self._status_branch = renderable.plain
            self._status_tail = None
        if self._home_style in CONVERSATION_STYLES and selector in {
            "#info-workspace",
            "#info-model",
            "#info-branch",
        }:
            renderable = Text(renderable.plain, style=self._palette.muted)
        try:
            _paint(self._w(selector, Static), renderable)
        except NoMatches:
            pass

    @work(thread=True, exclusive=True, group="infobar")
    def _refresh_branch_worker(self) -> None:
        """Read the current git branch off the event loop and update the info bar."""
        import subprocess
        from novacode_cli.config.config import settings

        branch = "—"
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=3,
                cwd=str(settings.get_workspace_root()),
            )
            if result.returncode == 0:
                branch = result.stdout.strip() or "—"
        except Exception:  # noqa: BLE001
            branch = "—"
        pal = self._palette
        self.call_from_thread(
            self._set_info, "#info-branch", Text(branch, style=f"bold {pal.accent}")
        )
        self.call_from_thread(
            self._set_info, "#home-branch", Text(branch, style=f"bold {pal.accent}")
        )
        self.call_from_thread(self._refresh_composer_info)

    @staticmethod
    def _fmt_tokens(n: int) -> str:
        """Compact token count: 950 → '950', 12_300 → '12k', 1_240_000 → '1.2M'."""
        if n >= 1_000_000:
            return f"{n / 1_000_000:.1f}M"
        if n >= 1_000:
            return f"{n / 1_000:.0f}k"
        return str(n)

    def _refresh_usage_metrics(self) -> None:
        """Paint both context indicators from the same new usage reading."""
        self._status_tail = None
        self._refresh_status()
        self._refresh_quota()

    def _refresh_quota(self) -> None:
        """Context + session-usage refresh (called from _tick during active turns).

        Shows two numbers, because they answer different questions and move
        independently:

        * **ctx** — how full the context window is right now. Bounded, and it
          DROPS when /compact summarizes the conversation.
        * **used** — cumulative input+output over every turn. Monotonic: it
          tracks total spend, so /compact deliberately leaves it alone (see
          ``TokenTracker.reset``).

        Showing only the cumulative number made /compact look like a no-op, so
        both are rendered side by side.

        The cumulative figure is a COUNT, not a percentage. It used to render as
        ``{pct}% of {budget} budget`` against ``TokenTracker.session_token_budget``
        — a hardcoded 1M that nothing reads, enforces, or lets the user configure.
        Because the count is monotonic, that meter was guaranteed to read past
        100% in any long session (observed at 1087%) and then sat in the error
        colour for the rest of the run, which is a meter reporting its own
        brokenness rather than a limit. A count has no ceiling to exceed.
        """
        parts: list[tuple[str, str]] = []
        pal = self._palette
        compact_ui = self._home_style in CONVERSATION_STYLES

        # Context-window fill (bounded; drops on compaction).
        try:
            bd = self.token_tracker.get_breakdown() if self.token_tracker else None
        except Exception:  # noqa: BLE001 — a display read must never break the bar
            bd = None
        if bd is not None and getattr(bd, "context_window_size", 0):
            ctx_pct = bd.usage_percentage
            color = _pct_color(ctx_pct, pal.muted if compact_ui else pal.success, pal)
            parts.append((f"ctx {ctx_pct:.0f}%", color if compact_ui else f"bold {color}"))

        # Cumulative session usage (monotonic; survives compaction). Rendered as
        # a count, not a percentage of a budget — see the docstring.
        tot = getattr(self.token_tracker, "session_total_tokens", 0)
        if tot:
            usage_style = pal.muted if compact_ui else f"bold {pal.primary}"
            parts.append((f"{self._fmt_tokens(tot)} used", usage_style))

        if not parts:
            usage_text = Text("—", style=pal.dim)
        else:
            usage_text = Text()
            for i, (label, style) in enumerate(parts):
                if i:
                    usage_text.append(" · ", style="dim")
                usage_text.append(label, style=style)
        try:
            _paint(self._w("#info-quota", Static), usage_text)
        except NoMatches:
            pass

    def _tick(self) -> None:
        self._paint_avatar()
        self._paint_home_scene()
        refresh = False
        tail_dirty = False
        if self._turn_active:
            # Wall time keeps motion speed stable when the frame-rate setting
            # changes, and skips missed frames rather than trying to catch up.
            self._spinner_frame = int(time.monotonic() * motion.CLOCK_FPS)
            refresh = True
            # A tool group with a live tool also animates, so re-title it every
            # tick. This is one attribute assignment on one widget (cheap); it
            # matters because a title painted only on tool events would freeze
            # mid-sweep for the whole duration of a slow tool.
            if self._tool_group is not None and self._tool_group_running:
                try:
                    _retitle(
                        self._tool_group,
                        motion.tool_group_title(
                            len(self._tool_group_entries),
                            self._tool_group_running,
                            self._spinner_frame,
                            self._palette,
                        ),
                    )
                except Exception:  # noqa: BLE001 — a title must never break a turn
                    pass
        # Animation FPS must not multiply background-state polling work.
        now = time.monotonic()
        if now - getattr(self, "_last_background_poll", 0.0) < 0.25:
            if refresh:
                self._refresh_status()
            return
        self._last_background_poll = now
        # Surface notifications raised by background tasks within ~250ms.
        cur = self._unread_count()
        if cur != self._last_notif_count:
            self._last_notif_count = cur
            refresh = True
            tail_dirty = True
        # Remote bridge liveness — refresh when the active bridge count changes
        # (bridge connects, disconnects, or watchdog restarts it).
        try:
            _mgr = getattr(self.session_state, "_remote_bridge_manager", None)
            _bridge_count = (
                len(
                    [
                        b
                        for b in _mgr.active_bridges
                        if b.get("status") in ("running", "connecting...")
                    ]
                )
                if _mgr is not None
                else 0
            )
        except Exception:  # noqa: BLE001
            _bridge_count = 0
        if _bridge_count != getattr(self, "_last_bridge_count", -1):
            self._last_bridge_count = _bridge_count
            refresh = True
            tail_dirty = True
        # A notif/bridge change must show at once — drop the throttled tail cache
        # so _refresh_status rebuilds it this frame instead of up to 0.25s later.
        if tail_dirty:
            self._status_tail = None
        if refresh:
            self._refresh_status()

    # -- input ----------------------------------------------------------------
    def _update_mode_badge(self, input_value: str = "") -> None:
        """Show a mode badge and restyle/animate the input for plan/bash modes.

        Bash takes visual precedence over plan when both apply (you can be in
        plan mode and still type a ``!command``). Styling is driven by CSS
        classes (``bash-mode`` / ``plan-mode``) plus a per-mode pulse so each
        mode has a distinct look *and* a distinct animation.
        """
        self._refresh_oracle()
        self._refresh_composer_modes()
        plan = getattr(self.session_state, "plan_mode_enabled", False)
        browser = getattr(self.session_state, "browser_mode_enabled", False)
        serena = getattr(self.session_state, "serena_mode_enabled", False)
        bash = input_value.startswith("!") and not browser and not serena
        goal = (
            getattr(self.session_state, "active_goal", None)
            if getattr(self.session_state, "goal_status", "active") == "active"
            else None
        )
        prime = ""
        try:
            self._w("#prime-panel", PrimePanel).update_report(self.session_state)
        except NoMatches:
            pass
        if getattr(self.session_state, "prime_enabled", False):
            report = getattr(self.session_state, "prime_report", None) or {}
            prime = f" · PRIME {report.get('stage', report.get('phase', 'define')).title()}"
        # Skip the badge/class/pulse work entirely when the mode is unchanged —
        # this runs on every keystroke, so the common case (mode didn't change)
        # must be a cheap no-op.
        auto = bool(getattr(self.session_state, "auto_approve", False))
        handoff = getattr(self.session_state, "handoff_enabled", False) is True
        handoff_toggle = self._w("#passing-toggle", Button)
        handoff_toggle.label = "Passing"
        handoff_toggle.set_class(handoff, "enabled")
        pane = getattr(self, "_active_pane", None)
        handoff_toggle.disabled = (pane is not None and pane.kind == "child") or getattr(
            self, "_freehand_enabled", False
        )
        if self._last_mode_state == (plan, bash, bool(goal), auto, prime, handoff, browser, serena):
            return
        self._last_mode_state = (plan, bash, bool(goal), auto, prime, handoff, browser, serena)
        try:
            badge = self._w("#mode-badge", Static)
            prompt = self._w("#prompt", PromptInput)
        except NoMatches:
            return

        prompt.screen.set_class(bool(prime), "prime-mode")
        prompt.screen.set_class(bool(plan), "planning-mode")
        prompt.screen.set_class(bool(browser), "browsing-mode")
        prompt.screen.set_class(bool(serena), "serena-mode")
        toggle = self._w("#prime-toggle", Button)
        toggle.label = "Prime"
        toggle.set_class(bool(prime), "enabled")
        plan_toggle = self._w("#plan-toggle", Button)
        plan_toggle.set_class(bool(plan), "enabled")
        prime_composer = bool(prime) and not (plan or browser or bash or auto)
        prompt.set_class(prime_composer, "prime-composer")

        pal = self._palette
        if serena:
            _paint(
                badge,
                Text(
                    "  SERENA MODE — MCP-only semantic toolset · Serena workflow",
                    style=f"bold {pal.success}",
                ),
            )
            badge.display = True
        elif browser:
            _paint(
                badge,
                Text(
                    "  BROWSER MODE — trusted browsers · web research · shared conversation",
                    style=f"bold {pal.accent}",
                ),
            )
            badge.display = True
        elif plan and bash:
            t = Text()
            t.append("  ‖ PLAN  ", style=f"bold {pal.primary}")
            t.append("$ BASH — ! chat · !! terminal", style=f"bold {pal.accent}")
            t.append(prime, style=f"bold {pal.accent}")
            _paint(badge, t)
            badge.display = True
        elif plan:
            _paint(
                badge,
                Text("  ‖ PLAN MODE — proposing, not editing" + prime, style=f"bold {pal.primary}"),
            )
            badge.display = True
        elif bash:
            _paint(
                badge,
                Text("  $ BASH — ! chat · !! terminal" + prime, style=f"bold {pal.accent}"),
            )
            badge.display = True
        elif goal:
            short = goal if len(goal) <= 60 else goal[:57] + "…"
            _paint(badge, Text(f"  ◇ GOAL — {short}{prime}", style=f"bold {pal.warning}"))
            badge.display = True
        elif auto:
            _paint(
                badge,
                Text(
                    "  AUTO-APPROVE — tools run without asking" + prime,
                    style=f"bold {pal.warning}",
                ),
            )
            badge.display = True
        elif prime:
            _paint(badge, Text("  " + prime.lstrip(" ·"), style=f"bold {pal.accent}"))
            badge.display = True
        else:
            _paint(badge, "")
            badge.display = False

        # Drive the input look from CSS classes (bash wins over plan visually).
        prompt.set_class(bash, "bash-mode")
        prompt.set_class(plan and not bash, "plan-mode")
        prompt.set_class(bool(browser), "browser-mode")
        prompt.set_class(bool(serena), "serena-mode")
        prompt.set_class(not plan and not bash and not browser and not serena, "normal-mode")
        prompt.set_class(auto and not bash and not browser and not serena, "auto-approve-mode")

        # Also style the > prefix chevron and the prompt row to match.
        try:
            prefix = self.query_one("#prompt-prefix", Static)
            prefix.set_class(bash, "bash-mode")
            prefix.set_class(plan and not bash, "plan-mode")
            prefix.set_class(bool(browser), "browser-mode")
            prefix.set_class(bool(serena), "serena-mode")
            prefix.set_class(not plan and not bash and not browser and not serena, "normal-mode")
            prefix.set_class(auto and not bash and not browser and not serena, "auto-approve-mode")
            prefix.set_class(prime_composer, "prime-composer")
            _paint(prefix, "$ " if bash else "❯ ")
        except NoMatches:
            pass
        try:
            row = self.query_one("#prompt-row", Horizontal)
            row.set_class(bash, "bash-mode")
            row.set_class(plan and not bash, "plan-mode")
            row.set_class(bool(browser), "browser-mode")
            row.set_class(bool(serena), "serena-mode")
            row.set_class(not plan and not bash and not browser and not serena, "normal-mode")
            row.set_class(auto and not bash and not browser and not serena, "auto-approve-mode")
            row.set_class(prime_composer, "prime-composer")
            plan_composer = bool(plan) and not (bash or auto)
            row.set_class(plan_composer, "plan-composer")
            row.border_title = (
                "Browser Mode · Internet research"
                if browser
                else "Plan Mode · Read only"
                if plan_composer
                else "Nova Prime · Deep Work"
                if prime_composer
                else ""
            )
        except NoMatches:
            pass

        # Distinct animation per mode.
        self._set_input_pulse(
            "browser" if browser else "bash" if bash else "plan" if plan else None
        )

    def _set_input_pulse(self, mode: str | None) -> None:
        """Animate the input's tint with a per-mode pulse (no-op if unchanged).

        - bash: quick, urgent magenta pulse
        - plan: slow, calm blue "breathing"
        - None: stop and clear the tint
        """
        if mode == self._input_pulse_mode:
            return
        self._input_pulse_mode = mode

        if self._input_pulse_timer is not None:
            self._input_pulse_timer.stop()
            self._input_pulse_timer = None

        try:
            prompt = self.query_one("#prompt", PromptInput)
        except Exception:  # noqa: BLE001
            return

        if mode is None:
            # Smoothly fade the tint away.
            prompt.styles.animate("tint", value=Color(0, 0, 0, 0.0), duration=0.3)
            return

        if mode == "browser":
            glow = Color.parse(themed("success"))
            period = 1.3
            peak = 0.14
        elif mode == "bash":
            glow = Color.parse(themed("accent"))
            period = 0.55  # fast, alert
            peak = 0.22
        else:  # plan
            glow = Color.parse(themed("primary"))
            period = 1.1  # slow, calm
            peak = 0.16

        self._pulse_on = False

        def _tick() -> None:
            self._pulse_on = not self._pulse_on
            alpha = peak if self._pulse_on else 0.02
            try:
                prompt.styles.animate("tint", value=glow.with_alpha(alpha), duration=period * 0.85)
            except Exception:  # noqa: BLE001
                pass

        _tick()  # kick off immediately
        self._input_pulse_timer = self.set_interval(period, _tick)

    # -- autocomplete dropdown ------------------------------------------------
    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "prompt":
            return
        self._feed_palette(event.value, event.input.cursor_position)
        self._update_mode_badge(event.value)

    def on_text_area_changed(self, event: Any) -> None:
        """The prompt is a TextArea, which posts Changed instead of
        Input.Changed. Feed the palette/mode badge the same way."""
        area = getattr(event, "text_area", None)
        if area is None or getattr(area, "id", None) != "prompt":
            return
        text = area.text
        # Palette completion is line-oriented; give it the offset within
        # the cursor's own line so "@" detection behaves as before.
        try:
            row, col = area.cursor_location
            line = text.split("\n")[row]
        except Exception:  # noqa: BLE001
            line, col = text, len(text)
        self._feed_palette(line, col)
        self._update_mode_badge(text)
        self.call_after_refresh(self._position_palette)

    def _position_palette(self) -> None:
        """Anchor completions above the actual composer for every design."""
        with suppress(NoMatches):
            palette = self.query_one("#cmdpalette", OptionList)
            if not palette.display:
                return
            dock = self.query_one("#prompt-dock", Vertical)
            root = self._root_screen or self.screen
            bottom = 0 if root.has_class("centered-home") else self.size.height - dock.region.y
            palette.styles.margin = (0, 0, max(0, bottom), 0)

    def _feed_palette(self, line: str, col: int) -> None:
        """Run completion only when the line can have completions.

        Candidates exist only for a leading ``/`` or an ``@token`` at the
        cursor. Every other keystroke — i.e. ordinary typing — used to start a
        worker, sleep 50 ms, hop to a thread and clear an empty list anyway.
        """
        if not self._autocomplete_enabled:
            self.workers.cancel_group(self, "palette")
            self._hide_palette()
            return
        if line.startswith("/") or self._active_at_fragment(line, col) is not None:
            self._update_palette(line, col)
        else:
            self.workers.cancel_group(self, "palette")  # a stale search must not reopen it
            self._hide_palette()

    def _active_at_fragment(self, value: str, cursor: int) -> tuple[int, str] | None:
        """The ``@token`` ending at the cursor, anywhere in the line.

        Returns ``(start_index_of_@, fragment_after_@)`` or ``None``. The token
        must be at the start of the line or preceded by whitespace, so emails
        (``user@host``) and mid-word ``@`` don't trigger completion.
        """
        m = _AT_FRAGMENT_RE.search(value[: max(0, cursor)])
        if not m:
            return None
        return m.start(), m.group(1)

    def _palette_candidates(self, value: str, cursor: int | None = None) -> list[str]:
        """Completion candidates for the current input, by trigger context.

        ``@`` mentions are matched at the **cursor token anywhere** in the line;
        ``/`` commands remain line-level (they only make sense at the start).
        """
        if cursor is None:
            cursor = len(value)

        # @<agent>/<file> — completes the @token under the cursor, ANYWHERE.
        frag = self._active_at_fragment(value, cursor)
        if frag is not None:
            return self._at_candidates(frag[1])

        # Slash contexts are line-level: a space means the token is complete,
        # unless it is a command like `/ingest` or `/file` that takes arguments.
        if " " in value or not value:
            if value.startswith("/ingest "):
                prefix = value[len("/ingest ") :].strip()
                try:
                    from novacode_cli.wiki.ingest import IngestEngine
                    from pathlib import Path

                    engine = IngestEngine()
                    sources = engine.list_raw_sources()
                    matches = []
                    for s in sources:
                        if (
                            not prefix
                            or prefix.lower() in s.lower()
                            or prefix.lower() in Path(s).name.lower()
                        ):
                            matches.append(s)
                    return [f"/ingest {s}" for s in matches[:50]]
                except Exception:
                    return []
            elif value.startswith("/file "):
                prefix = value[len("/file ") :].strip()
                categories = [
                    "technologies/",
                    "frameworks/",
                    "patterns/",
                    "projects/",
                    "comparisons/",
                ]
                matches = [
                    c for c in categories if not prefix or c.lower().startswith(prefix.lower())
                ]
                return [f"/file {c}" for c in matches]
            return []
        v = value.lower()
        # Legacy /skill:<name> form — still works, kept for back-compat.
        if value.startswith("/skill:"):
            return [
                f"/skill:{n}"
                for n in self._get_skill_names()
                if f"/skill:{n}".lower().startswith(v)
            ]
        # /<command> or bare /<skill-name>. Skills are invocable directly as
        # /<name> (resolved in _run_slash via _run_skill), so surface them here
        # alongside the built-in commands; a skill sharing a command's name
        # shouldn't appear twice.
        if value.startswith("/"):
            commands = [*_TUI_SLASH_COMMANDS, *(f"/{name}" for name in self._plugin_commands)]
            cmds = [command for command in commands if command.startswith(v)]
            seen = set(cmds)
            skill_cmds = [
                f"/{n}"
                for n in self._get_skill_names()
                if f"/{n}".lower().startswith(v) and f"/{n}" not in seen
            ]
            return cmds + skill_cmds
        return []

    def _at_candidates(self, fragment: str) -> list[str]:  # noqa: PLR0912, PLR0915 - Tab/agent/file discovery with a budgeted walk.
        """Build @agent + @file completions for an ``@`` fragment (no leading @)."""
        at_prefix = f"@{fragment}".lower()
        candidates: list[str] = []
        panes = [
            pane for pane in getattr(self, "_panes", []) if pane.status not in ("crashed", "exited")
        ]
        tab_fragment = fragment.removeprefix("tab:").lstrip('"').casefold()
        for pane in panes:
            title = pane.title
            unique = sum(other.title.casefold() == title.casefold() for other in panes) == 1
            # A title that equals another pane's ID would resolve to that pane.
            safe_title = (
                unique
                and not any(other.sid == title and other.sid != pane.sid for other in panes)
                and (title.casefold() not in {"main", "root"} or pane.sid == "root")
            )
            address = title if safe_title and title.strip() else pane.sid
            if any(char.isspace() or char in ('"', "\\") for char in address):
                address = json.dumps(address, ensure_ascii=False)
            candidate = f"@tab:{address}"
            if fragment.startswith("tab:"):
                if tab_fragment in f"{pane.sid} {pane.display_name}".casefold():
                    candidates.append(candidate)
            elif candidate.casefold().startswith(at_prefix) or (
                fragment and tab_fragment in pane.display_name.casefold()
            ):
                candidates.append(candidate)
        if fragment.startswith("tab:"):
            return candidates
        # Agent completions
        for n in self._get_agent_names():
            if f"@{n}".lower().startswith(at_prefix):
                candidates.append(f"@{n}")
        # File completions — recursive match across the whole project tree
        max_results = 50
        try:
            from novacode_cli.config.config import settings

            cwd = settings.get_workspace_root()
            if "/" in fragment:
                dir_part, _, file_part = fragment.rpartition("/")
                search_dir = (cwd / dir_part).resolve()
                matches: set[str] = set()
                if search_dir.is_dir():
                    for p in search_dir.iterdir():
                        if p.name.lower().startswith(file_part.lower()):
                            tag = f"@{p.relative_to(cwd).as_posix()}"
                            if p.is_dir():
                                tag += "/"
                            if tag not in matches:
                                matches.add(tag)
                                candidates.append(tag)
                        if len(matches) >= max_results:
                            break
            else:
                # Walking per keystroke cost hundreds of ms (and an exclusive
                # worker can't stop its thread, so walks piled up and held the
                # GIL against typing): scan once, filter the listing per key.
                index = self._file_index
                if index is None or index[0] != cwd or time.monotonic() - index[1] > _FILE_INDEX_TTL:
                    files = _scan_files(cwd)
                    self._file_index = index = (cwd, time.monotonic(), files)
                prefix = fragment.lower()
                hits = (tag for name, tag in index[2] if name.startswith(prefix))
                candidates.extend(islice(hits, max_results))
        except Exception:
            pass
        return candidates

    @work(group="palette", exclusive=True)
    async def _update_palette(self, value: str, cursor: int | None = None) -> None:
        if cursor is None:
            cursor = len(value)

        # Small debounce for fast typing.
        await asyncio.sleep(0.05)

        # Run the potentially heavy candidate search (which walks the filesystem)
        # in a background thread to keep the main TUI loop responsive.
        matches = await asyncio.to_thread(self._palette_candidates, value, cursor)

        # No-op (don't show) when the only match already equals the current
        # token — the @fragment under the cursor, or the whole line for slashes.
        frag = self._active_at_fragment(value, cursor)
        current_token = f"@{frag[1]}" if frag is not None else value
        show = bool(matches) and not (
            len(matches) == 1 and matches[0].lower() == current_token.lower()
        )
        if not show:
            self._hide_palette()
            return
        # No-op when the candidate list is identical to what's already shown —
        # this runs on every keystroke, and rebuilding the OptionList (clear +
        # re-add) every time is the bulk of typing lag in completion contexts.
        if matches == self._last_palette:
            return
        self._last_palette = list(matches)
        try:
            palette = self._w("#cmdpalette", OptionList)
        except NoMatches:
            return
        palette.clear_options()
        for c in matches:
            label = Text(c)
            if c.startswith("@tab:"):
                from novacode_cli.sessions.messaging import resolve_target

                address = c[len("@tab:") :]
                name = json.loads(address) if address.startswith('"') else address
                sessions = {
                    pane.sid: pane.title
                    for pane in self._panes
                    if pane.status not in ("crashed", "exited")
                }
                with suppress(ValueError):
                    pane = self._pane_for(resolve_target(name, sessions))
                    if pane is not None:
                        label = Text(pane.display_name)
                        label.append(f"  · {pane.status}  · {c}", style="dim")
            palette.add_option(Option(label, id=c if c.startswith("@tab:") else None))
        palette.display = True
        self.call_after_refresh(self._position_palette)
        try:
            palette.highlighted = 0
        except Exception:  # noqa: BLE001
            pass

    def _hide_palette(self) -> None:
        self._last_palette = None
        try:
            palette = self._w("#cmdpalette", OptionList)
        except NoMatches:
            return
        if not palette.display and not palette.option_count:
            return  # already hidden and empty: nothing to repaint or re-lay-out
        palette.clear_options()
        palette.display = False

    def _accept_palette(self, command: str) -> None:
        inp = self.query_one("#prompt", PromptInput)
        value = inp.value
        cursor = inp.cursor_position
        frag = self._active_at_fragment(value, cursor)
        if frag is not None and command.startswith("@"):
            # Replace only the @token under the cursor, preserving the rest of
            # the line. Directories (trailing "/") get no space so the user can
            # keep typing the path; everything else gets a trailing space.
            start, _ = frag
            trailing = "" if command.endswith("/") else " "
            inp.value = value[:start] + command + trailing + value[cursor:]
            inp.cursor_position = start + len(command) + len(trailing)
        else:
            # Slash command (line-level): replace the whole line.
            inp.value = f"{command} "
            inp.cursor_position = len(inp.value)
        self._hide_palette()
        inp.focus()

    def on_key(self, event) -> None:
        # Runs on EVERY keystroke — use the cached ref and bail immediately when
        # the palette is hidden (the common case) to avoid a DOM walk per key.
        try:
            palette = self._w("#cmdpalette", OptionList)
        except NoMatches:
            return
        if not palette.display:
            return
        if event.key == "tab" and palette.highlighted is not None:
            option = palette.get_option_at_index(palette.highlighted)
            self._accept_palette(option.id or str(option.prompt))
            event.stop()
            event.prevent_default()
        elif event.key == "down":
            palette.action_cursor_down()
        elif event.key == "up":
            palette.action_cursor_up()
        elif event.key == "escape":
            self._hide_palette()
            event.stop()
            event.prevent_default()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        # Mouse-click accept from the command palette (other lists handle their own).
        if event.option_list.id == "cmdpalette":
            self._accept_palette(event.option.id or str(event.option.prompt))

    def _on_large_paste(self, placeholder: str, char_count: int) -> None:
        """Notify the transcript that a large paste was collapsed."""
        self._log(Text(f"{placeholder} ({char_count:,} chars)", style="dim"))

    def _on_clipboard_image(self, image: ImageData) -> str:
        """Register a Ctrl+V clipboard image and return its placeholder id.

        Returns ``""`` when images aren't tracked, so the widget falls back to a
        text paste instead of inserting a placeholder that resolves to nothing.

        The image joins the *conversation's* images: ``prepare_input_content``
        re-attaches every tracked image to each turn, so it stays available for
        follow-up questions until ``/clear`` (or ``/images clear``) drops it.
        """
        tracker = self.image_tracker
        if tracker is None:
            return ""
        try:
            image_id = tracker.add_image(image)
        except Exception:  # noqa: BLE001 — pasting must never break input
            logger.warning("clipboard image could not be tracked", exc_info=True)
            return ""
        try:
            size_kb = image.size_kb
        except Exception:  # noqa: BLE001
            size_kb = 0.0
        self._log(
            Text(
                f"▣  Image pasted: {image_id} ({size_kb:.1f} KB) — "
                "attached to this conversation (/images to manage)",
                style="dim",
            )
        )
        return image_id

    def on_prompt_input_submitted(self, event: Any) -> None:
        """The prompt (a TextArea) posts its own Submitted on enter."""
        self.on_input_submitted(event)

    def on_input_submitted(self, event: Input.Submitted) -> None:  # noqa: PLR0915
        # Only react to the main prompt (modals have their own inputs).
        if event.input.id != "prompt":
            return
        # If the palette is open, Enter accepts the highlighted command.
        palette = self.query_one("#cmdpalette", OptionList)
        if palette.display and palette.option_count and palette.highlighted is not None:
            opt = palette.get_option_at_index(palette.highlighted)
            self._accept_palette(opt.id or str(opt.prompt))
            return
        # The input box holds compact [paste #N +M lines] placeholders for large
        # pastes (so the box stays readable while composing). On submit we expand
        # them back to the full text, which is what both the agent receives AND
        # what the chat shows — the sent message is displayed in full.
        text = self._resolve_pastes(event.value).strip()
        # Strip deceptive/invisible Unicode (BiDi overrides, zero-width chars) a
        # paste may smuggle in — a prompt-injection vector. Warn + sanitize.
        text = self._sanitize_user_text(text)
        if not text:
            return
        self._remember_input(event.input, text)
        self._set_home_visible(visible=False)
        event.input.value = ""
        self._hide_palette()
        from novacode_cli.agents.ponytail import is_deactivation_command

        if is_deactivation_command(text, self._compression_mode):
            self.run_worker(self._set_compression_mode("off"), group="compression_mode")
            return
        # Submitting is an explicit act: resume following the tail so the user
        # always sees their own message, even if they had scrolled up to read.
        self._follow_tail = True
        if text.startswith("@"):
            from novacode_cli.sessions.messaging import MessageError

            try:
                address = self._resolve_tab_mention(text)
            except MessageError as exc:
                self._log(Text(str(exc), style=themed("warning")))
                return
            if address is not None:
                sender = getattr(getattr(self, "_active_pane", None), "sid", "root")
                self.run_worker(
                    self._send_tab_message(sender, *address), group="session_route", exclusive=False
                )
                return
        # While the agent is working, a submitted prompt steers the current run
        # (injected for its next step) instead of cancelling it or starting a new
        # turn. Esc still cancels. Empty turns route normally.
        if self._turn_active:
            from novacode_cli.tools.waiter_tools import interrupt_task_waits

            interrupt_task_waits(self.session_state.thread_id)
            # Exit is a control command, not a prompt: honour it immediately
            # rather than queueing behind a turn that may run for minutes. This
            # handler is sync, so the async quit runs as a worker. A separate
            # group stops the "turn" group's cancellation (issued inside
            # action_quit) from killing the quit itself mid-flight.
            if text.strip().lower() in _EXIT_COMMANDS:
                self.run_worker(self.action_quit(), group="quit", exclusive=True)
                return
            # A slash command or !bash isn't a message to the agent — queue it to
            # RUN as a command when the turn ends, rather than steering the agent
            # with its literal text.
            stripped = text.lstrip()
            command = stripped.split(maxsplit=1)[0].lower() if stripped else ""
            if command == "/redirect":
                # Interrupt-and-redirect must act now, not after the turn it stops.
                self.run_worker(
                    self._run_redirect(text), group="live_steer_command", exclusive=False
                )
                return
            if command == "/steer":
                # Steering is the exception: it updates the shared instruction
                # list the active agent reads before its next model call. Running
                # it now lets guidance typed during a tool call affect the model
                # immediately after that tool returns.
                self.run_worker(self._run_steer(text), group="live_steer_command", exclusive=False)
                return
            if command == "/goal":
                from novacode_cli.commands.side_commands import is_goal_control

                if is_goal_control(text):
                    # Lifecycle controls must reach the running goal before its
                    # next continuation, rather than queueing behind the run.
                    self.run_worker(self._run_goal(text), group="goal_control", exclusive=False)
                    return
            command_name = command[1:] if command.startswith("/") else ""
            command_name = _TUI_COMMAND_ALIASES.get(command_name, command_name)
            if command_name == "context" and len(stripped.split()) > 2:
                # Changing an imported-context mode updates the active graph
                # state, so defer that operation until the current turn settles.
                command_name = ""
            if command_name in _LIVE_UI_COMMANDS:
                # Independent UI and status commands stay usable while the
                # agent works; use a separate non-exclusive worker so modal
                # screens don't block or cancel the active turn.
                if command_name == "remote":
                    coroutine = self._run_remote(text)
                elif command_name == "theme":
                    coroutine = self._run_theme()
                elif command_name == "auto-approve":
                    coroutine = self._run_auto_approve(text, pane=self._active_pane)
                elif command_name == "help":
                    self._run_help()
                    return
                else:
                    coroutine = self._run_slash(text)
                self.run_worker(coroutine, group="live_ui_command", exclusive=False)
                return
            if stripped.startswith("/") or stripped.startswith("!"):
                self._deferred_commands.append(text)
                self._log(Text(f"↳ Queued command (runs after this turn): {text}", style="dim"))
            else:
                self._add_live_steer(text)
            return
        self._dispatch(text)

    def _input_history_path(self) -> Any:  # noqa: ANN401 - a Path, or None
        """Where Up/Down history is kept; None in tests that do not set one."""
        from pathlib import Path

        from novacode_cli.config.config import settings

        if os.environ.get("NOVA_INPUT_HISTORY"):
            return Path(os.environ["NOVA_INPUT_HISTORY"])
        if os.environ.get("PYTEST_CURRENT_TEST"):  # never the user's own file
            return None
        return settings.nova_dir / "input_history.jsonl"

    def _resolve_pastes(self, value: str) -> str:
        """Expand the box's ``[paste #N]`` placeholders into the text to send.

        No size limit: a paste over a quarter of the model's context window
        (about 4 characters a token) is saved under ``.nova/pastes`` and the
        message carries its opening lines and the path, for ``read_file``.
        """
        from novacode_cli.config.config import settings

        window = getattr(self.token_tracker, "context_window_size", 0) or 200_000
        return resolve_paste_placeholders(
            value,
            self.paste_tracker,
            spill_over=window,  # tokens * 4 chars / 4 = a quarter of the window
            spill_dir=settings.get_workspace_root() / ".nova" / "pastes",
        )

    def _remember_input(self, box: Any, text: str) -> None:  # noqa: ANN401
        """Keep a sent input for Up/Down, here and in later sessions of this project."""
        remember = getattr(box, "remember", None)
        if remember is None or len(text) > _HISTORY_MAX_CHARS:
            return  # a huge paste would load megabytes into the box on Up
        remember(text)
        import json

        from novacode_cli.config.config import settings

        line = json.dumps({"project": str(settings.get_workspace_root()), "text": text}) + "\n"
        path = self._input_history_path()
        if path is None:
            return

        def append() -> None:
            with suppress(OSError):
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)

        asyncio.get_running_loop().run_in_executor(None, append)

    async def _load_input_history(self) -> None:
        """Seed Up/Down with this project's earlier inputs (newest 500)."""
        import json

        from novacode_cli.config.config import settings

        project = str(settings.get_workspace_root())
        path = self._input_history_path()
        if path is None:
            return

        def read() -> list[str]:
            entries: list[str] = []
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return entries
            for raw in lines[-5000:]:
                with suppress(ValueError, AttributeError):
                    item = json.loads(raw)
                    if item.get("project") == project:
                        entries.append(str(item.get("text") or ""))
            return entries

        entries = await asyncio.to_thread(read)
        with suppress(NoMatches):
            box = self.query_one("#prompt", PromptInput)
            box.load_history([*entries, *getattr(box, "_history", [])])

    def _sanitize_user_text(self, text: str) -> str:
        """Strip deceptive/invisible Unicode from user input (warn + sanitize).

        Hidden BiDi/zero-width characters in a prompt (often pasted) can hide
        instructions from the human while still reaching the model. We remove
        them and surface a TUI notice. Best-effort — never block input on error.
        """
        try:
            from novacode_cli.security.unicode_security import (
                detect_dangerous_unicode,
                strip_dangerous_unicode,
                summarize_issues,
            )

            issues = detect_dangerous_unicode(text)
            if not issues:
                return text
            cleaned = strip_dangerous_unicode(text)
            self._log(
                Text(
                    f"▣ Removed {len(issues)} hidden Unicode char(s) from input "
                    f"({summarize_issues(issues)})",
                    style=themed("warning"),
                )
            )
            return cleaned
        except Exception:  # noqa: BLE001
            return text

    def _add_live_steer(self, text: str) -> None:
        """Inject a transient steering instruction into the in-flight turn.

        The agent's SteeringMiddleware reads ``session_state.steering_instructions``
        on every model call, so appending here makes the running agent pick this
        up at its next step. The instruction is removed when the turn ends
        (one-turn lifetime) so it doesn't leak into later turns.
        """
        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            # The real middleware lives in the worker process, not this proxy.
            self.run_worker(
                self._dispatch_to_child(pane, text),
                group=f"session-input-{pane.sid}",
                exclusive=False,
            )
            return

        from novacode_cli.agents.profiles import TEAMMATES

        mention = re.match(
            rf"\s*@({'|'.join(TEAMMATES)})\b[\s:,]*(.*)", text, re.IGNORECASE | re.DOTALL
        )
        if mention and getattr(self.session_state, "_team_workers", None) is not None:
            from novacode_cli.core.profile_workers import deliver_from_user

            agent, body = mention[1].lower(), mention[2].strip()
            # Team mode: talk to a working teammate directly; it reads it at its next step.
            if body and deliver_from_user(self.session_state, agent, body):
                return
            self.notify(f"{agent.title()} is not working right now; Nova will get your message.")

        from novacode_cli.bootstrap.steering import SteeringInstruction

        if getattr(self.session_state, "steering_instructions", None) is None:
            self.session_state.steering_instructions = []
        si = SteeringInstruction(label="steer", instruction=text, live=True)
        self.session_state.steering_instructions.append(si)
        self._live_steers.append(si)
        from novacode_cli.tools.waiter_tools import interrupt_task_waits

        interrupt_task_waits(self.session_state.thread_id)
        self._log(
            Text(
                f"↗ Queued, the agent picks it up at its next step: {text}"
                "  (Esc with text in the box: interrupt and send it now)",
                style=themed("italic primary"),
            )
        )

    def _turn_running(self) -> bool:
        remote_turn = getattr(self, "_remote_turn_task", None)
        return bool(self._turn_active or (remote_turn is not None and not remote_turn.done()))

    async def _stop_main_turn(self) -> bool:
        """Stop the main session's running turn as Esc does; False when nothing ran."""
        if not self._turn_running():
            return False
        root = getattr(self, "_root_pane", None)
        if root is not None and getattr(self, "_active_pane", root) is not root:
            await self._switch_to(root)  # Esc cancels the visible session
        self.action_cancel_turn()
        return True

    async def _run_redirect(self, text: str) -> None:
        """/redirect <message>: interrupt the running task and send the message next."""
        from novacode_cli.remote.processor import redirect_text

        message = (redirect_text(text) or "").strip()
        if not message:
            self._log(Text("Usage: /redirect <what to do instead>", style=themed("warning")))
            return
        if self._turn_running():
            self._redirect_prompt = message
            await self._stop_main_turn()
        else:
            await self._add_message(self._user_label(), "user", _user_message_body(message))
            await self._stream_prompt(message)

    async def _run_stop(self, text: str) -> None:
        """/stop: stop the running task, as Esc does. Mainly for remote chats."""
        if not await self._stop_main_turn():
            self._log(Text("Nothing is running.", style="dim"))

    def _pull_queued_message(self) -> str | None:
        """Up arrow in an empty box while the agent works: take back a queued message.

        The newest message the agent has not picked up yet leaves the queue and
        returns to the box, to edit and send again, or to clear (as in Claude
        Code). None when there is none.
        """
        if not self._turn_running():
            return None
        instructions = getattr(self.session_state, "steering_instructions", None) or []
        for si in reversed(self._live_steers):
            if not si.consumed:
                self._live_steers.remove(si)
                with suppress(ValueError):
                    instructions.remove(si)
                self._log(
                    Text(
                        "↩ Took back the queued message; edit and send it again, or clear it.",
                        style="dim",
                    )
                )
                return si.instruction
        return None

    def _take_redirect(self) -> str:
        """The prompt box's message when Esc interrupts a running turn, and clear it.

        Interrupt-and-redirect: Esc with a message typed stops the current
        step and sends that message next (after the interruption is recorded),
        rather than queueing it behind work the user wants stopped. Commands
        (``/``, ``!``) are left in the box; an empty box is a plain cancel.
        """
        if not self._turn_running():
            return ""
        try:
            box = self.query_one("#prompt", PromptInput)
        except NoMatches:
            return ""
        text = self._resolve_pastes(box.text).strip()
        if not text or text.startswith(("/", "!")):
            return ""
        box.text = ""
        return self._sanitize_user_text(text)

    def _redirect_after_turn(self) -> None:
        """Fold an Esc redirect and the turn's unread messages into one next prompt.

        Unread queued messages would otherwise each run as a turn before the
        redirect; the user's latest instruction goes last, so it wins.
        """
        redirect = getattr(self, "_redirect_prompt", None)
        if not redirect:
            return
        self._redirect_prompt = None
        pending = [*self._deferred_prompts, redirect]
        self._deferred_prompts.clear()
        self._deferred_prompts.append("\n\n".join(pending))

    def action_cancel_turn(self) -> None:
        active_loop = getattr(self, "_active_loop_job", None)
        if active_loop is not None and active_loop[0] is self.session_state:
            active_loop[0]._loop_scheduler.stop(active_loop[1].id)
        if not getattr(self, "_turn_active", False):
            scheduler = getattr(self.session_state, "_loop_scheduler", None)
            if scheduler is not None and scheduler.jobs:
                count = scheduler.stop()
                self._log(Text(f"Stopped {count} waiting loop(s).", style=themed("warning")))
                return
        communication = getattr(self, "_session_communication", None)
        if communication is not None:
            communication.cancel(getattr(getattr(self, "_active_pane", None), "sid", "root"))
        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            self.run_worker(self._supervisor().cancel(pane.sid))
            self._set_status("cancelling…")
            return
        redirect = self._take_redirect()
        if redirect:
            self._redirect_prompt = redirect
            self._log(
                Text(f"↪ Interrupting, then continuing with: {redirect}", style=themed("italic primary"))
            )
        # Kill any in-flight foreground shell/execute subprocess FIRST. It runs in
        # a detached thread+loop that worker cancellation can't reach, so without
        # this a hung command keeps running (and freezes/crashes the UI) until its
        # internal timeout. The middleware's read loop polls this and terminates.
        try:
            from novacode_cli.shell.jobs import request_kill

            if request_kill():
                self._set_status("killing command…")
        except Exception:  # noqa: BLE001
            pass

        # A spawned session runs in its own process — cancel THAT, not our workers.

        # A turn started from a remote bridge runs inside the "remote" consumer
        # worker, not the "turn" group, so the group cancel below never reached
        # it — escape did nothing for a Telegram/Discord-triggered turn. Cancel
        # the tracked task instead of the group: the group cancel would take the
        # message loop with it and detach the bridge.
        remote_turn = getattr(self, "_remote_turn_task", None)
        if remote_turn is not None and not remote_turn.done():
            remote_turn.cancel()

        # Cancel only the turn (and speech), NOT every worker: cancel_all() would
        # also kill the supervisor's child-output readers and the remote consumer,
        # silently detaching every background session.
        self.workers.cancel_group(self, "turn")
        self.workers.cancel_group(self, "voice_tts")
        self._set_status("cancelling…")

    # ── Voice I/O ─────────────────────────────────────────────────────────

    def _post_voice_download_progress(
        self, progress: ModelDownload, owner: object | None = None
    ) -> None:
        self._voice_downloads_panel.post_message(VoiceModelProgress(progress, owner))

    def _ensure_voice_pipeline(self) -> bool:
        """Build the voice pipeline if needed; return whether voice is usable."""
        from novacode_cli import audio

        if not audio.is_voice_available():
            return False
        if self._voice_pipeline is None:
            from novacode_cli.config.nova_config import NovaConfig

            cfg = NovaConfig().get_voice_config()
            if getattr(self.session_state, "_voice_pipeline", None) is not None:
                self._voice_pipeline = self.session_state._voice_pipeline
            else:
                from novacode_cli.audio.pipeline import VoicePipeline

                self._voice_pipeline = VoicePipeline(
                    stt_provider=cfg.get("stt_provider", "faster-whisper"),
                    tts_provider=cfg.get("tts_provider", "piper"),
                    provider_configs=cfg.get("providers", {}),
                    stt_model=cfg.get("stt_model", "base"),
                    stt_device=cfg.get("stt_device", "auto"),
                    tts_voice=cfg.get("tts_voice", "en_US-lessac-medium"),
                )
            self._voice_speak_responses = bool(cfg["speak_responses"])
            # Voice providers stay lazy: speaking must not preload input models.
        pipeline = self._voice_pipeline
        pipeline.on_download_progress = lambda progress: self._post_voice_download_progress(
            progress, pipeline
        )
        return True

    @work(group="voice_warmup", exclusive=True)
    async def _voice_warmup(self) -> None:
        """Background pre-load of the voice models (best-effort, never crashes).

        If any model still needs downloading, surface a status-line indicator
        while warmup runs so launching Nova doesn't look frozen.
        """
        if self._voice_pipeline is None:
            return

        pending: list[str] = []
        with suppress(Exception):
            pending = await asyncio.to_thread(self._voice_pipeline.downloads_pending)
        if pending:
            self._set_nova_indicator(
                f"⬇ downloading voice models… ({', '.join(pending)})",
                style=themed("dim primary"),
            )
        ready = False
        try:
            ready = await self._voice_pipeline.warmup()
        except Exception:
            logger.exception("Voice model warmup failed")
        if pending:
            if ready is False:
                self._set_nova_indicator(
                    "Voice model preparation failed", style=themed("error"), auto_clear=5.0
                )
            else:
                self._set_nova_indicator("● voice models ready", style=themed("dim success"), auto_clear=3.0)

    async def _eager_voice_warmup(self) -> None:
        """Initialize enabled voice without preloading models.

        Default push-to-talk and reply preferences do not mean voice is enabled.
        Reading configuration stays off the UI loop.
        """
        from novacode_cli.config.nova_config import NovaConfig

        cfg = await asyncio.to_thread(lambda: NovaConfig().get_voice_config())
        voice_wanted = bool(cfg.get("enabled"))
        if voice_wanted:
            self._ensure_voice_pipeline()

    def _voice_unavailable_notice(self) -> None:
        self._set_nova_indicator(
            "♪ voice not installed — see /voice status",
            style=themed("warning"),
            auto_clear=4.0,
        )

    def _submit_voice_text(self, text: str) -> None:
        """Route a transcript like typed input: steer an active turn, else dispatch."""
        text = self._sanitize_user_text(text)
        if not text:
            return
        if self._turn_active:
            self._add_live_steer(text)
        else:
            self._dispatch(text)

    async def action_voice_talk(self) -> None:
        """ctrl+g: capture one spoken utterance (VAD-endpointed) and submit it."""
        if not self._ensure_voice_pipeline():
            self._voice_unavailable_notice()
            return
        if self._voice_capturing:
            return  # debounce double-press
        self.workers.cancel_group(self, "voice_tts")
        self._voice_capturing = True
        self._set_nova_indicator("♪ listening…", style=themed("bold primary"))
        transcript: str | None = None
        try:
            transcript = await self._voice_pipeline.capture_utterance()
        except Exception as _mic_err:  # noqa: BLE001 — a mic/STT error must never crash the TUI
            msg = str(_mic_err)
            short = msg[:80].replace("\n", " ")
            self._set_nova_indicator(f"♪ mic error: {short}", style=themed("error"), auto_clear=4.0)
            self._log(
                Text(
                    f"[♪ Mic error] {msg[:200]}",
                    style=themed("error"),
                )
            )
            return
        finally:
            self._voice_capturing = False
        if transcript:
            self._set_nova_indicator("")
            self._submit_voice_text(transcript)
        else:
            self._set_nova_indicator("♪ (nothing heard)", style="dim", auto_clear=2.0)

    async def action_voice_toggle(self) -> None:
        """ctrl+shift+v: toggle hands-free always-listening mode."""
        if not self._ensure_voice_pipeline():
            self._voice_unavailable_notice()
            return
        if self._voice_listening:
            self._voice_listening = False
            self.workers.cancel_group(self, "voice")
            self.workers.cancel_group(self, "voice_tts")
            self._set_nova_indicator("♪ voice off", style="dim", auto_clear=2.0)
            return
        self._voice_listening = True
        self._set_nova_indicator("♪ listening (hands-free)…", style=themed("bold primary"))
        self._voice_listen_loop()

    @work(group="voice", exclusive=True)
    async def _voice_listen_loop(self) -> None:
        """Continuously capture utterances and submit each; pauses during TTS."""
        if not self._ensure_voice_pipeline():
            return
        try:
            await self._voice_pipeline.listen_loop(
                self._submit_voice_text,
                should_stop=lambda: not self._voice_listening,
            )
        except Exception as _listen_err:  # noqa: BLE001 — never let the audio loop crash the TUI
            self._voice_listening = False
            msg = str(_listen_err)
            short = msg[:80].replace("\n", " ")
            self._set_nova_indicator(f"♪ listen error: {short}", style=themed("error"), auto_clear=4.0)
            self._log(
                Text(
                    f"[♪ Listen error] {msg[:200]}",
                    style=themed("error"),
                )
            )

    @work(group="voice_tts")
    async def _speak_reply(self, text: str) -> None:
        """Speak a natural 1-2 sentence summary of an assistant reply via TTS.

        No-op unless voice has been activated this session and ``speak_responses``
        is on. The reply is condensed into a short spoken summary (out-of-band
        LLM call with a bounded wait); short replies are spoken as-is.
        """
        pipeline = self._voice_pipeline
        if pipeline is None or not self._voice_speak_responses:
            return
        from novacode_cli.audio.summarize import summarize_for_speech

        prose = await summarize_for_speech(text)
        if not prose:
            return

        # A reset during summary invalidates this reply. Model preparation and
        # download progress belong to pipeline.speak, which loads only TTS.
        if pipeline is not self._voice_pipeline or not self._voice_speak_responses:
            return

        self._set_nova_indicator("♫ speaking…", style=themed("dim primary"))
        rain = self._matrix_rain()
        if rain is not None:
            rain.pause()
        spoke = True
        try:
            try:
                async with self._speech_lock:
                    if pipeline is not self._voice_pipeline or not self._voice_speak_responses:
                        return
                    await pipeline.speak(prose)
            except Exception as tts_err:  # noqa: BLE001 — TTS failure must never crash the TUI
                spoke = False
                msg = str(tts_err)
                self._log(
                    Text(
                        f"[♫ TTS error] {msg}",
                        style=themed("error"),
                    )
                )
        finally:
            rain = self._matrix_rain()
            if rain is not None:
                rain.resume()
        if not spoke:
            self._set_nova_indicator("♫ tts error", style=themed("error"), auto_clear=3.0)
        elif self._voice_listening:
            self._set_nova_indicator("♪ listening (hands-free)…", style=themed("bold primary"))
        else:
            self._set_nova_indicator("")

    async def action_toggle_terminal(self) -> None:
        """ctrl+t: open a new inline interactive terminal widget in the chat transcript."""
        await self._run_bash("!")

    async def action_run_background(self) -> None:
        """ctrl+b: run the current input in the background without blocking the terminal.

        Mirrors Claude Code's Ctrl+B behaviour:
        - ``!<cmd>`` → background subprocess (output streams into a card).
        - Any other text → background agent turn (full agent, fresh thread_id,
          auto-approved tools so it never blocks waiting for user input).
        """
        if getattr(self, "_tasks_panel_open", False) or any(
            isinstance(screen, BackgroundTasksScreen) for screen in self.screen_stack
        ):
            return
        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            self.run_worker(self._send_job_control(pane, "detach", None))
            self.open_background_tasks()
            return
        try:
            prompt_widget = self._w("#prompt", PromptInput)
        except NoMatches:
            return
        from novacode_cli.shell.jobs import get_current, request_detach

        # A running command takes precedence over any draft in the editor.
        # Preserve that draft; Ctrl+B is a handoff, not a prompt submission.
        if request_detach():
            if self._turn_active:
                self._detach_cancelling = True
                self._set_status("backgrounding command…")
                self.workers.cancel_group(self, "turn")
            return
        current = get_current()
        if current is not None and current.detach.is_set():
            return  # Repeated keypress during handoff must not submit the draft.
        raw = prompt_widget.value.strip()
        if not raw:
            # Context-sensitive Ctrl+B with an empty prompt:
            #  • a command is running  → detach IT to the background (the
            #    registry "started" event logs the task id + updates the ⚙ bar).
            #  • nothing running       → open the Background Tasks panel.
            self.open_background_tasks()
            return
        prompt_widget.value = ""
        self._update_mode_badge()
        self._bg_job_count += 1
        job_id = self._bg_job_count
        if raw.startswith("!"):
            cmd = raw[2 if raw.startswith("!!") else 1 :].strip()
            if not cmd:
                self._log(Text("ctrl+b: empty command after !", style="dim"))
                return
            self._bg_shell_worker(cmd, job_id)
        else:
            from novacode_cli.tui.background_tasks import AgentTask

            task = AgentTask(f"agent-{job_id}", raw)
            self._bg_agent_tasks[task.task_id] = task
            task.worker = self._bg_agent_worker(raw, job_id)
            self._refresh_tasks_bar()

    def _background_agent_tasks(self, pane=None) -> list[Any]:
        """Local Ctrl+B turns and remote async tasks, kept separate from shell jobs."""
        pane = pane or getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            return []
        from novacode_cli.tui.background_tasks import AgentTask

        tasks = list(self._bg_agent_tasks.values())
        for task in tasks:
            if task.worker is not None and task.status == "running":
                if task.worker.is_cancelled:
                    task.finish("terminated")
                elif task.worker.is_finished:
                    task.finish("failed" if task.worker.error else "done")
        completed = [task for task in tasks if task.status != "running"]
        for task in completed[:-50]:
            self._bg_agent_tasks.pop(task.task_id, None)
        tasks = list(self._bg_agent_tasks.values())
        watcher = getattr(self, "_async_watcher", None)
        for item in watcher.running_tasks() if watcher is not None else []:
            tasks.append(
                AgentTask(
                    task_id=f"async:{item['task_id']}",
                    command=str(item["agent_name"]),
                    started_at=time.monotonic() - item["runtime"],
                )
            )
        return tasks

    def _clear_background_agents(self, pane=None) -> None:
        for task in self._background_agent_tasks(pane):
            if task.status != "running":
                self._bg_agent_tasks.pop(task.task_id, None)

    # ── Background tasks (persistent indicator + panel) ──────────────────
    async def _send_job_control(self, pane, action, job_id) -> None:
        supervisor = self._supervisor()
        child = supervisor.get(pane.sid)
        if child is not None and child.alive:
            await supervisor._send(child, {"t": "job_control", "action": action, "job_id": job_id})

    def _tasks_registry(self, pane=None):
        pane = pane or getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            from novacode_cli.sessions.tasks import TabJobRegistry

            if not hasattr(pane, "task_registry"):
                pane.task_registry = TabJobRegistry(
                    lambda action, job_id: self.run_worker(
                        self._send_job_control(pane, action, job_id)
                    )
                )
            return pane.task_registry
        from novacode_cli.shell.jobs import get_registry

        return get_registry()

    async def _child_job_logs(self, pane, task_id):
        import uuid

        if not hasattr(pane, "job_log_waiters"):
            pane.job_log_waiters = {}
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        pane.job_log_waiters[request_id] = future
        try:
            supervisor = self._supervisor()
            child = supervisor.get(pane.sid)
            if child is None or not await supervisor._send(
                child,
                {
                    "t": "job_control",
                    "action": "logs",
                    "job_id": task_id,
                    "request_id": request_id,
                },
            ):
                return None
            return await asyncio.wait_for(future, 5)
        except TimeoutError:
            return None
        finally:
            pane.job_log_waiters.pop(request_id, None)

    def _log_task_output(self, pane, text):
        if pane is not None and pane is not getattr(self, "_active_pane", None):
            self._queue_pane_event(
                pane, ev.ContextMessage(message=text.plain, event_type="nova_command_output")
            )
            pane.unread += 1
        else:
            self._log(text, transcript=True)

    def tasks_bar_active(self) -> bool:
        """Whether the background-tasks summary line is on screen right now."""
        try:
            return self._w("#tasks-bar", Static).has_class("active")
        except Exception:  # noqa: BLE001 — not mounted yet
            return False

    def open_background_tasks(self) -> None:
        """Open the Background Tasks panel from a sync context.

        `_open_tasks_panel` is decorated with ``@work``: calling it spawns its
        own worker and returns the Worker object. It must not be wrapped in
        ``run_worker`` again — passing a Worker as work raises
        "Unsupported attempt to run an async worker".
        """
        self._open_tasks_panel()

    def _refresh_tasks_bar(self) -> None:
        """Show running jobs, subagents, and the targets of active waiters."""
        active = []
        try:
            active = self._tasks_registry().active()
        except Exception:  # noqa: BLE001
            pass
        agents = [
            {"agent_name": task.command, "runtime": task.runtime()}
            for task in self._background_agent_tasks()
            if task.status == "running"
        ]
        from novacode_cli.tools.waiter_tools import active_waiters

        pane = getattr(self, "_active_pane", None)
        waiters = [] if pane is not None and pane.kind == "child" else active_waiters()
        try:
            bar = self._w("#tasks-bar", Static)
        except NoMatches:
            return
        if not active and not agents and not waiters:
            bar.remove_class("active")
            bar.tooltip = None
            _paint(bar, "")
            # Nothing running → stop the runtime ticker so it never interferes
            # with the rest of the UI when idle.
            if self._tasks_timer is not None:
                try:
                    self._tasks_timer.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._tasks_timer = None
            return
        # Something running → ensure the 1s runtime ticker is running.
        if self._tasks_timer is None:
            try:
                self._tasks_timer = self.set_interval(1.0, self._refresh_tasks_bar)
            except Exception:  # noqa: BLE001
                self._tasks_timer = None
        t = Text()
        pal = self._palette
        total = len(active) + len(agents)
        title = getattr(pane, "title", "Main")[:20]
        # The collapsed summary matches the coding-CLI shape: a dim "Background"
        # header, then the count. Details live in the panel (down arrow / click
        # / Ctrl+B) instead of cramming commands into one line.
        t.append("Background\n", style=pal.dim)
        if total == 0:
            t.append(f"◷ Waiters · {title}", style=f"bold {pal.accent}")
        else:
            summary = ""
            if active:
                summary += f"{len(active)} active shell{'s' if len(active) != 1 else ''}"
            if agents:
                summary += (
                    " · " if summary else ""
                ) + f"{len(agents)} active agent{'s' if len(agents) != 1 else ''}"
            t.append(summary or "idle", style=f"bold {pal.primary}")
            t.append("  (↓ tasks)", style=pal.dim)
        if waiters:
            from novacode_cli.tools.waiter_tools import MAX_WAIT_SECONDS

            # The wait's own clock, not the turn's: "556.5s" next to "running
            # wait_for_task" read as a nine-minute wait. And the way out.
            now = time.monotonic()
            targets = ", ".join(
                f"{item.target} {int(now - item.started_at)}s of {MAX_WAIT_SECONDS}s"
                for item in waiters[:2]
            )
            if len(waiters) > 2:
                targets += f" +{len(waiters) - 2} more"
            t.append(f"  ◷ waiting for {targets[:70]} · type to interrupt", style=pal.accent)
            bar.tooltip = "Active waiters:\n" + "\n".join(
                f"{item.kind}: {item.target}" for item in waiters
            )
        else:
            bar.tooltip = None
        _paint(bar, t)
        bar.add_class("active")

    def _on_task_event_threadsafe(self, event: str, job: Any) -> None:
        """Registry observer — fires on the background loop thread. Marshal to the
        UI thread (Textual widgets aren't thread-safe)."""
        # "output" fires on every log chunk; the indicator shows only
        # command/runtime/count (runtime advances via the 1s timer), so ignore it
        # here to avoid flooding the UI thread. The panel reads logs directly.
        if event == "output":
            return
        self._post_to_ui(self._on_task_event, event, job)

    def _on_waiter_event_threadsafe(self) -> None:
        """Refresh the waiter count without touching widgets from a worker thread."""
        self._post_to_ui(self._refresh_tasks_bar)

    def _on_task_event(self, event: str, job: Any) -> None:
        self._refresh_tasks_bar()
        # Inline shell rows publish their own bounded output note on exit.
        # Avoid a duplicate generic background notification for the same run.
        if job is not None and job.tool_name == "tui-shell":
            return
        # The process-local registry belongs to the root conversation. Never
        # inject its logs, notes, or completion prompts into a selected child.
        root = getattr(self, "_root_pane", None)
        if root is not None and root is not getattr(self, "_active_pane", None):
            if job is not None and event in ("started", "completed", "failed", "terminated"):
                message = (
                    f"Running in background: {job.command[:70]} · {job.task_id}"
                    if event == "started"
                    else f"Task {event}: {job.command[:60]} · {job.task_id} · exit {job.exit_code}"
                )
                self._queue_pane_event(root, ev.ContextMessage(message=message))
                root.unread += 1
                self._queue_pending_job_note(
                    job_note(job.task_id, event, job.command), task_id=job.task_id
                )
                if event != "started":
                    state = root.state.get("session_state")
                    if state is not None:
                        with contextlib.suppress(Exception):
                            state.add_notification(
                                "info", f"Task {event}: {job.task_id}", message, "shell"
                            )
            return
        if event == "started" and job is not None:
            self._log(
                Text.assemble(
                    ("● Running in background: ", f"bold {self._palette.primary}"),
                    (f"{job.command[:70]}\n", self._palette.text),
                    (f"Task ID: {job.task_id}", self._palette.dim),
                )
            )
            # Clarify for the agent on its next turn (a Ctrl+B detach ends the
            # current turn, so the tool call is patched as "cancelled" — this note
            # corrects that: the command is still running as a background task).
            self._queue_pending_job_note(
                job_note(job.task_id, "still running (backgrounded mid-turn)", job.command),
                task_id=job.task_id,
            )
        elif event in ("completed", "failed", "terminated") and job is not None:
            ok = event == "completed"
            glyph = "●" if ok else "✖"
            verb = {"completed": "completed", "failed": "failed", "terminated": "terminated"}[event]
            self._log(
                Text(
                    f"{glyph} Task {verb}: {job.command[:60]} · {job.task_id}"
                    + (f" · exit {job.exit_code}" if job.exit_code is not None else ""),
                    style=themed("success") if ok else themed("warning"),
                )
            )
            try:
                self.session_state.add_notification(
                    level="info",
                    title=f"Task {verb}: {job.task_id}",
                    message=f"{job.command[:100]} (exit {job.exit_code})",
                    source="shell",
                )
            except Exception:  # noqa: BLE001
                pass
            # Async monitor: a task the agent is waiting on reports back into the
            # conversation as soon as it finishes, instead of leaving a note that
            # sits until the user happens to type again.
            #
            #   resume_on_done   — Ctrl+B detached: the agent was mid-work.
            #   agent_launched   — the agent ran it with background=True.
            #
            # Both are work the agent started and cares about the result of. A
            # task the USER launched or restarted (a dev server, say) is expected
            # to keep running and only leaves a note. Either way this requires an
            # idle agent: resuming mid-turn would interleave two prompts on the
            # same thread.
            watched = getattr(job, "resume_on_done", False) or getattr(job, "agent_launched", False)
            resume = event in ("completed", "failed") and watched and not self._turn_active
            if resume:
                self._log(Text(f"↻ Resuming — {job.task_id} finished.", style=themed("primary")))
                self._continue_after_task(job)
            else:
                self._queue_pending_job_note(
                    job_note(job.task_id, f"{verb} (exit {job.exit_code})", job.command),
                    task_id=job.task_id,
                )

    @work(exclusive=True, group="turn")
    async def _continue_after_task(self, job: Any) -> None:
        """Auto-resume the agent after a Ctrl+B-detached background task finishes,
        feeding it the result so it continues its work from where it left off."""
        if getattr(getattr(self, "_active_pane", None), "kind", "root") != "root":
            self._queue_pending_job_note(
                f"Background {job.task_id} finished; fetch its result with get_task_logs('{job.task_id}')."
            )
            return
        tail = "\n".join(job.output.splitlines()[-40:]) or "(no output)"
        # The Ctrl+B path patches the original tool call as "cancelled", which is
        # misleading on its own — say so only when that actually happened, so an
        # agent-backgrounded task isn't told about a note it never saw.
        detached_note = (
            "If you saw a 'tool call was cancelled' note for that command "
            "earlier, it referred only to the foreground wait being detached; "
            "the command itself ran to completion.\n\n"
            if getattr(job, "resume_on_done", False)
            else ""
        )
        prompt = (
            f"[Background task finished] The command you launched in the "
            f"background — `{job.command}` ({job.task_id}) — has now finished with "
            f"exit code {job.exit_code}. {detached_note}"
            f"Output (last lines):\n{tail}\n\n"
            f"Continue with what you were doing, taking this result into account."
        )
        await self._stream_prompt(prompt)

    @work
    async def _open_tasks_panel(self) -> None:
        """Open the Background Tasks panel; handle copy/logs results."""
        if getattr(self, "_tasks_panel_open", False) or any(
            isinstance(screen, BackgroundTasksScreen) for screen in self.screen_stack
        ):
            return
        self._tasks_panel_open = True
        pane = getattr(self, "_active_pane", None)
        registry = self._tasks_registry(pane)
        if hasattr(registry, "refresh"):
            registry.refresh()
        try:
            result = await self.push_screen_wait(
                BackgroundTasksScreen(
                    extra_tasks=lambda: self._background_agent_tasks(pane),
                    clear_extra=lambda: self._clear_background_agents(pane),
                    registry=registry,
                )
            )
        finally:
            self._tasks_panel_open = False
        if not isinstance(result, dict):
            return
        if result.get("action") == "copy":
            cmd = result.get("command", "")
            try:
                self.copy_to_clipboard(cmd)
            except Exception:  # noqa: BLE001
                pass
            self._log_task_output(pane, Text(f"Copied command: {cmd[:70]}", style="dim"))
        elif result.get("action") == "logs":
            task_id = result.get("task_id", "")
            job = registry.resolve(task_id) or next(
                (task for task in self._background_agent_tasks(pane) if task.task_id == task_id),
                None,
            )
            if job is not None:
                child = pane is not None and pane.kind == "child"
                output = await self._child_job_logs(pane, task_id) if child else job.output
                if pane is None or pane is getattr(self, "_active_pane", None):
                    # Folds, and follows a local task until it ends; a child
                    # pane's logs are a snapshot fetched from its worker.
                    from novacode_cli.tui.widgets import TaskLogCard

                    card = (
                        TaskLogCard(job, output=output if output is not None else "(logs unavailable)")
                        if child
                        else TaskLogCard(job, registry)
                    )
                    await self._mount(card)
                    return
                tail = (
                    "(logs unavailable)"
                    if output is None
                    else ("\n".join(output.splitlines()[-40:]) or "(no output yet)")
                )
                self._log_task_output(
                    pane,
                    Text.assemble(
                        (
                            f"● {job.task_id} logs ({job.status}):\n",
                            f"bold {self._palette.primary}",
                        ),
                        (tail, self._palette.text),
                    ),
                )

    # ── Artifacts (persistent component) ─────────────────────────────────
    def _refresh_artifacts_component(self) -> None:
        """Update the fixed ``Artifacts (N)`` footer component."""
        try:
            from novacode_cli.artifacts.registry import get_registry

            n = get_registry().count()
        except Exception:  # noqa: BLE001
            n = 0
        pal = self._palette
        if n:
            # The ARTIFACTS label above already carries the icon; repeating it in
            # the value row reads as a stray glyph before the text.
            t = Text(f"Artifacts ({n})", style=f"bold {pal.accent}")
        else:
            t = Text("Artifacts", style=pal.dim)
        self._set_info("#info-artifacts", t)

    async def _auto_start_artifact_share(self, session_id: str) -> None:
        """Restore a resumed session's public artifact endpoint in the background."""
        try:
            from novacode_cli.commands.share_handler import ensure_artifact_share

            url = await asyncio.to_thread(ensure_artifact_share, None, session_id)
        except Exception as exc:  # noqa: BLE001 — local artifact use remains available
            self._log(Text(f"Artifact hosting unavailable: {exc}", style=themed("warning")))
            return
        self._log(Text(f"◈ Session artifacts are hosted at {url}", style=themed("success")))

    def _on_artifact_event_threadsafe(self, event: str, art: Any) -> None:
        """Registry observer — fires on whichever thread created/updated the
        artifact (tools run in worker threads). Marshal to the UI thread."""
        self._post_to_ui(self._on_artifact_event, event, art)

    def _on_artifact_event(self, event: str, art: Any) -> None:
        if event == "created":
            self._log(
                Text(f"◈ Artifact created: {art.title}", style=f"bold {self._palette.accent}")
            )
        self._refresh_artifacts_component()

    @work
    async def _open_artifacts_list(self) -> None:
        """Show the artifact list; open the chosen one in the browser."""
        from novacode_cli.artifacts.registry import get_registry
        from novacode_cli.artifacts.server import artifact_url

        arts = get_registry().list()
        if not arts:
            self._log(
                Text(
                    "No artifacts yet — ask me to create one, e.g. "
                    '"create an artifact showing the changes you made".',
                    style="dim",
                )
            )
            return
        options = [f"◈ {a.title}  ·  [{a.type}] v{a.version} · {a.status}" for a in arts]
        idx = await self.push_screen_wait(
            PickScreen("Artifacts — open in browser", options, hint="↑/↓ · Enter open · Esc cancel")
        )
        if 0 <= idx < len(arts):
            import webbrowser

            url = artifact_url(arts[idx].id)
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
            self._log(Text(f"◈ Opening {arts[idx].title} → {url}", style=themed("primary")))

    def on_click(self, event: Any) -> None:
        """Handle clicks on the persistent footer components.

        Artifacts list, background-tasks panel, the todo checklist (click
        anywhere on it to collapse/expand), and jump-to-latest.
        """
        try:
            w = getattr(event, "widget", None)
            while w is not None:
                wid = getattr(w, "id", None)
                if wid == "col-artifacts":
                    self._open_artifacts_list()
                    return
                if wid == "tasks-bar":
                    self.open_background_tasks()
                    return
                if wid == "todo-dock":
                    self.action_toggle_todos()
                    return
                # A retained reasoning card folds/unfolds on click.
                if isinstance(w, ChatMessage) and w.has_class("reason"):
                    w.toggle_collapsed()
                    return
                # An agent-read image opens its preview.
                if isinstance(w, ImageReadCard):
                    w.action_inspect()
                    return
                w = getattr(w, "parent", None)
        except Exception:  # noqa: BLE001
            pass

    async def action_copy_or_quit(self) -> None:
        """ctrl+c: copy the active text selection to the clipboard, else quit.

        Lets users select text in the transcript (chat messages, tool output)
        and copy it with ctrl+c. With no selection, behaves like quit.
        """
        focused = self.focused
        if focused is not None and focused.has_class("bash-terminal"):
            sender = getattr(focused, "action_send_ctrl_c", None)
            if callable(sender):
                sender()
                return
        try:
            selected = self.screen.get_selected_text()
        except Exception:  # noqa: BLE001
            selected = None
        if selected:
            try:
                self.copy_to_clipboard(selected)
                self._log(Text(f"≡ Copied {len(selected)} chars to clipboard", style="dim"))
                # Clear the highlight now that it's copied.
                self.screen.selections = {}
                self.screen.refresh()
            except Exception:  # noqa: BLE001
                pass
            return
        await self.action_quit()

    async def action_quit(self) -> None:
        """Persist the session (so --continue works) then exit.

        Every step is independently guarded and the whole sequence is timed, so
        a slow exit can be diagnosed from the log instead of merely felt.
        """
        started = time.monotonic()
        self._release_output_observers()
        # Stop any turn still running. Without this a mid-turn /exit would leave
        # the agent streaming while we tear the app down underneath it.
        await self._cancel_active_turn()
        try:
            from novacode_cli.events import unregister_tool_output_callback

            unregister_tool_output_callback(self._on_tool_output)
        except Exception:  # noqa: BLE001
            pass
        # Shut spawned sessions down before we go: main.py ends in os._exit(),
        # which runs no finally blocks, so anything still alive here is orphaned.
        sup = getattr(self, "_session_supervisor", None)
        if sup is not None:
            with contextlib.suppress(Exception):
                await sup.close_all(timeout=5.0)
        # Same reason, and the bigger leak: MCP stdio servers are child
        # processes (a node/npx tree for playwright, a python one for serena).
        # os._exit() reaps none of them, so every Nova that exited without this
        # left its servers — and their browsers — running forever. Two Nova
        # instances leak twice as fast, which is how a 16 GB machine ends up
        # swapping.
        with contextlib.suppress(Exception):
            from novacode_cli.mcp import get_shared_mcp_middleware

            middleware = get_shared_mcp_middleware()
            await asyncio.wait_for(middleware.aclose(), timeout=5.0)
        # Guarded separately (defence in depth: each already swallows its own
        # errors) so losing the conversation can never follow a teardown fault.
        with contextlib.suppress(Exception):
            await self._save_session()
        with contextlib.suppress(Exception):
            await self._consolidate_learning()
        logger.debug("exit teardown took %.2fs", time.monotonic() - started)
        self.exit()

    async def _cancel_active_turn(self) -> None:
        """Stop the in-flight turn so exit is immediate.

        Reuses ``action_cancel_turn`` rather than cancelling workers directly: it
        also kills a hung foreground shell subprocess and handles a turn started
        from a remote bridge, neither of which a plain group cancel reaches.
        Cancelling only the ``turn`` group (not ``cancel_all``) keeps the
        supervisor's child readers and the remote consumer alive — they are torn
        down by their own steps above.
        """
        if not self._turn_active and not getattr(self, "_remote_turn_task", None):
            return
        try:
            self.action_cancel_turn()
            # Give the cancellation a moment to unwind so teardown does not race
            # a still-running stream, but never block exit on it.
            await asyncio.sleep(0.1)
        except Exception:  # noqa: BLE001 — exiting must not fail on this
            logger.debug("cancel-on-exit failed", exc_info=True)
        self._turn_active = False

    async def _consolidate_learning(self) -> None:
        """Distil this session's un-reviewed work into memory before it ends.

        Hermes reviews on a tool-call threshold, so a session that does real
        work and stops short of it (a handful of edits, then quit) learned
        nothing durable. This runs the same review once on the way out. Purely
        best-effort — exiting must never hang or fail on it.
        """
        try:
            from novacode_cli.hermes.middleware import learning_middleware_for_agent

            # LangGraph compiles middleware into the graph and does not expose
            # the instances, so the module publishes the live one.
            agent, _ = self._active_agent()
            mw = learning_middleware_for_agent(agent, self.session_state.thread_id)
            if mw is not None and await mw.consolidate_session():
                self._log(Text("● Session learnings consolidated.", style="dim"))
            if hasattr(agent, "close_session"):
                await agent.close_session(self.session_state.thread_id)
        except Exception:  # noqa: BLE001 — never block exit on learning
            pass

    def _schedule_session_autosave(self) -> None:
        root = getattr(self, "_root_pane", None)
        active = (
            self._turn_active
            if root is getattr(self, "_active_pane", None)
            else bool(root and root.state.get("_turn_active"))
        )
        if self.session_manager is not None and active and not self._autosave_running:
            self._autosave_running = True
            self.run_worker(
                self._periodic_session_save(), group="session-autosave", exit_on_error=False
            )

    async def _periodic_session_save(self) -> None:
        try:
            await self._save_session(
                task_status="interrupted", pane=getattr(self, "_root_pane", None)
            )
        finally:
            self._autosave_running = False

    async def _save_session(
        self,
        *,
        cleared: bool = False,
        pending_prompt: str | None = None,
        task_status: str = "active",
        pane: SessionPane | None = None,
    ) -> bool:
        if self.session_manager is None:
            return False
        # Serialize checkpoint reads as well as disk writes. A clear/new-session
        # transition must not race a periodic save for the old thread.
        async with self._session_save_lock:
            return await self._save_session_snapshot(
                cleared=cleared,
                pending_prompt=pending_prompt,
                task_status=task_status,
                pane=pane,
            )

    async def _save_session_snapshot(
        self,
        *,
        cleared: bool,
        pending_prompt: str | None,
        task_status: str,
        pane: SessionPane | None,
    ) -> bool:
        """Save the conversation; return False on failure and True for an empty chat.

        Args:
            cleared: Mark the saved session as cleared (used by /clear) so it is
                excluded from --continue auto-resume — a cleared conversation
                won't come back, but stays on disk for the picker.
            pending_prompt: Incoming prompt to persist before the graph starts.
            task_status: Recovery status for the snapshot.
            pane: Owning pane, including a root session hidden behind another tab.
        """
        if self.session_manager is None:
            return False
        try:
            bundle = (
                pane.state
                if pane is not None and pane is not getattr(self, "_active_pane", None)
                else vars(self)
            )
            session_state = bundle["session_state"]
            agent = bundle["agent"]
            assistant_id = bundle["assistant_id"]
            model_name = bundle["model_name"]
            model_provider = bundle.get("_model_provider")
            thread_id = session_state.thread_id
            session_id = session_state.session_id
            config = {"configurable": {"thread_id": thread_id}}
            # The full history (not the compacted view) feeds the session tree.
            history = None
            # Bound the checkpointer read so a slow/contended DB can't hang /quit.
            try:
                state = await self._read_state(agent, config, timeout=5.0)
                values = state.values or {}
                history = list(values.get("messages", []))
            except Exception:
                if pending_prompt is None:
                    raise
                previous = await asyncio.to_thread(self.session_manager.load_session, session_id)
                values = {"messages": previous.messages if previous else []}
            if thread_id != session_state.thread_id:
                return False
            from novacode_cli.context.history import effective_messages

            # What the agent sees: after a compaction, its summary and the tail.
            # Off the loop: it hashes every message (50 ms per 1800 on a long chat).
            messages = await asyncio.to_thread(effective_messages, values)
            if pending_prompt is not None:
                from langchain_core.messages import HumanMessage

                messages.append(HumanMessage(content=pending_prompt))
            if not messages:
                return True
            from novacode_cli.config.config import settings

            todos = values.get("todos") or getattr(session_state, "todos", None)
            from novacode_cli.commands.side_commands import goal_state_payload
            from novacode_cli.prime import prime_payload
            from novacode_cli.handoff import handoff_payload
            from novacode_cli.remote.session import remote_connections_payload

            # save_session does several synchronous file writes — run it off the
            # event loop so /save, /clear, and quit don't freeze the UI.
            await asyncio.to_thread(
                self.session_manager.save_session,
                session_id=session_id,
                thread_id=thread_id,
                messages=messages,
                assistant_id=assistant_id,
                todos=todos,
                model_name=model_name,
                model_provider=model_provider,
                project_root=settings.get_workspace_root(),
                sandbox_id=self._sandbox_id,
                sandbox_type=self._sandbox_type,
                cleared=cleared,
                task_status=task_status,
                goal=goal_state_payload(session_state),
                prime=prime_payload(session_state),
                oracle_enabled=getattr(session_state, "oracle_enabled", False),
                handoff=handoff_payload(session_state),
                remote_connections=remote_connections_payload(session_state),
                history=history,
            )
        except Exception:  # noqa: BLE001
            logger.warning("Session recovery save failed", exc_info=True)
            return False
        else:
            return True

    def _session_messaging(self):
        from novacode_cli.sessions.tui_messaging import SessionCommunication

        communication = getattr(self, "_session_communication", None)
        if communication is None:
            communication = self._session_communication = SessionCommunication(self)
        return communication

    def _resolve_tab_mention(self, text: str):
        from novacode_cli.sessions.messaging import resolve_mention

        reserved = set(self._get_agent_names())
        token = text.strip().split(maxsplit=1)[0].lstrip("@")
        if not token.startswith("tab:"):
            from novacode_cli.config.config import settings

            if (settings.get_workspace_root() / token).exists():
                reserved.add(token)
        sessions = {
            pane.sid: pane.title
            for pane in getattr(self, "_panes", [])
            if pane.status not in ("crashed", "exited")
        }
        return resolve_mention(text, sessions, reserved)

    async def _send_tab_message(self, sender: str, target: str, text: str) -> None:
        result = await self._session_messaging().handle(
            sender, "send", {"target": target, "text": text}
        )
        if "error" in result:
            self._log(Text(result["error"], style=themed("warning")))

    # -- input routing --------------------------------------------------------
    def _dispatch(self, text: str) -> Worker[None]:
        """Choose the owning session before starting an exclusive turn worker."""
        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            # Starting a worker in "turn" cancels the root before its body runs.
            # Bind the target now so a subsequent tab switch cannot redirect it.
            return self.run_worker(
                self._dispatch_to_child(pane, text),
                group=f"session-input-{pane.sid}",
                exclusive=False,
            )
        return self._dispatch_root(text)

    @work(exclusive=True, group="turn")
    async def _dispatch_root(self, text: str) -> None:
        """Route main-session input: commands, delegation or an agent prompt."""
        root = getattr(self, "_root_pane", None)
        if root is not None and root is not getattr(self, "_active_pane", None):
            await self._switch_to(root)
        self.workers.cancel_group(self, "voice_tts")

        low = text.lower()
        if low in _EXIT_COMMANDS:
            await self.action_quit()
            return

        if text.startswith("!"):
            await self._run_bash(text)
            return

        if text.startswith("/"):
            await self._run_slash(text)
            return

        profile = getattr(self.session_state, "agent_profile", None)
        if profile == "ralph" and not self.session_state.plan_mode_enabled:
            await self._add_message(self._user_label(), "user", _user_message_body(text))
            await self._run_ralph("/ralph", composer_task=text)
            return

        launch_intent = self._parse_natural_launch_intent(text)
        if launch_intent:
            requested_folder, initial_task = launch_intent
            await self._launch_project_session(folder=requested_folder, task=initial_task)
            return

        # @agent mentions delegate through the main agent's sync or async tool.
        try:
            from novacode_cli.config.config import settings
            from novacode_cli.input_utils import (
                parse_agent_mentions,
                parse_agent_mentions_multi,
            )

            mentioned_agents = parse_agent_mentions_multi(text, settings)
            agent_name, query = parse_agent_mentions(text, settings)
        except Exception:  # noqa: BLE001
            # Never break the turn over a mention parse, but do not hide a real
            # bug: a bad import here silently disabled @agent delegation once.
            logger.warning("agent mention parsing failed", exc_info=True)
            mentioned_agents, agent_name, query = [], None, text

        # Two or more agents (or an agent mentioned mid-message): hand the whole
        # request to the main agent and let it orchestrate the named subagents in
        # order via the appropriate tool. @files expand through the normal path.
        if len(mentioned_agents) >= 2 or (  # noqa: PLR2004
            mentioned_agents and agent_name is None
        ):
            ordered = " → ".join(f"@{a}" for a in mentioned_agents)
            await self._add_message(
                Text(f"You → {ordered}", style=themed("bold primary")), "user", _user_message_body(text)
            )
            from novacode_cli.agents.invocation import delegation_prompt

            try:
                preamble = await asyncio.to_thread(
                    delegation_prompt, text, mentioned_agents, settings
                )
            except ValueError as exc:
                self._log(Text(str(exc), style=themed("warning")))
                return
            await self._stream_prompt(preamble)
            return

        # Single agent at the start: delegate directly to that one subagent.
        if agent_name:
            await self._add_message(self._user_label(agent_name), "user", _user_message_body(query))
            from novacode_cli.agents.invocation import delegation_prompt

            try:
                prompt = await asyncio.to_thread(delegation_prompt, query, [agent_name], settings)
            except ValueError as exc:
                self._log(Text(str(exc), style=themed("warning")))
                return
            await self._stream_prompt(prompt)
            return

        # Plain prompt — send it to the agent as a single turn.
        await self._add_message(self._user_label(), "user", _user_message_body(text))
        # Surface any background jobs that finished since the last turn (the user
        # sees the clean prompt; the agent sees the note prepended).
        agent_text = text
        if self._pending_job_notes:
            notes = self._pending_job_notes
            self._pending_job_notes = []
            if block := pending_job_notes_block(notes):
                agent_text = f"[Background jobs finished since your last turn]\n{block}\n\n{text}"
        await self._stream_prompt(agent_text)

    @staticmethod
    def _parse_natural_launch_intent(text: str) -> tuple[str, str] | None:
        text = text.strip()
        match = re.search(
            r"\b(?:start|open|launch|create)\b.*\b(?:new\s+)?(?:nova\s+)?session\b.*\b(?:in|at)\b\s+(.+?)[?.!]?$",
            text,
            re.IGNORECASE,
        )
        if match:
            phrase = match.group(1).strip().rstrip("?.!")
            task = ""
            if re.search(r"\s+and\s+", phrase, re.IGNORECASE):
                phrase, task = re.split(r"\s+and\s+", phrase, maxsplit=1, flags=re.IGNORECASE)
        else:
            reverse = re.search(
                r"\b(?:open|start|launch|create)\s+(.+?)\s+(?:in|as)\s+"
                r"(?:a\s+)?(?:new\s+)?(?:nova\s+)?session\b(.*)$",
                text,
                re.IGNORECASE,
            )
            if not reverse:
                return None
            phrase, suffix = reverse.group(1).strip(), reverse.group(2).strip().rstrip("?.!")
            suffix = re.sub(
                r"^\s*,?\s*(?:connect|enable)\s+telegram\s*,?\s*",
                "",
                suffix,
                flags=re.IGNORECASE,
            )
            task = re.sub(r"^\s*(?:,?\s*and\s+)?", "", suffix, flags=re.IGNORECASE)
        phrase = re.sub(r"\s+project$", "", phrase, flags=re.IGNORECASE).strip()
        return (phrase, task.strip()) if phrase else None

    async def _stream_prompt(self, text: str, assistant_id: str | None = None) -> bool:
        """Run a single prompt through the agent and render its events.

        Serialized on the shared remote lock so local and remote turns never
        interleave on the same checkpointer thread.
        """
        self._set_home_visible(visible=False)
        # Remembered so a ContextOverflow can compact and re-send this exact
        # prompt rather than losing the user's message.
        self._last_user_prompt = text
        self._last_user_prompt_thread = self.session_state.thread_id
        turn_pane = getattr(self, "_active_pane", None)
        lock = getattr(self.session_state, "_remote_message_lock", None)
        self._reset_streaming()
        self._current_assistant_id = assistant_id
        self._turn_active = True
        if turn_pane is not None:
            from novacode_cli.remote.streaming import RemoteAnswerStream

            turn_pane.remote_snapshot = RemoteAnswerStream(None)
            turn_pane.remote_prompt = text if self._remote_msg is None else None
        self._turn_start = time.monotonic()
        if turn_pane is not None:
            turn_pane.status = "running"
            self._refresh_tabs()
        # New turn: drop the held phrases so it opens with fresh wording. They
        # stay put for the rest of the turn (see the sticky guard in _render).
        status_phrases.reset()
        self._set_status(status_phrases.status_line("thinking", sticky_phrase=True))
        turn_completed = False
        self._stream_turn_failed = False
        try:
            if self._remote_msg is None:
                await self._start_local_remote_stream(text)
            if lock is not None:
                async with lock:
                    await self._save_session(pending_prompt=text, task_status="interrupted")
                    await self._do_stream(text, assistant_id)
            else:
                await self._save_session(pending_prompt=text, task_status="interrupted")
                await self._do_stream(text, assistant_id)
            turn_completed = not self._stream_turn_failed
            self._avatar_react("happy")
        except asyncio.CancelledError:
            self._reset_streaming()
            mirrors = list(turn_pane.remote_mirrors.values()) if turn_pane is not None else []
            for _target, _status, answer in self._local_remote_streams + mirrors:
                answer.cancelled = True
            # A Ctrl+B detach surfaces as an ev.Cancelled event (handled with its
            # own "moved to background" note); only a real cancel reaches here.
            if not getattr(self, "_detach_cancelling", False):
                self._log(Text("Cancelled.", style=themed("warning")))
        except Exception as ex:  # noqa: BLE001
            self._avatar_react("confused")
            msg = str(ex).lower()
            mirrors = list(turn_pane.remote_mirrors.values()) if turn_pane is not None else []
            for _target, _status, answer in self._local_remote_streams + mirrors:
                answer.error = str(ex)
            if any(
                kw in msg
                for kw in ("429", "rate limit", "usage limit", "quota", "too many requests")
            ):
                self._log(Text("! Warning: Rate Limit / Quota Reached", style=themed("bold warning")))
                self._log(
                    Text(
                        "The model provider is rate-limiting requests or your usage limit is exhausted.",
                        style=themed("warning"),
                    )
                )
                self._log(Text(f"Detail: {ex}", style=themed("dim warning")))
            elif any(
                kw in msg for kw in ("401", "unauthorized", "api key", "auth", "forbidden", "403")
            ):
                self._log(Text("! Warning: Authentication / API Key Error", style=themed("bold warning")))
                self._log(
                    Text("Please verify your API keys or subscription status.", style=themed("warning"))
                )
                self._log(Text(f"Detail: {ex}", style=themed("dim warning")))
            else:
                self._log(Text(f"Error: {ex}", style=themed("error")))
        finally:
            await self._finish_remote_mirrors(turn_pane)
            await self._finish_local_remote_stream()
            self._turn_active = False
            if turn_pane is not None:
                turn_pane.status = "idle"
                self._refresh_tabs()
            if turn_pane is not None and turn_pane is not getattr(self, "_active_pane", None):
                turn_pane.state["_turn_active"] = False
            await self._save_session(pane=turn_pane)
            self._stop_foreground_subagents()
            self._detach_cancelling = False
            self._update_mode_badge()
            self._set_status("ready")
            self._clear_live_steers()
            # Safety net: clear the Nova review indicator if it's still showing
            # (e.g. a review triggered on the final turn never drained its
            # completion event).
            self._set_nova_indicator("")
        # Every entry point (plain prompts, skills and remote commands) must
        # perform the approval handoff. Do it before deferred commands or async
        # reports can start another exclusive turn and cancel this continuation.
        if turn_completed and getattr(self.session_state, "approved_plan_content", None):
            await self._maybe_run_approved_plan()
            # Queued async completions must not wait for the next user turn:
            # the plan path returned before the shared reschedule below.
            self._schedule_pending_async_report()
            return True
        # Refresh the per-category context breakdown from agent state, then
        # proactively manage the context window once the turn has settled.
        await self._update_context_breakdown()
        self._share_turn_end_reads(False)
        await self._check_context()
        # Run commands queued during the turn (as commands), then any deferred
        # prompts that weren't consumed as steers (and an Esc redirect, last).
        self._redirect_after_turn()
        await self._drain_deferred_commands()
        await self._drain_deferred_prompts()
        self._schedule_pending_async_report()
        return turn_completed

    async def _update_context_breakdown(self) -> None:
        """Recompute the context breakdown from agent state after a turn.

        The console renderer does this in its finalization step; without it the
        TUI's /context view and context warnings had no per-category detail.
        Best-effort — never blocks the turn on a state read.
        """
        tracker = self.token_tracker
        if tracker is None or not getattr(tracker, "model_name", None):
            return
        revision = tracker.context_revision
        thread_id = self.session_state.thread_id
        try:
            from novacode_cli.context import ContextManager
            from novacode_cli.context.history import effective_messages

            ag, _ = self._active_agent()
            config = {"configurable": {"thread_id": thread_id}}
            state = await self._read_state(ag, config)
            values = (state.values if state else None) or {}
            snapshot = values.get("_context_snapshot")
            if not isinstance(snapshot, dict):
                snapshot = None
            self._refresh_router_model_from_state(values)
            # Count what is sent: the same snip and collapse the model sees. Off
            # the loop: projection and snipping walk the whole history every turn.
            msgs, saved = await asyncio.to_thread(
                lambda: self._context_strategies(
                    effective_messages(values) if state else [], values
                )
            )
            # Off the loop: it can shell out to `ollama show`, which hangs
            # while the local daemon is busy (a 42s UI freeze was measured).
            model = self._routed_model_name or self.model_name or tracker.model_name
            # Tool schemas are part of every request, even before the first
            # user message and after compaction. Prefer what the active graph
            # binds (plan/init agents can differ), then the session's tools.
            from novacode_cli.ui.execution import _bound_tools

            tools = _bound_tools(ag) or getattr(self.session_state, "_tools", None)
            breakdown = await asyncio.to_thread(
                lambda: ContextManager(model).breakdown(msgs, tools=tools)
            )
            # The injected system prompt is not stored in graph messages.
            # Startup's measured baseline covers that prompt and memory.
            baseline = getattr(tracker, "baseline_context", 0)
            breakdown.system_prompt_tokens += baseline
            breakdown.total_tokens += baseline
            if snapshot and isinstance(snapshot.get("estimated_input_tokens"), int):
                # The request's measured system prompt (with the MCP section)
                # and tool schemas; only the conversation is scaled.
                breakdown = breakdown.anchored_to(snapshot)
                estimate = snapshot["estimated_input_tokens"]
                if estimate > 0 and breakdown.total_tokens != estimate:
                    breakdown = breakdown.scaled_to(estimate)
            from dataclasses import replace as _replace

            from novacode_cli.context.snapshot import (
                remember_system_tokens,
                remembered_system_tokens,
            )

            breakdown = _replace(breakdown, **saved)
            agent_key = str(getattr(self, "assistant_id", None) or "agent")
            measured = (snapshot or {}).get("estimated_system_tokens")
            if isinstance(measured, int) and measured > 0:
                await asyncio.to_thread(remember_system_tokens, agent_key, measured)
            elif not snapshot:
                # No request yet this session: the startup figure is the core
                # prompt alone. The last measured prompt (with the MCP list,
                # skills and memory injected per request) is the better guess.
                last = await asyncio.to_thread(remembered_system_tokens, agent_key)
                system = (
                    breakdown.system_prompt_tokens
                    + breakdown.user_memory_tokens
                    + breakdown.project_memory_tokens
                )
                if last > system:
                    breakdown = _replace(
                        breakdown,
                        system_prompt_tokens=breakdown.system_prompt_tokens + last - system,
                        total_tokens=breakdown.total_tokens + last - system,
                    )
            if (
                self.token_tracker is not tracker
                or self.session_state.thread_id != thread_id
                or tracker.context_revision != revision
            ):
                return
            tracker.apply_context_snapshot(snapshot)
            tracker.model_name = model
            tracker.context_window_size = breakdown.context_window_size
            tracker.set_breakdown(breakdown)
        except Exception:  # noqa: BLE001
            logger.debug("Could not rebuild /context metrics from session state", exc_info=True)
        # An idle status bar is not repainted by anything else: its CTX gauge kept
        # the startup baseline (prompt only, no tool schemas) while the footer,
        # which is on a refresh timer, showed the full count beside it.
        with suppress(Exception):  # not mounted yet, or mid-teardown
            self._refresh_usage_metrics()

        await self._maybe_warn_ollama_offload(tracker.model_name)

    @staticmethod
    def _context_strategies(messages: list, values: dict[str, Any]) -> tuple[list, dict[str, int]]:
        """Snip and collapse ``messages`` as the request does; what each saved."""
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.context.strategies import collapse_turns, snip_history

        config = NovaConfig()
        saved = {"snipped_tokens": 0, "collapsed_tokens": 0, "collapsed_turns": 0}
        if config.get("context_snip", True) is not False:
            messages, report = snip_history(messages)
            saved["snipped_tokens"] = report.chars // 4
        event = values.get("_collapse_event")
        boundary = event.get("boundary_id") if isinstance(event, dict) else None
        if boundary and config.get("context_collapse", True) is not False:
            messages, report = collapse_turns(messages, boundary)
            saved["collapsed_tokens"] = report.chars // 4
            saved["collapsed_turns"] = report.turns
        return messages, saved

    def _apply_route_event(self, data: dict[str, Any]) -> None:
        """Show this turn's routed model when it is chosen, not after the turn."""
        self._refresh_router_model_from_state({"model_route": data.get("route")})
        if data.get("reason"):
            self.notify(f"Router used the default route: {data['reason']}", timeout=4)

    def _refresh_router_model_from_state(self, state_values: dict[str, Any]) -> None:
        """Show the destination model selected by the latest router decision."""
        try:
            from novacode_cli.config.nova_config import NovaConfig

            config = NovaConfig()
            self._router_mode_enabled = config.get_router_enabled()
            if not self._router_mode_enabled:
                self._routed_model_name = None
            else:
                route_id = state_values.get("model_route")
                route = next(
                    (item for item in config.get_router_routes() if item.get("id") == route_id),
                    None,
                )
                self._routed_model_name = str(route.get("model")) if route else None
        except Exception:  # noqa: BLE001 — display refresh is best-effort
            pass
        if self.is_running:
            self._refresh_info_bar()

    async def _maybe_warn_ollama_offload(self, model_name: str | None) -> None:
        """Warn once if the loaded Ollama model is offloaded to CPU (slow).

        Skips cloud API models entirely. Probes `ollama ps` off the event loop;
        stays "unchecked" until the model is actually loaded so the advisory
        still fires on a later turn, then latches off.
        """
        if self._ollama_offload_checked or not model_name:
            return
        from novacode_cli.context._dynamic import is_ollama_cloud_model

        if model_name.lower().startswith(
            ("claude-", "gpt-", "gemini-", "o1", "o3", "o4")
        ) or is_ollama_cloud_model(model_name):
            # Cloud (API or Ollama-cloud) runs remotely — never offloads locally.
            self._ollama_offload_checked = True
            return
        try:
            from novacode_cli.context._dynamic import (
                check_ollama_offloading,
                get_ollama_runtime_info,
            )

            info = await asyncio.to_thread(get_ollama_runtime_info, model_name)
            if info is None:
                return  # not loaded yet — retry on a later turn
            self._ollama_offload_checked = True
            warning = await asyncio.to_thread(check_ollama_offloading, model_name)
            if warning:
                self._log(Text(f"! {warning}", style=themed("bold warning")))
        except Exception:  # noqa: BLE001
            self._ollama_offload_checked = True

    def _clear_live_steers(self) -> None:
        """Drop transient live-steer instructions added during the turn.

        Unconsumed steers (the agent finished before the middleware could
        inject them) are saved to ``_deferred_prompts`` so they can be
        dispatched as a fresh turn rather than silently vanishing.
        """
        if not self._live_steers:
            return
        instrs = getattr(self.session_state, "steering_instructions", None) or []
        for si in self._live_steers:
            # If the middleware never delivered this steer, requeue it.
            if not si.consumed:
                self._deferred_prompts.append(si.instruction)
            try:
                instrs.remove(si)
            except ValueError:
                pass
        self._live_steers.clear()

    async def _drain_deferred_commands(self) -> None:
        """Run slash/bash commands that were queued during the turn — as actual
        commands (routing like _dispatch), not as agent messages."""
        while self._deferred_commands:
            cmd = self._deferred_commands.pop(0)
            self._log(Text(f"↳ Running queued command: {cmd}", style=themed("italic success")))
            low = cmd.strip().lower()
            if low in _EXIT_COMMANDS:
                await self.action_quit()
                return
            if cmd.startswith("!"):
                await self._run_bash(cmd)
            elif cmd.startswith("/"):
                await self._run_slash(cmd)

    async def _drain_deferred_prompts(self) -> None:
        """Dispatch prompts that were queued during the previous turn.

        Called after ``_stream_prompt`` finishes. Each deferred prompt is
        shown as a user message and run through the agent as a new turn,
        giving the user seamless "send while busy" behaviour.
        """
        while self._deferred_prompts:
            prompt = self._deferred_prompts.pop(0)
            self._log(
                Text(
                    f"↗ Processing queued message: {prompt}",
                    style=themed("italic success"),
                )
            )
            await self._add_message(self._user_label(), "user", _user_message_body(prompt))
            await self._stream_prompt(prompt)

    async def _check_context(self) -> None:
        """Warn (and optionally auto-compact) as the context window fills up.

        The TUI previously showed ctx% passively but never nudged — so a long
        session could silently approach the model's limit and then error. Here we
        warn once at the warning threshold and, at critical, auto-compact to
        avoid a hard overflow on the next turn.
        """
        if self.token_tracker is None:
            return
        try:
            bd = self.token_tracker.get_breakdown()
        except Exception:  # noqa: BLE001
            return
        if not bd:
            return
        pct = getattr(bd, "usage_percentage", 0.0)
        # Policy lives in novacode_cli/context/pressure.py so the Rich REPL and
        # this TUI cannot drift. Auto-compact fires at AUTO_COMPACT_THRESHOLD
        # (0.82), deliberately below deepagents' 0.85 summarization backstop, so
        # Nova's own compaction wins the race and the library only catches
        # mid-turn overflow.
        from novacode_cli.context import PressureAction, assess_pressure

        decision = assess_pressure(
            pct,
            compacted_last_turn=getattr(self, "_compacted_last_turn", False),
            auto_compact_enabled=self._auto_compact,
            context_window=getattr(bd, "context_window_size", 0) or 0,
        )
        self._compacted_last_turn = decision.compacted_last_turn

        if decision.disable_auto_compact:
            self._auto_compact = False

        if decision.action is PressureAction.COMPACT:
            self._log(Text(f"! {decision.reason}", style=themed("bold error")))
            await self._run_compact("")
            self._compacted_last_turn = True
            # Floor: if compaction couldn't get us back under the critical line,
            # further auto-compaction is futile (the summary itself is near the
            # window — usually a too-small model). Stop the per-turn loop and
            # tell the user how to recover.
            try:
                bd2 = self.token_tracker.get_breakdown()
            except Exception:  # noqa: BLE001
                bd2 = None
            if bd2 is not None:
                from novacode_cli.context import post_compaction_still_critical

                after = post_compaction_still_critical(
                    getattr(bd2, "usage_percentage", 0.0),
                    auto_compact_enabled=self._auto_compact,
                    context_window=getattr(bd2, "context_window_size", 0) or 0,
                )
                if after.disable_auto_compact:
                    self._auto_compact = False
                    self._log(Text(f"! {after.reason}", style=themed("bold error")))
            self._ctx_warned = True
        elif decision.action is PressureAction.WARN:
            if decision.disable_auto_compact or not self._auto_compact:
                # Critical-but-disabled: the user must act. Always shown.
                self._log(Text(f"! {decision.reason}", style=themed("bold error")))
            elif not self._ctx_warned:
                self._log(Text(f"! {decision.reason}", style=themed("warning")))
            self._ctx_warned = True
        else:
            # Dropped back below the warning line (e.g. after /compact) — re-arm.
            self._ctx_warned = False
            self._compacted_last_turn = False

    async def _do_stream(self, text: str, assistant_id: str | None = None) -> None:
        from novacode_cli.agent_stream import run_agent_stream
        from novacode_cli.agents.invocation import refresh_definitions
        from novacode_cli.input_utils import parse_file_mentions
        from novacode_cli.sessions.gateway import session_events

        self.agent, self.backend = await refresh_definitions(
            self.agent, self.backend, self.session_state
        )
        if "@" in text:
            _, files = await asyncio.to_thread(parse_file_mentions, text)
            if files:
                self._log(
                    Text("Referenced files: " + ", ".join(path.name for path in files), style="dim")
                )
        ag, backend = self._active_agent()
        aid = assistant_id or self.assistant_id
        commands, prompts, steers = (
            self._deferred_commands,
            self._deferred_prompts,
            self._live_steers,
        )

        def can_continue_goal() -> bool:
            return not commands and not prompts and all(steer.consumed for steer in steers)

        async for e in session_events(
            run_agent_stream(
                text,
                ag,
                aid,
                self.session_state,
                backend=backend,
                image_tracker=self.image_tracker,
                seen_message_ids=self._seen,
                can_continue=can_continue_goal,
            ),
            self._session_messaging().gateway("root"),
        ):
            # Through _deliver, not _render directly: if the user switches tabs
            # mid-turn, this turn's events must keep going to the ROOT pane
            # rather than into whichever pane is now on screen.
            if isinstance(e, (ev.Cancelled, ev.Error)):
                self._stream_turn_failed = True
            await self._deliver(getattr(self, "_root_pane", None), e)

    @work(group="remote")
    async def _remote_consumer(self) -> None:
        """Render remote (Discord/Telegram) prompts in the TUI and reply back.

        Mirrors the legacy remote processor but streams through the TUI instead
        of the console. Turn serialization is handled by ``_stream_prompt``'s
        lock (shared with local input)."""
        import asyncio

        from novacode_cli.remote.processor import _extract_response, is_stop_command, redirect_text

        queue = self._remote_owner_state()._remote_message_queue
        while True:
            try:
                msg = await queue.get()
            except asyncio.CancelledError:
                return
            try:
                if await self._remote_route(msg):
                    queue.task_done()
                    continue
                # The main session runs in this process and streams into the
                # visible tab: bring it on screen before its turn starts.
                root = getattr(self, "_root_pane", None)
                if root is not None and getattr(self, "_active_pane", root) is not root:
                    await self._switch_to(root)
                lock = getattr(self.session_state, "_remote_message_lock", None)
                if self._turn_active or (lock is not None and lock.locked()):
                    if getattr(msg, "images", None):
                        await self._defer_remote_image_turn(msg, queue)
                        continue
                    try:
                        # Log it in the TUI transcript so the local user sees it
                        await self._add_message(
                            Text(
                                f"↗ {msg.user_name} ({msg.platform.value})",
                                style=themed("bold primary"),
                            ),
                            "user",
                            self._remote_user_body(msg),
                        )
                        # Treat as steer / question response
                        if (
                            self._remote_question_future is not None
                            and not self._remote_question_future.done()
                            and not (getattr(msg, "text", "") or "").lstrip().startswith("/")
                        ):
                            react_fn = getattr(msg, "react_fn", None)
                            if react_fn is not None:
                                try:
                                    await react_fn("📥")
                                except Exception:
                                    pass
                            self._remote_question_future.set_result(msg)
                            continue

                        text = (getattr(msg, "text", "") or "").strip()
                        low = text.lower()
                        redirect = redirect_text(text)
                        if redirect is not None:
                            reply_fn = getattr(msg, "reply_fn", None)
                            if not redirect:
                                if reply_fn is not None:
                                    with suppress(Exception):
                                        await reply_fn("Usage: /redirect <what to do instead>")
                                continue
                            # As Esc with text in the box: the message runs next.
                            self._redirect_prompt = redirect
                            await self._stop_main_turn()
                            if reply_fn is not None:
                                with suppress(Exception):
                                    await reply_fn(f"↪ Stopping the current task; next: {redirect}")
                            continue
                        if is_stop_command(text):
                            stopped = await self._stop_main_turn()
                            reply_fn = getattr(msg, "reply_fn", None)
                            if reply_fn is not None:
                                with suppress(Exception):
                                    await reply_fn(
                                        "⏹ Stopped." if stopped else "Nothing is running."
                                    )
                            continue
                        if (low.split(maxsplit=1) or [""])[0].replace("_", "-") == "/auto-approve":
                            await msg.reply_fn(await self._set_auto_approve(text))
                            continue
                        if low.startswith("/steer"):
                            # Same subcommand handling as TUI-native mid-turn
                            # /steer (add/list/clear); a bare rule becomes a
                            # standing instruction, not a one-shot live steer.
                            await self._run_steer(text)
                            continue
                        elif text.startswith("/"):
                            await self._defer_remote_slash(msg, queue)
                            continue
                        if not text:
                            continue

                        self._add_live_steer(text)
                        react_fn = getattr(msg, "react_fn", None)
                        reply_fn = getattr(msg, "reply_fn", None)
                        if react_fn is not None:
                            try:
                                await react_fn("↗")
                            except Exception:
                                pass
                        elif reply_fn is not None:
                            try:
                                await reply_fn(f"↗ Added to the running task: {text}")
                            except Exception:
                                pass
                    except Exception as ex:
                        self._log(Text(f"Steer error: {ex}", style=themed("error")))
                    finally:
                        queue.task_done()
                    continue
                await self._add_message(
                    Text(
                        f"↗ {msg.user_name} ({msg.platform.value})",
                        style=themed("bold primary"),
                    ),
                    "user",
                    self._remote_user_body(msg),
                )
                # A remote sender inherits the user's approval preference.
                config = {"configurable": {"thread_id": self.session_state.thread_id}}
                typing_task: "asyncio.Task | None" = None
                try:
                    self._remote_msg = msg
                    self._remote_activity = []  # tool/subagent names for the status
                    self._remote_status = None
                    self._remote_answer = None
                    self._remote_react("🤔")  # acknowledge: thinking
                    # Keep the "typing…" indicator alive for the whole turn so it
                    # reads like a person typing, then sends a message (the platform
                    # indicator only lasts ~10s, so it must be re-triggered).
                    if msg.typing_fn is not None:

                        async def _typing_loop(typing_fn=msg.typing_fn) -> None:
                            try:
                                while True:
                                    await typing_fn()
                                    await asyncio.sleep(8)
                            except asyncio.CancelledError:
                                return

                        typing_task = asyncio.create_task(_typing_loop())

                    # Slash commands from chat: handle the remote-safe subset
                    # directly (info/toggles/conversation), stream skills as a
                    # turn, and decline interactive/local-only ones.
                    prompt_text = msg.text.strip()
                    slash_reply: str | None = None
                    if prompt_text.startswith("/") and not getattr(msg, "images", None):
                        slash_reply, resolved = await self._remote_slash(prompt_text)
                        if resolved is not None:
                            prompt_text = resolved  # e.g. a resolved skill prompt

                    if slash_reply is not None:
                        # Command fully handled — reply directly, no agent turn.
                        try:
                            await msg.reply_fn(slash_reply)
                        except Exception:  # noqa: BLE001
                            pass
                        self._remote_react("✅")
                    else:
                        from novacode_cli.remote.images import attach_images

                        self.image_tracker = attach_images(
                            self.image_tracker, getattr(msg, "images", [])
                        )
                        pre = await self.agent.aget_state(config)
                        pre_count = len(pre.values.get("messages", [])) if pre else 0
                        # A compact status line edits in place to show live tool/
                        # subagent activity (condensed counts) — SEPARATE from the
                        # answer, which is sent as a fresh chat message below.
                        if getattr(msg, "edit_fn", None) is not None:
                            from novacode_cli.remote.status import RemoteStatusLine

                            self._remote_status = RemoteStatusLine(
                                msg.edit_fn,
                                label=self._remote_label(None),
                                send_fn=getattr(msg, "reply_fn", None),
                            )
                            self._remote_status.start()
                        if getattr(msg, "answer_edit_fn", None) is not None:
                            from novacode_cli.remote.streaming import RemoteAnswerStream

                            self._remote_answer = RemoteAnswerStream(msg.answer_edit_fn)
                            self._remote_answer.start()
                        # While the turn runs, drain further remote messages as
                        # live steers so the user can "add to the previous prompt".
                        steer_drain = asyncio.create_task(self._remote_steer_drain(queue))

                        async def _run_remote_turn() -> None:
                            if isinstance(prompt_text, str):
                                await self._stream_prompt(prompt_text)
                            elif callable(prompt_text):
                                import inspect

                                if inspect.iscoroutinefunction(prompt_text):
                                    await prompt_text()
                                else:
                                    res = prompt_text()
                                    if inspect.iscoroutine(res):
                                        await res

                        # Run the turn as its OWN task so escape can cancel it.
                        # This consumer lives in the "remote" worker group, which
                        # action_cancel_turn deliberately does not touch —
                        # cancelling the group would tear down the message loop
                        # and silently detach the bridge. Without a separate
                        # handle there was nothing escape could cancel, so a
                        # turn started from Telegram/Discord ignored the key.
                        turn_task = asyncio.create_task(_run_remote_turn())
                        self._remote_turn_task = turn_task
                        try:
                            await turn_task
                        finally:
                            self._remote_turn_task = None
                            steer_drain.cancel()
                            try:
                                await steer_drain
                            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                                pass
                        # Settle the status line to a done-summary, then send the
                        # answer as its own message (no footer — the status carries
                        # the tool/subagent summary).
                        if self._remote_status is not None:
                            answer = self._remote_answer
                            await self._remote_status.finalize(
                                outcome="failed"
                                if answer and answer.error
                                else "stopped"
                                if answer and answer.cancelled
                                else "done"
                            )
                        post_config = {
                            "configurable": {"thread_id": self._remote_owner_state().thread_id}
                        }
                        if post_config != config:
                            pre_count = 0
                        post = await self.agent.aget_state(post_config)
                        reply = _extract_response(post, pre_count) or "✅ Task completed."
                        if self._remote_label(None):
                            reply = f"**[main]** {reply}"
                        try:
                            streamed = (
                                await self._remote_answer.finalize(reply)
                                if self._remote_answer is not None
                                else False
                            )
                            if not streamed:
                                await msg.reply_fn(reply)
                        except Exception:  # noqa: BLE001
                            pass
                        self._remote_react("✅")
                finally:
                    if self._remote_status is not None:
                        await self._remote_status.finalize(outcome="stopped")
                    if self._remote_answer is not None and not self._remote_answer.closed:
                        self._remote_answer.cancelled = True
                        await self._remote_answer.finalize()
                    self._remote_msg = None
                    self._remote_status = None
                    self._remote_answer = None
                    if typing_task is not None:
                        typing_task.cancel()
                        try:
                            await typing_task
                        except (asyncio.CancelledError, Exception):  # noqa: BLE001
                            pass
            except asyncio.CancelledError:
                self._log(Text("Remote turn cancelled.", style=themed("warning")))
            except Exception as ex:  # noqa: BLE001
                self._log(Text(f"Remote error: {ex}", style=themed("error")))
                self._remote_react("❌", msg)
            finally:
                with suppress(ValueError):
                    queue.task_done()

    def _remote_help_text(self) -> str:
        """Plain-text help listing the commands that work over a remote chat."""
        commands = "\n".join(f"• /{name} — {spec.help}" for name, spec in TUI_COMMANDS.items())
        return (
            commands + "\n\n"
            "Panels: /choose N, /set N value, /input N value (submit), /panel, /back.\n"
            "Remote commands:\n"
            "• /help — this list\n"
            "• /context (/tokens, /cost) — context window usage\n"
            "• /model — choose a model\n"
            "• /clear — reset the conversation\n"
            "• /compact — summarize & free up context\n"
            "• /save — save the session\n"
            "• /verbose — toggle settings\n"
            "• /ingest <path> — ingest a raw source into the wiki\n"
            "• /ask <question> — ask with wiki context\n"
            "• /wiki — show Obsidian LLM Wiki browser\n"
            "• /research <query> — launch multi-agent research swarm\n"
            "• /ralph <task> — run autonomously (looping mode)\n"
            "• /evolution — view self-evolution logs\n"
            "• /dream — maintain the memory wiki and consolidate lessons\n"
            "• /<skill> (e.g. /graphify) — run a skill\n"
            "Sessions (several at once):\n"
            "• /tabs — list sessions · /tab — choose a project and start one\n"
            "• /tab close — choose a running session tab to close\n"
            "• /use <name> — where plain messages go (main = the first one)\n"
            "• @name <text> — send to one session, or reply to its message\n"
            "• In a group with Topics on, each session gets its own topic\n"
            "Anything without a leading / is sent to the agent. "
            "Interactive panels show numbered choices in this chat."
        )

    async def _remote_slash(self, text: str) -> "tuple[str | None, Any]":
        """Route a slash command arriving from Discord/Telegram.

        Returns ``(reply_text, stream_prompt_or_callable)``:
          * ``(str, None)`` — send this text back; no agent turn.
          * ``(None, str)`` — stream this prompt as an agent turn (skills).
          * ``(None, callable)`` — execute this coroutine/callable in the turn context.
        Interactive commands expose their normal panels as scoped chat choices.
        """
        parts = text[1:].split(maxsplit=1)
        cmd = parts[0].lower() if parts else ""
        cmd = cmd.split("@", 1)[0]
        # Telegram permits underscores rather than hyphens in its native menu.
        kebab = cmd.replace("_", "-")
        if cmd not in TUI_COMMANDS and cmd not in self._plugin_commands:
            if kebab in TUI_COMMANDS or kebab in self._plugin_commands:
                cmd = kebab
        cmd = _TUI_COMMAND_ALIASES.get(cmd, cmd)
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("help", "?", "commands"):
            return self._remote_help_text(), None
        if cmd in ("stop", "cancel"):
            return "Nothing is running.", None
        if cmd == "auto-approve":
            return await self._set_auto_approve(text), None
        if cmd == "redirect":  # nothing to interrupt: just the message
            return ("Usage: /redirect <what to do instead>", None) if not arg else (None, arg)
        if cmd in ("tokens", "context", "cost") and not arg:
            try:
                return self._token_text().plain, None
            except Exception:  # noqa: BLE001
                return "(token usage unavailable)", None
        if cmd == "context" and arg.startswith("recovery"):
            from novacode_cli.context.archives import handle_recovery_command

            agent, _ = self._active_agent()
            result, restored = await handle_recovery_command(
                arg[len("recovery") :].strip(),
                agent=agent,
                thread=self.session_state.thread_id,
            )
            if restored:
                self.session_state.thread_id = restored
            return result, None
        if cmd == "verbose":
            new = self.session_state.toggle_verbose()
            return f"Verbose mode {'on' if new else 'off'}.", None
        if cmd == "clear":
            await self._run_clear()
            return "✅ Conversation cleared.", None
        if cmd == "compact":
            await self._run_compact("")
            return "✅ Context compacted.", None
        if cmd == "save":
            await self._run_save()
            return "✅ Session saved.", None
        if cmd == "steer":
            text = arg.strip()
            if text.lower() in ("clear", "reset", "off"):
                self._clear_live_steers()
                return "✅ Steering cleared.", None
            if not text:
                return (
                    "Usage: /steer <instruction> — extra guidance the agent "
                    "follows on its next step (and a running turn picks up now).",
                    None,
                )
            self._add_live_steer(text)
            return f"↗ Steering added: {text}", None

        if cmd == "ingest":
            from novacode_cli.wiki.ingest import IngestEngine

            try:
                engine = IngestEngine()
                if not arg:
                    # Auto-discover the local wiki's Clipping/ + raw/ contents.
                    sources = engine.list_raw_sources()
                    if sources:
                        listing = "\n".join(f"  • {s}" for s in sources)
                        return (
                            "Usage: /ingest <path> (filename found anywhere in "
                            f"Clipping/ or raw/)\nAvailable sources:\n{listing}",
                            None,
                        )
                    return (
                        "No sources yet — save web clips into "
                        f"{engine._mgr.root / 'Clippings'} first.",
                        None,
                    )
                # Resolve the source (Clipping/ or raw/), then stream as a turn.
                source_full = engine.resolve_source(arg)
                rel = source_full.relative_to(engine._mgr.root).as_posix()
                # Off the loop: resolving and reading a source can touch a large
                # file, and this runs while the transcript is live.
                source_content = await asyncio.to_thread(
                    lambda: source_full.read_text(encoding="utf-8")
                )
                prompt = (
                    "Please analyze this source and create a wiki page at "
                    "/.nova/wiki/ for it.\n\n"
                    f"Source ({rel}):\n```\n{source_content[:8000]}\n```"
                )
                return None, prompt
            except (FileNotFoundError, ValueError) as ex:
                return f"Error: {ex}", None
            except Exception as ex:  # noqa: BLE001
                return f"/ingest error: {ex}", None

        if cmd == "ask":
            if not arg:
                return "Usage: /ask <question>", None
            # Search wiki and prepend context
            from novacode_cli.wiki.ask import WikiAskEngine

            try:
                engine = WikiAskEngine()
                prompt = await engine.build_prompt(arg)
                return None, prompt
            except Exception as ex:  # noqa: BLE001
                return f"/ask error: {ex}", None

        if cmd == "research":
            from novacode_cli.commands.research_handler import handle_research_command

            if not arg:
                with _rich_console.capture() as cap:
                    await handle_research_command(
                        self.agent, self.session_state, self.token_tracker, cmd_args=None
                    )
                out = Text.from_ansi(cap.get()).plain.strip()
                return out, None

            from novacode_cli.commands.research_handler import (
                _parse_args,
                _MODE_AGENTS,
                _MODE_DESCRIPTIONS,
            )

            mode, query, agent_count, fast_mode = _parse_args(arg)
            if not query:
                return (
                    f"Error: no research query provided.\nUsage: /research {mode} <your question>",
                    None,
                )

            async def run_res(msg_obj=self._remote_msg):
                self._log(
                    Text(
                        f"↗ Remote ({msg_obj.platform.value if msg_obj else 'Remote'}) "
                        f"triggered research swarm: {query}",
                        style=themed("bold primary"),
                    )
                )
                base_agents = _MODE_AGENTS[mode]
                agents = (base_agents * ((agent_count // len(base_agents)) + 1))[:agent_count]
                base_dir = Path(".nova") / "research"
                try:
                    base_dir.mkdir(parents=True, exist_ok=True)
                except Exception:
                    pass

                conversation_context = ""
                try:
                    from novacode_cli.context import ContextManager

                    conversation_context = await ContextManager().digest(
                        self.agent, self.session_state.thread_id
                    )
                except Exception:
                    pass

                prompt = render_template(
                    "research_swarm.jinja",
                    research_query=query,
                    mode=mode,
                    mode_description=_MODE_DESCRIPTIONS[mode],
                    agent_count=agent_count,
                    agents=agents,
                    base_dir=base_dir.as_posix(),
                    fast_mode=fast_mode,
                    conversation_context=conversation_context,
                )

                reply_msg = f"🔬 Starting research swarm (mode: {mode}, agents: {agent_count})..."
                if fast_mode:
                    reply_msg += " (fast mode)"
                if msg_obj is not None:
                    try:
                        await msg_obj.reply_fn(reply_msg)
                    except Exception:
                        pass
                await self._tui_execute_fn(
                    prompt,
                    self.agent,
                    "dora",
                    self.session_state,
                    self.token_tracker,
                    self.backend,
                )

            return None, run_res

        if cmd == "evolution":

            async def run_evo(msg_obj=self._remote_msg):
                lines = []

                def _emit(m=""):
                    if m:
                        lines.append(m)

                from novacode_cli.commands.evolution_handler import handle_evolution_command

                await handle_evolution_command(emit=_emit)
                text_out = "\n".join(lines)
                plain = Text.from_markup(text_out).plain.strip()
                if msg_obj is not None:
                    try:
                        await msg_obj.reply_fn(plain or "No evolution logs yet.")
                    except Exception:
                        pass

            return None, run_evo

        if cmd == "dream":

            async def run_dream(msg_obj=self._remote_msg):
                status_lines = []

                def _emit(m=""):
                    if m:
                        status_lines.append(m)

                from novacode_cli.commands.dream_handler import handle_dream_command

                result = await handle_dream_command(
                    self.session_state, self.assistant_id, emit=_emit
                )
                if status_lines and msg_obj is not None:
                    plain = Text.from_markup("\n".join(status_lines)).plain.strip()
                    try:
                        await msg_obj.reply_fn(plain)
                    except Exception:
                        pass
                if isinstance(result, str) and result.strip():
                    report = await self._stream_dream_prompt(result)
                    if report and msg_obj is not None:
                        try:
                            await msg_obj.reply_fn(report)
                        except Exception:
                            pass

            return None, run_dream

        if cmd == "ralph":
            # For --status, it's fast, so return directly
            if arg.strip() == "--status":
                lines = []

                def _emit(m=""):
                    if m:
                        lines.append(m)

                from novacode_cli.commands.ralph_handler import handle_ralph_status

                await handle_ralph_status(self.session_state, emit=_emit)
                text_out = "\n".join(lines)
                plain = Text.from_markup(text_out).plain
                return plain, None

            # For running ralph task, run it in the turn context
            async def run_ralph(msg_obj=self._remote_msg):
                self._log(
                    Text(
                        f"↗ Remote ({msg_obj.platform.value if msg_obj else 'Remote'}) "
                        f"triggered autonomous Ralph run: {arg or '(resume)'}",
                        style=themed("bold primary"),
                    )
                )

                lines = []

                def _emit_remote(message: str = "") -> None:
                    if message:
                        lines.append(Text.from_markup(message).plain)

                from novacode_cli.commands.ralph_handler import handle_ralph_command

                parts = text.split(maxsplit=1)
                ralph_args = parts[1].strip() if len(parts) > 1 else ""

                await handle_ralph_command(
                    self.agent,
                    self.session_state,
                    self.assistant_id,
                    self.token_tracker,
                    ralph_args or None,
                    execute_fn=self._tui_ralph_execute,
                    emit=_emit_remote,
                )
                if lines and msg_obj is not None:
                    await msg_obj.reply_fn("\n".join(lines))

            return None, run_ralph

        harness = getattr(self, "_ui_harness", None)
        if (
            cmd in TUI_COMMANDS
            or cmd in self._plugin_commands
            or cmd == "ui"
            or (harness is not None and cmd in harness.applied.commands)
        ):

            async def run_command():
                await self._run_remote_command(f"/{cmd}" + (f" {arg}" if arg else ""))

            return None, run_command

        # Otherwise treat it as a skill: /skill:<name> or a bare /<name>.
        skill_name = cmd[len("skill:") :] if cmd.startswith("skill:") else cmd
        if skill_name:
            try:
                from novacode_cli.commands.skill_invoke import _try_skill_invocation

                skill = await _try_skill_invocation(
                    skill_name, arg or None, self.session_state, self.assistant_id
                )
            except Exception as ex:  # noqa: BLE001
                return f"❌ /{cmd} failed: {ex}", None
            if skill is not None:
                return None, skill.pinned_prompt or skill.prompt

        return (
            f"Unknown command: /{cmd}. Send /help for what works over remote.",
            None,
        )

    async def _run_remote_command(self, text: str) -> None:
        """Execute the normal TUI handler and expose its output/panels in chat."""
        from novacode_cli.remote.command_ui import RemoteCommandPanel, command_output, plain

        msg = self._remote_msg
        if msg is None:
            return
        previous = getattr(self, "_remote_command_panel", None)
        if previous is not None:
            await previous.close(dismiss=True)
        panel = self._remote_command_panel = RemoteCommandPanel(self, msg)
        output = []
        token = command_output.set(output)
        panel.start()
        try:
            await self._run_slash(text)
        except BaseException:
            await panel.close(dismiss=True)
            raise
        finally:
            command_output.reset(token)
        try:
            if output:
                body = "\n\n".join(plain(item) for item in output)
                for offset in range(0, len(body), 3500):
                    await asyncio.wait_for(msg.reply_fn(body[offset : offset + 3500]), 15)
            if self.screen is panel.original:
                await panel.close()
            elif not panel.closed and self.screen is not panel.current:
                await panel.refresh()
        except BaseException:
            await panel.close(dismiss=True)
            raise

    async def _run_bash(self, text: str) -> None:
        """Stream ``!cmd`` in chat or open ``!!cmd`` in a terminal view."""
        if getattr(self.session_state, "browser_mode_enabled", False):
            self.notify("Switch Browser Mode off before running a shell command.")
            return
        terminal_view = text.startswith("!!")
        cmd = text[2 if terminal_view else 1 :].strip()
        if not cmd:
            return
        self._set_home_visible(visible=False)
        self._bg_job_count += 1
        if terminal_view:
            self._pty_shell_worker(cmd, self._bg_job_count)
        else:
            self._bg_shell_worker(cmd, self._bg_job_count, foreground=True)

    @work(group="bgshell")
    async def _pty_shell_worker(self, cmd: str, job_id: int) -> None:  # noqa: PLR0915
        """Run a shell command with a real TTY in its own TUI screen."""
        from novacode_cli.config.config import settings
        from novacode_cli.process_manager import ProcessInfo, ProcessManager, ProcessStatus
        from novacode_cli.shell import jobs as shell_jobs
        from novacode_cli.shell.middleware import ShellMiddleware
        from novacode_cli.ui.pty_shell import PtyShell

        try:
            from novacode_cli.tui.terminal_view import InlineTerminal, TerminalCommandScreen
        except ImportError as exc:
            if exc.name == "pyte":
                from novacode_cli.install_commands import install_command

                message = (
                    f"Interactive terminal needs pyte. Install it with: "
                    f"{install_command(['pyte'])}, then restart Nova."
                )
            else:
                message = f"Interactive terminal unavailable: {exc}"
            self._log(Text(message, style=themed("error")))
            return

        cwd = settings.get_workspace_root()
        session: PtyShell | None = None

        def send(keys: str) -> None:
            if session is not None and session.returncode is None:
                with contextlib.suppress(OSError, EOFError):
                    session.write(keys)

        columns = max(40, min(160, self.size.width - 8))
        rows = max(4, self.size.height - 7)
        hint = Static(classes="bash-inline-hint")
        terminal_state = "RUNNING"
        last_view: tuple[int, int, str] | None = None

        def update_hint(offset: int, total: int) -> None:
            nonlocal last_view
            state = (offset, total, terminal_state)
            if state == last_view:
                return
            last_view = state
            view = f"HISTORY ↑{offset}/{total}" if offset else "LIVE"
            details = (
                "Wheel: scroll · Ctrl+G or Shift+Tab: chat"
                if terminal_state == "RUNNING"
                else "Wheel: scroll output · Ctrl+G: chat"
            )
            state_style = {
                "RUNNING": themed("bold warning"),
                "DONE": themed("bold success"),
                "FAILED": themed("bold error"),
            }
            status = Text(terminal_state, style=state_style[terminal_state])
            status.append(f"  {view}", style=themed("bold primary") if offset else themed("bold success"))
            status.append(f"  ·  {details}")
            hint.update(status)

        terminal_screen: TerminalCommandScreen | None = None

        def return_to_chat() -> None:
            if terminal_screen is not None and self.screen is terminal_screen:
                self.pop_screen()
                self.query_one("#prompt", PromptInput).focus()

        terminal = InlineTerminal(
            send,
            columns=columns,
            rows=rows,
            on_view_change=update_hint,
            return_to_chat=return_to_chat,
        )
        short = (
            cmd if len(cmd) <= _PTY_COMMAND_LABEL_MAX else cmd[: _PTY_COMMAND_LABEL_MAX - 3] + "…"
        )
        prefix = "!!"
        head = Static(
            Text(f"{prefix} {short}   starting", style=themed("bold warning")), classes="bash-inline-head"
        )
        update_hint(0, 0)
        terminal_screen = TerminalCommandScreen(head, terminal, hint)
        self.push_screen(terminal_screen)

        try:
            session = await PtyShell.spawn(cmd, cwd, rows=rows, columns=columns)
        except Exception as exc:  # noqa: BLE001 — surface spawn failure in the card
            head.update(Text(f"{prefix} {short}   failed to start", style=themed("bold error")))
            terminal.update(Text(str(exc), style=themed("error")))
            terminal_state = "FAILED"
            update_hint(*terminal.view_position)
            self._queue_pending_job_note(f"Interactive command failed to start: {cmd[:500]}. {exc}")
            return

        info = ProcessInfo(
            pid=session.pid,
            name=f"bg-{job_id}",
            command=cmd,
            status=ProcessStatus.RUNNING,
            working_dir=str(cwd),
            _process=session,
        )
        ProcessManager.get_instance().register_process(info)
        job = shell_jobs.get_registry().add(cmd, "tui-shell", None)
        shell_jobs.get_registry().attach_pid(job.id, session.pid)
        self._queue_pending_job_note(
            f"Interactive command {job.task_id} started: {cmd[:500]}. "
            f"Read its output with get_task_logs('{job.task_id}')."
        )
        head.update(Text(f"{prefix} {short}   running · {job.task_id}", style=themed("bold warning")))
        last_screen = ""
        exit_code: int | None = None

        async def monitor_kill() -> None:
            while session is not None and session.returncode is None:
                if job.kill.is_set():
                    await ShellMiddleware._terminate_tree(session, grace=0)
                    if session.returncode is None:
                        session.kill()
                    return
                await asyncio.sleep(0.1)

        monitor = asyncio.create_task(monitor_kill())
        try:
            while True:
                if job.kill.is_set():
                    break
                chunk = await session.read()
                if chunk is None:
                    continue
                if not chunk:
                    break
                if len(chunk) > 2048:
                    # pyte parses cell-by-cell in Python. Keep large bursts off
                    # Textual's event loop so input and task controls still run.
                    await asyncio.to_thread(terminal.parse, chunk)
                    terminal.schedule_repaint()
                else:
                    terminal.feed(chunk)
                screen = terminal.snapshot()
                if screen and screen != last_screen:
                    # Screen snapshots preserve the choices shown by programs
                    # that redraw with cursor movement rather than newlines.
                    shell_jobs.get_registry().append_log(job.id, screen[-2000:] + "\n")
                    last_screen = screen
                await asyncio.sleep(0)
            exit_code = session.returncode if job.kill.is_set() else await session.wait()
        except asyncio.CancelledError:
            await asyncio.shield(ShellMiddleware._terminate_tree(session, grace=0))
            with contextlib.suppress(Exception):
                exit_code = await asyncio.wait_for(session.wait(), timeout=2)
            shell_jobs.get_registry().mark_terminated(job.id, exit_code)
            head.update(Text(f"{prefix} {short}   cancelled", style=themed("bold error")))
            self._queue_pending_job_note(
                f"Interactive command {job.task_id} was cancelled: {cmd[:500]}. "
                f"Last screen:\n{terminal.snapshot()[-_BG_REPORT_MAX_CHARS:] or '(no output)'}"
            )
            raise
        except Exception as exc:  # noqa: BLE001 — a reader failure is a task failure
            shell_jobs.get_registry().append_log(job.id, f"Terminal read failed: {exc}\n")
            await ShellMiddleware._terminate_tree(session, grace=0)
            exit_code = 1
        finally:
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
            ProcessManager.get_instance().unregister_process(info.pid)
            session.close()
            terminal_state = "DONE" if exit_code == 0 else "FAILED"
            update_hint(*terminal.view_position)

        if job.kill.is_set():
            shell_jobs.get_registry().mark_terminated(job.id, exit_code)
        else:
            shell_jobs.get_registry().complete(job.id, exit_code)
        state = (
            "terminated"
            if job.kill.is_set()
            else f"exit {exit_code}"
            if exit_code is not None
            else "finished"
        )
        head.update(Text(f"{prefix} {short}   {state}", style=themed("success") if exit_code == 0 else themed("error")))
        info.status = ProcessStatus.STOPPED if exit_code == 0 else ProcessStatus.FAILED
        tail = job.output[-_BG_REPORT_MAX_CHARS:] or terminal.snapshot() or "(no output)"
        self._queue_pending_job_note(
            f"Interactive command {job.task_id} {state}: {cmd[:500]}. Output tail:\n{tail}"
        )
        self._journal(
            {
                "k": "bash",
                "cmd": cmd,
                "lines": terminal.snapshot().splitlines(),
                "exit": exit_code,
                "fg": True,
                "job": job_id,
            }
        )

    # -- background shell (ctrl+b) --------------------------------------------

    @work(group="bgshell")
    async def _bg_shell_worker(self, cmd: str, job_id: int, *, foreground: bool = False) -> None:
        """Run *cmd* as a non-blocking background subprocess.

        Each call spawns an independent worker in group ``"bgshell"`` (no
        ``exclusive=True``) so multiple Ctrl+B jobs run in true parallel.
        Output streams line-by-line into a ``OutputLog`` inside a ``Collapsible``
        card.  When the process exits the card title flips to ●/✖ and the
        process is deregistered from ProcessManager.

        ``foreground`` is a plain ``!cmd``: no card, just a ``! cmd`` row with
        the output indented under it. Either way it is registered as
        ``bg-<job_id>``.
        """
        import os

        from novacode_cli.config.config import settings
        from novacode_cli.process_manager import ProcessInfo, ProcessManager, ProcessStatus

        cwd = settings.get_workspace_root()
        short = cmd if len(cmd) <= 50 else cmd[:47] + "…"
        label = f"bg[{job_id}]: {short}"
        pal = self._palette
        background_job = None
        hint = Static(
            Text("Ctrl+B · run in background", style="dim"), classes="background-shell-hint"
        )
        hint.display = foreground

        # Build the widget up-front so output starts streaming immediately.
        if foreground:
            log_widget = OutputLog(
                classes="bash-inline-log",
                highlight=False,
                markup=False,
                wrap=True,
                max_lines=_LOG_MAX_LINES,
            )
            head = Static(classes="bash-inline-head")
            card: Any = Vertical(head, log_widget, hint, classes="bash-inline")
        else:
            log_widget = OutputLog(
                classes="bgshell-log", highlight=True, markup=True, max_lines=_LOG_MAX_LINES
            )
            card = Collapsible(Vertical(log_widget), title="", collapsed=False)
            card.add_class("bgshell-card")

        def set_state(mark: str, state: str, *, bad: bool = False) -> None:
            """Show where the command is: the card's title, or the inline row."""
            if not foreground:
                card.title = f"{mark} {label}  [{state}]"
                return
            row = Text()
            row.append("! ", style=f"bold {pal.accent}")
            row.append(cmd)
            if state == "running":
                row.append(f"   running · /kill bg-{job_id}", style="dim")
            elif state.startswith("background"):
                row.append(f"   {state}", style=f"bold {pal.accent}")
            elif bad:
                row.append(f"   {state}", style=f"bold {pal.error}")
            _paint(head, row)

        emitted = 0
        from collections import deque

        from novacode_cli.session.transcript_journal import MAX_LINES

        captured: deque[str] = deque(maxlen=MAX_LINES)  # for the session journal

        def emit(line: str, *, style: str = "") -> None:
            nonlocal emitted
            if not style:  # command output, not our own "(no output)" / error notes
                captured.append(line)
            if not foreground:
                log_widget.write(line)
            else:
                row = Text("  └  " if not emitted else "     ", style="dim")
                row.append(line, style=style)
                log_widget.write(row)
            emitted += 1

        def emit_batch(lines: list[str]) -> None:
            nonlocal emitted
            captured.extend(line[:2000] for line in lines)
            if background_job is not None:
                shell_jobs.get_registry().append_log(background_job.id, "\n".join(lines) + "\n")
            # A flood can put more lines in one batch than the card retains;
            # don't style lines only to evict them in the same call.
            skipped = max(0, len(lines) - log_widget.max_lines)
            if foreground:
                rows = []
                for index, line in enumerate(lines[skipped:], skipped):
                    row = Text()
                    row.append("  └  " if not emitted and not index else "     ", style="dim")
                    row.append(line)
                    rows.append(row)
            else:
                # Literal, like the foreground rows: write() would parse command
                # output as markup and re-split the joined batch on the UI loop.
                rows = [Text(line) for line in lines[skipped:]]
            log_widget.write_lines(rows)
            emitted += len(lines)

        set_state("◐", "running")
        self._close_tool_group()
        await self._transcript().mount(card)
        self._prune_transcript()
        self._scroll_end()

        # Spawn the subprocess with merged stdout+stderr so the log shows both.
        try:
            import subprocess

            from novacode_cli.utils.proc import BACKGROUND_FLAGS

            group_options = (
                {
                    "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                    | (0 if foreground else BACKGROUND_FLAGS)
                }
                if os.name == "nt"
                else {"start_new_session": True}
            )
            process = await asyncio.create_subprocess_shell(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                # No stdin: an inherited one lets the child read the keystrokes
                # meant for the TUI, and a command that prompts would hang
                # unseen. Ctrl+B jobs and ! chat commands get EOF; interactive
                # !! commands use the PTY worker above.
                stdin=asyncio.subprocess.DEVNULL,
                cwd=str(cwd),
                env=os.environ.copy(),
                **group_options,
            )
        except Exception as ex:  # noqa: BLE001
            hint.display = False
            emit(f"Failed to start: {ex}", style=themed("bold error")) if foreground else log_widget.write(
                f"[bold red]Failed to start: {ex}[/bold red]"
            )
            set_state("✖", "failed to start", bad=True)
            if foreground:
                self._queue_pending_job_note(f"Shell command failed to start: {cmd[:500]}. {ex}")
            return

        # Register with ProcessManager so `/kill bg-<n>` or `/kill <pid>` works.
        info = ProcessInfo(
            pid=process.pid,
            name=f"bg-{job_id}",
            command=cmd,
            status=ProcessStatus.RUNNING,
            working_dir=str(cwd),
            _process=process,
        )
        ProcessManager.get_instance().register_process(info)

        from novacode_cli.shell import jobs as shell_jobs
        from novacode_cli.shell.middleware import ShellMiddleware

        control = None if foreground else shell_jobs.set_current(cmd)

        def background_command() -> None:
            nonlocal background_job
            background_job = shell_jobs.get_registry().add(
                cmd, "tui-shell" if foreground else "shell", None
            )
            shell_jobs.get_registry().attach_pid(background_job.id, process.pid)
            background_job.logs.extend(line + "\n" for line in captured)
            hint.display = False
            if not foreground:
                set_state("●", f"background · {background_job.task_id}")

        async def monitor_controls() -> None:
            while process.returncode is None:
                if control is not None and control.detach.is_set() and background_job is None:
                    background_command()
                if (control is not None and control.kill.is_set()) or (
                    background_job is not None and background_job.kill.is_set()
                ):
                    await ShellMiddleware._terminate_tree(process, grace=0)
                    return
                await asyncio.sleep(0.1)

        background_command()
        if foreground and background_job is not None:
            self._queue_pending_job_note(
                f"Shell command {background_job.task_id} started: {cmd[:500]}. "
                f"Read live output with get_task_logs('{background_job.task_id}'); "
                f"stop it with terminate_task('{background_job.task_id}')."
            )
        monitor = asyncio.create_task(monitor_controls())

        # Batch ready output and yield between reads so input stays responsive.
        assert process.stdout is not None  # noqa: S101  — PIPE guarantees this
        try:
            from novacode_cli.tui.shell_output import shell_output_batches

            async for lines in shell_output_batches(process.stdout, flush_partial=foreground):
                emit_batch(lines)
            await process.wait()
        except asyncio.CancelledError:
            await asyncio.shield(ShellMiddleware._terminate_tree(process, grace=0))
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=2.0)
            if process.returncode is None:
                with contextlib.suppress(Exception):
                    process.kill()
                    await process.wait()
            set_state("✖", "cancelled", bad=True)
            self._journal(
                {
                    "k": "bash",
                    "cmd": cmd,
                    "lines": list(captured),
                    "exit": None,
                    "fg": foreground,
                    "job": job_id,
                }
            )
            info.status = ProcessStatus.STOPPED
            ProcessManager.get_instance().unregister_process(info.pid)
            if background_job is not None:
                shell_jobs.get_registry().mark_terminated(background_job.id, process.returncode)
                if foreground:
                    tail = "\n".join(background_job.output.splitlines()[-40:])
                    self._queue_pending_job_note(
                        f"Shell command {background_job.task_id} was cancelled: {cmd[:500]}. "
                        f"Output tail:\n{tail[-_BG_REPORT_MAX_CHARS:] or '(no output)'}"
                    )
            return
        finally:
            hint.display = False
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
            if control is not None:
                shell_jobs.clear_current(control)

        ProcessManager.get_instance().unregister_process(info.pid)
        exit_code = process.returncode or 0
        if background_job is not None:
            registry = shell_jobs.get_registry()
            if background_job.kill.is_set():
                registry.mark_terminated(background_job.id, exit_code)
            else:
                registry.complete(background_job.id, exit_code)
        if not emitted:
            emit("(no output)", style="dim") if foreground else log_widget.write(
                "[dim](no output)[/dim]"
            )

        # Update the title/row and ProcessManager status.
        if exit_code == 0:
            set_state("●", "exit 0")
            card.add_class("bgshell-done")
            info.status = ProcessStatus.STOPPED
        else:
            set_state("✖", f"exit {exit_code}", bad=True)
            card.add_class("bgshell-failed")
            info.status = ProcessStatus.FAILED
            if not foreground:
                log_widget.write(f"[bold red]Exited with code {exit_code}[/bold red]")

        # Collapse finished background cards so they don't crowd the transcript.
        if not foreground:
            card.collapsed = True
        self._journal(
            {
                "k": "bash",
                "cmd": cmd,
                "lines": list(captured),
                "exit": exit_code,
                "fg": foreground,
                "job": job_id,
            }
        )
        if background_job is not None:
            tail = "\n".join(background_job.output.splitlines()[-40:])[-_BG_REPORT_MAX_CHARS:]
            self._queue_pending_job_note(
                f"Shell command {background_job.task_id} finished "
                f"with exit {exit_code}: {cmd[:500]}. "
                f"Output tail:\n{tail or '(no output)'}"
            )

    # -- background agent turn (ctrl+b, non-! input) --------------------------

    @work(group="bgagent")
    async def _bg_agent_worker(  # noqa: PLR0915 — linear stream-handling loop
        self, prompt: str, job_id: int
    ) -> None:
        """Run a full agent turn in the background without blocking the main input.

        Uses a fresh thread_id so the background conversation is isolated from the
        main session. All tool approvals are auto-approved (the user opted in by
        pressing Ctrl+B), so the turn never blocks waiting for a decision.
        """
        import uuid

        from novacode_cli.agent_stream import run_agent_stream
        from novacode_cli.remote.status import feed as feed_remote_status
        from novacode_cli.ui_events import (
            AssistantMessage,
            Done,
            Error,
            InterruptRequest,
            ReasoningDelta,
        )

        thread_id = f"bg-{uuid.uuid4().hex[:12]}"
        task = self._bg_agent_tasks.get(f"agent-{job_id}")
        if task is None:
            from novacode_cli.tui.background_tasks import AgentTask

            task = AgentTask(f"agent-{job_id}", prompt)
            self._bg_agent_tasks[task.task_id] = task
            from textual.worker import get_current_worker

            task.worker = get_current_worker()
        self._refresh_tasks_bar()
        p_short = prompt if len(prompt) <= 50 else prompt[:47] + "…"

        # Minimal proxy session state — only the fields iterate_agent_events reads.
        # auto_approve=True makes evaluate_tool_actions return allow for every tool
        # and auto-resolves plan interrupts, so no InterruptRequest is yielded for
        # either. Only ask_user_question (kind="question") can still interrupt; we
        # resolve those below with a canned answer.
        class _BgSession:
            def __init__(self_inner) -> None:  # noqa: N805
                self_inner.thread_id = thread_id
                self_inner.auto_approve = True
                self_inner.plan_mode_enabled = False
                self_inner.plan_agent = None
                self_inner.plan_content: Any = None
                # Background jobs use a new thread and must not inherit the
                # interactive thread's completion contract.
                self_inner.active_goal: str | None = None

            def add_notification(self_inner, **_kw: Any) -> None:  # noqa: N805
                return None

            def dismiss_notification(self_inner, _nid: Any) -> None:  # noqa: N805
                pass

            def register_pending_approval(self_inner, _iid: Any, _fut: Any) -> None:  # noqa: N805
                pass

            def set_approved_plan(self_inner, _plan: Any) -> None:  # noqa: N805
                pass

            def clear_plan_agent(self_inner) -> None:  # noqa: N805
                pass

        bg_session = _BgSession()
        ag, backend = self._active_agent()

        log_widget = OutputLog(
            classes="bgagent-log", highlight=True, markup=True, max_lines=_LOG_MAX_LINES
        )
        card = Collapsible(
            Vertical(log_widget),
            title=f"⟳ bg[{job_id}] · {p_short}",
            collapsed=False,
        )
        card.add_class("bgagent-card")
        self._close_tool_group()
        await self._transcript().mount(card)
        self._prune_transcript()
        self._scroll_end()

        # Live "what is happening" line, mirrored into the card title so it is
        # visible even when the card is collapsed. The body keeps the full trace.
        # The card is painted on a short timer, not per event: every write or
        # title change can re-lay-out the whole screen, and with tokens streaming
        # that starved the prompt of the event loop.
        unpainted: list[str] = []
        phase = ""
        paint_timer: Any = None
        reasoning = ""

        def _paint_card() -> None:
            nonlocal paint_timer
            if paint_timer is not None:
                paint_timer.stop()
                paint_timer = None
            for line in unpainted:
                log_widget.write(line)
            unpainted.clear()
            if phase and task.status == "running":
                card.title = f"⟳ bg[{job_id}] · {p_short}  ·  {phase}"

        def _schedule_paint() -> None:
            nonlocal paint_timer
            if paint_timer is None:
                paint_timer = self.set_timer(_BG_PAINT_INTERVAL, _paint_card)

        def _set_phase(value: str) -> None:
            nonlocal phase
            phase = value
            _schedule_paint()

        def _write(markup: str) -> None:
            unpainted.append(markup)
            task.logs.append(markup[:2000])
            _schedule_paint()

        def _render(event: Any) -> None:  # noqa: ANN401 — ui_events dispatch
            _render_bg_event(event, _write, _set_phase, self._fileop_summary, pending)

        def _flush_reasoning() -> None:
            nonlocal reasoning
            if reasoning.strip():
                _render(ReasoningDelta(reasoning))
            reasoning = ""

        # In-flight tool calls, buffered so a call and its result render as one
        # line (OutputLog cannot rewrite a line once written).
        pending: dict[str, str] = {}

        # The final answer, captured so the main agent can be told what the
        # background run concluded (not just that it finished).
        final_text: list[str] = []

        remote_streams = []
        try:
            remote_streams = await self._create_local_remote_streams(prompt, label=f"bg[{job_id}]")
            async for e in run_agent_stream(
                prompt,
                ag,
                self.assistant_id,
                bg_session,
                backend=backend,
                seen_message_ids=set(),
            ):
                for _target, remote_status, remote_answer in remote_streams:
                    feed_remote_status(remote_status, e)
                    remote_answer.feed(e)
                if isinstance(e, InterruptRequest):
                    # Only ask_user_question reaches here (tools and plans are
                    # auto-approved via auto_approve=True on the session).
                    # Provide a canned answer so the turn continues unblocked.
                    try:
                        if e.kind == "question":
                            e.future.set_result({"answer": "Please continue autonomously."})
                        else:
                            from novacode_cli.core.agent_loop import default_interrupt_response

                            e.future.set_result(default_interrupt_response(e.kind))
                    except Exception:  # noqa: BLE001
                        pass
                elif isinstance(e, ReasoningDelta):
                    ready, reasoning = _split_reasoning(reasoning + e.text)
                    if ready:
                        _render(ReasoningDelta(ready))
                    _set_phase("thinking")
                elif isinstance(e, Error):
                    _flush_reasoning()
                    task.finish("failed")
                    _write(f"Error: {e.message}")
                    break
                elif isinstance(e, Done):
                    break
                else:
                    # Everything else is a progress event: render it into the card
                    # body and update the live phase line.
                    if isinstance(e, AssistantMessage) and e.text:
                        final_text.append(e.text)
                    _flush_reasoning()
                    _render(e)
        except asyncio.CancelledError:
            for _target, _status, answer in remote_streams:
                answer.cancelled = True
            if task is not None:
                task.finish("terminated")
            self._refresh_tasks_bar()
            _flush_reasoning()
            _paint_card()
            card.title = f"✖ bg[{job_id}] · {p_short}  ·  cancelled"
            return
        except Exception as ex:  # noqa: BLE001
            for _target, _status, answer in remote_streams:
                answer.error = str(ex)
            if task is not None:
                task.finish("failed")
            self._refresh_tasks_bar()
            _flush_reasoning()
            _write(f"[bold red]Error: {ex}[/bold red]")
            _paint_card()
            card.title = f"✖ bg[{job_id}] · {p_short}  ·  error"
            card.add_class("bgagent-failed")
            card.collapsed = True
            self._journal(
                {
                    "k": "bgagent",
                    "prompt": prompt,
                    "status": "error",
                    "summary": str(ex),
                    "job": job_id,
                }
            )
            return
        finally:
            await self._finish_remote_streams(remote_streams)

        # A tool call whose result never arrived (turn ended mid-call) still needs
        # to appear, or the trace would silently drop it.
        _flush_reasoning()
        for prefix in pending.values():
            _write(prefix)
        pending.clear()
        _paint_card()

        if task is not None:
            task.finish("done")
        self._refresh_tasks_bar()
        status = task.status if task is not None else "done"
        card.title = f"● bg[{job_id}] · {p_short}  ·  {status}"
        card.add_class("bgagent-failed" if status == "failed" else "bgagent-done")
        card.collapsed = True
        self._journal(
            {
                "k": "bgagent",
                "prompt": prompt,
                "status": status,
                "summary": "\n".join(final_text)[-4000:],
                "job": job_id,
            }
        )

        # Report the outcome back to the main agent so it can summarise and act on
        # what the background run found, rather than the user having to relay it.
        if status == "done":
            self._report_bg_agent_done(job_id, prompt, "\n".join(final_text))

    def _report_bg_agent_done(self, job_id: int, prompt: str, final_text: str) -> None:
        """Queue a note telling the main agent what a background run concluded.

        The note is prepended to the agent's next turn (see the
        ``_pending_job_notes`` drain in the submit path), so the agent can
        summarise the result and act on it without the user relaying it by hand.

        Args:
            job_id: The background job number (``bg[<job_id>]``).
            prompt: The task the background run was given.
            final_text: The run's final assistant prose (may be empty).
        """
        summary = final_text.strip()
        if len(summary) > _BG_REPORT_MAX_CHARS:
            summary = summary[:_BG_REPORT_MAX_CHARS] + "\n… (truncated)"
        note = f"Background agent bg[{job_id}] finished. Task: {prompt}" + (
            f"\n\nIts final answer:\n{summary}" if summary else "\n\n(no final answer)"
        )
        self._queue_pending_job_note(note)
        root = getattr(self, "_root_pane", None)
        if root is not None and root is not getattr(self, "_active_pane", None):
            self._queue_pane_event(
                root,
                ev.ContextMessage(
                    message=f"Background agent bg[{job_id}] finished.", color="green"
                ),
            )
            root.unread += 1
            return
        self._log(
            Text(
                f"● Background agent bg[{job_id}] finished — the agent will be told "
                f"on its next turn.",
                style=themed("success"),
            )
        )

    def _queue_pending_job_note(self, note: str, *, task_id: str | None = None) -> None:
        """Keep unattended task notes useful without letting them grow forever.

        A task's note is replaced rather than repeated: the agent that reads
        "task_61: still running" followed by "task_61: completed" learnt nothing
        from the first line and paid for it twice.
        """
        root = getattr(self, "_root_pane", None)
        notes = (
            root.state.setdefault("_pending_job_notes", [])
            if root is not None and root is not getattr(self, "_active_pane", None)
            else self._pending_job_notes
        )
        if task_id:
            prefix = f"{task_id}: "
            notes[:] = [existing for existing in notes if not existing.startswith(prefix)]
        notes.append(note)
        overflow = len(notes) - _PENDING_JOB_NOTE_MAX
        if overflow > 0:
            del notes[:overflow]

    async def _run_slash(self, text: str) -> None:
        """Handle the TUI-native slash command subset — table dispatch.

        Lookup order: /skill:<name> prefix → TUI_COMMANDS table (with aliases)
        → plugin-contributed command → bare /<name> skill → unknown notice.
        """
        import inspect

        cmd = text[1:].split(maxsplit=1)[0].lower() if len(text) > 1 else ""
        if cmd == "ui":
            await self._run_ui(text)
            return
        if cmd in self._ui_harness.applied.commands:
            await self._ui_harness.toggle(self._ui_harness.applied.commands[cmd])
            return
        if cmd.startswith("skill:"):
            # /skill:<name> — resolve + render natively, then stream the prompt.
            await self._run_skill(text)
            return

        spec = TUI_COMMANDS.get(cmd) or TUI_COMMANDS.get(_TUI_COMMAND_ALIASES.get(cmd, ""))
        if spec is not None and getattr(self, "_freehand_enabled", False):
            name = _TUI_COMMAND_ALIASES.get(cmd, cmd)
            if name in FREEHAND_EXCLUSIVE_COMMANDS:
                self.notify(f"Freehand is on; turn it off to use /{name}.", severity="warning")
                return
        if spec is not None:
            handler = getattr(self, spec.handler)
            result = handler(text) if spec.wants_text else handler()
            if inspect.isawaitable(result):
                await result
            return

        # A slash command contributed by an enabled plugin.
        if await self._run_plugin_command(text):
            return
        # A bare /<name> may be a skill (e.g. /graphify) — resolve it natively
        # before reporting the command as unavailable.
        if await self._run_skill(text):
            return
        self._log(
            Text(
                f"/{cmd} isn't a recognized command. Type /help to list commands.",
                style=themed("warning"),
            )
        )

    async def _run_ui(self, text: str) -> None:
        parts = text.split(maxsplit=2)
        operation = parts[1].lower() if len(parts) > 1 else "inspect"
        try:
            payload = json.loads(parts[2]) if len(parts) > 2 else {}
            if not isinstance(payload, dict):
                self._log(Text("UI patches must be JSON objects.", style=themed("warning")))
                return
            result = await self._ui_harness.execute(operation, payload)
            if operation == "inspect":
                from novacode_cli.tui.command_reports import StructuredReportScreen

                self.push_screen(StructuredReportScreen("UI configuration", result))
            else:
                self.notify(
                    {
                        "patch": "UI patch staged. Use /ui preview to view it.",
                        "preview": "UI preview applied.",
                        "rollback": "UI restored to the saved layout.",
                        "commit": "UI layout saved.",
                        "reset": "UI restored to the default layout.",
                    }[operation]
                )
        except (ValueError, OSError) as error:
            self._log(Text(f"UI change failed: {error}", style=themed("warning")))

    async def action_ui_reset(self) -> None:
        """Restore the default layout through the reserved recovery shortcut."""
        await self._run_ui("/ui reset")

    async def action_harness_key(self, key: str) -> None:
        """Handle the optional panel shortcuts without replacing core bindings."""
        if action := self._ui_harness.applied.bindings.get(key):
            await self._ui_harness.toggle(action)

    async def on_uiharness_request(self, message: UIHarnessRequest) -> None:
        """Serialize agent UI operations and reply on the caller's event loop."""
        if message.future.done():
            return
        try:
            result = await self._ui_harness.execute(message.operation, message.payload)
        except Exception as error:
            result = {"error": str(error)}

        def finish() -> None:
            if not message.future.done():
                message.future.set_result(result)

        message.future.get_loop().call_soon_threadsafe(finish)

    # ── Small handlers extracted from the old _run_slash elif chain ────────
    # (inline blocks became methods so every command fits the table contract)

    def _run_help(self) -> None:
        from novacode_cli.tui.reference_screens import HelpScreen

        self.push_screen(
            HelpScreen(
                TUI_COMMANDS,
                self._plugin_commands,
                self._ui_harness.applied.commands,
                skill_loader=self._get_skill_names,
            )
        )

    async def _run_remote(self, text: str) -> None:
        from novacode_cli.commands.commands import _handle_remote_command

        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            await self._run_remote_screen()
            return
        with _rich_console.capture() as cap:
            await _handle_remote_command(parts[1], self._remote_owner_state(), _rich_console)
        if output := cap.get().strip():
            self._log(Text.from_ansi(output), transcript=True)
        self._ensure_remote_consumer()

    async def _run_remote_screen(self) -> None:
        await self.push_screen_wait(
            RemoteScreen(
                self._remote_owner_state(),
                sandbox_id=self._sandbox_id,
                sandbox_type=self._sandbox_type,
            )
        )
        self._ensure_remote_consumer()
        await self._sync_remote_topics()

    def _ensure_remote_consumer(self) -> None:
        """Starting /remote after launch must start exactly one message consumer."""
        if getattr(self._remote_owner_state(), "_remote_message_queue", None) is None:
            return
        manager = getattr(self._remote_owner_state(), "_remote_bridge_manager", None)
        if manager is not None:

            async def status_callback(message: str) -> None:
                self._log(Text(f"↗ Remote: {message}", style="dim"))
                # A slow gateway connection can finish after the initial topic
                # sync. Bind its sessions as soon as Discord is actually ready.
                if message.startswith("Discord bridge connected") and self.is_running:
                    self.run_worker(
                        self._sync_remote_topics(), group="remote_topics", exclusive=False
                    )

            manager.set_status_callback(status_callback)
            self._remote_status_callback = status_callback
        worker = self._remote_consumer_worker
        if worker is None or worker.is_finished:
            self._remote_consumer_worker = self._remote_consumer()
        topic_worker = getattr(self, "_remote_topics_worker", None)
        if topic_worker is None or topic_worker.is_finished:
            self._remote_topics_worker = self.run_worker(
                self._sync_remote_topics(), group="remote_topics", exclusive=False
            )

    async def _start_local_remote_stream(self, prompt: str) -> None:
        root = getattr(self, "_root_pane", None)
        if root is None:
            self._local_remote_streams.extend(await self._create_local_remote_streams(prompt))
            return
        # Gateway-ready callbacks can attach the same turn while the prompt is
        # being sent. Publish its streams before allowing another attachment.
        async with root.remote_attach_lock:
            self._local_remote_streams.extend(await self._create_local_remote_streams(prompt))

    async def _mirror_terminal_prompt(self, target, prompt: str) -> None:
        """Keep the full local message alongside streamed remote replies."""
        try:
            await asyncio.wait_for(target.reply_fn(f"**You · terminal**\n\n{prompt}"), timeout=10)
        except Exception:
            self.notify(
                "Terminal prompt could not be mirrored. Check /remote status.",
                severity="warning",
            )

    async def _create_local_remote_streams(self, prompt: str, *, label: str = "main") -> list:
        from novacode_cli.remote.status import RemoteStatusLine
        from novacode_cli.remote.streaming import RemoteAnswerStream

        manager = getattr(self._remote_owner_state(), "_remote_bridge_manager", None)
        if manager is None:
            return []
        await self._sync_remote_topics(attach_running=False)
        streams = []
        targets = await manager.stream_targets(sid="root")
        for target in targets:
            root = getattr(self, "_root_pane", None)
            route = getattr(target, "route", None) or {}
            if label == "main" and root is not None and route.get("thread") is not None:
                if any(
                    str(bridge._config.chat_id) == str(target.chat_id) and tid == route["thread"]
                    for bridge, tid in root.remote_mirrors
                ):
                    continue
            if label == "main":
                await self._mirror_terminal_prompt(target, prompt)
            status = RemoteStatusLine(
                target.edit_fn,
                label=f"NOVA · {label} · " + " ".join(prompt.split())[:80],
                send_fn=target.reply_fn,
            )
            answer = RemoteAnswerStream(target.answer_edit_fn)
            streams.append((target, status, answer))
            status.start()
            answer.start()
        return streams

    async def _finish_local_remote_stream(self) -> None:
        streams, self._local_remote_streams = self._local_remote_streams, []
        await self._finish_remote_streams(streams)

    async def _finish_remote_streams(self, streams: list) -> None:
        async def finish(target, status, answer):
            await status.finalize(
                outcome="failed" if answer.error else "stopped" if answer.cancelled else "done"
            )
            if not await answer.finalize():
                from novacode_cli.remote.streaming import FINAL_DELIVERY_TIMEOUT

                try:
                    await asyncio.wait_for(
                        target.reply_fn(answer.text or "Task finished; live delivery failed."),
                        timeout=FINAL_DELIVERY_TIMEOUT,
                    )
                except Exception:
                    self.notify(
                        "Remote response delivery failed. Check /remote status.", severity="warning"
                    )

        if streams:
            await asyncio.gather(*(finish(*stream) for stream in streams), return_exceptions=True)

    async def _run_theme(self) -> None:
        # Fire-and-forget: the theme screen's result is unused, and awaiting it
        # with push_screen_wait would hold the exclusive "turn" worker open for
        # as long as the modal is on screen, blocking every later command.
        self.push_screen(ThemeScreen())

    def _run_settings(self) -> None:
        """Open app preferences without holding the turn worker open."""
        self.push_screen(SettingsScreen())

    def _load_ui_preferences(self) -> None:
        """Load persistent input and performance preferences at startup."""
        import os

        from novacode_cli.config.nova_config import NovaConfig

        config = NovaConfig()
        self._ui_preferences_config = config
        self._diff_preview_style = diff_preview_style(config.get("diff_preview_style"))
        self._caveman_enabled = config.get_caveman_enabled()
        self._compression_mode = config.get_compression_mode()
        self._code_mode_enabled = config.get_code_mode_enabled()
        self._freehand_enabled = config.get_freehand_enabled()
        self._home_style = home_style(
            config.get("home_style"), legacy_dashboard=config.get("home_dashboard_enabled", True)
        )
        self._home_dashboard_enabled = self._home_style == "dashboard"
        self._submit_on_enter = config.get("submit_on_enter", True) is True
        self._autocomplete_enabled = config.get("autocomplete_enabled", True) is True
        self._low_resource_mode = config.get("low_resource_mode", False) is True
        self._home_animations_enabled = config.get("home_animations_enabled", True) is True
        from novacode_cli.tui.animation_rate import animation_fps

        self._animation_fps = animation_fps(config.get("animation_fps"))
        saved_rain = config.get("matrix_rain_enabled")
        self._animate_matrix_rain = (
            saved_rain
            if isinstance(saved_rain, bool)
            else os.environ.get("NOVA_ANIMATIONS", "").strip().lower() in {"1", "true", "yes"}
        )

    def _refresh_code_mode_toggle(self) -> None:
        toggle = self.query_one("#code-mode-toggle", Button)
        toggle.label = "Code Mode"
        toggle.set_class(self._code_mode_enabled, "enabled")

    @on(Button.Pressed, "#agent-toggle")
    def _agent_toggle_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self._choose_agent_profile()

    @work(exclusive=True, group="agent-picker")
    async def _choose_agent_profile(self) -> None:
        from novacode_cli._version import __version__
        from novacode_cli.tui.agent_select import ORDER, AgentSelectScreen

        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            self.notify("Choose an agent from the main session.")
            return
        session = self.session_state
        if self._turn_running() or getattr(self, "_profile_ralph_session", None) is session:
            self.notify("Wait for the active agent to finish before switching.")
            return
        current = getattr(session, "agent_profile", None) or "nova"
        profile = await self.push_screen_wait(
            AgentSelectScreen(current, version=f"v{__version__}")
        )
        if profile not in ORDER or self.session_state is not session:
            return
        if self._turn_running() or getattr(self, "_profile_ralph_session", None) is session:
            self.notify("Wait for the active agent to finish before switching.")
            return
        self._set_agent_profile(profile)
        self._w("#prompt", PromptInput).focus()

    def _set_agent_profile(self, profile: str) -> None:
        """Give the visible session another agent; the picker and a paired phone share this."""
        session = self.session_state
        session.browser_mode_enabled = False
        session.serena_mode_enabled = False
        session.agent_profile = profile
        self._update_mode_badge()
        self._refresh_status()
        self._refresh_composer_info()

    def _refresh_phone_badge(self) -> None:
        """Show, beside the composer, that NovaConnect is on and how many phones are online."""
        try:
            badge = self.query_one("#phone-badge", Button)
        except NoMatches:
            return
        bridges = [b for b in NovaApp._remote_mobile_bridges(self) if getattr(b, "is_connected", False)]
        if not bridges:
            badge.set_class(False, "shown")
            return
        relay = next((b.relay for b in bridges if getattr(b, "relay", None) is not None), None)
        if relay is not None:
            online = sum(1 for d in relay.devices() if d.get("online"))
            label = f"● Phone · {online}" if online else "◌ Phone"
            tip = (
                f"NovaConnect over {relay.relay}: {online} phone{'s' if online != 1 else ''} online"
                f" of {len(relay.devices())} paired. Open /remote to pair or stop."
            )
        else:
            label, tip = "● Phone · Wi-Fi", "NovaConnect on this network only. Open /remote to stop it."
        if str(badge.label) != label:
            badge.label = label
        badge.tooltip = tip
        badge.set_class(True, "shown")

    @on(Button.Pressed, "#phone-badge")
    async def _phone_badge_pressed(self) -> None:
        self.run_worker(self._run_remote_screen(), group="live_ui_command", exclusive=False)

    @on(Button.Pressed, "#code-mode-toggle")
    async def _code_mode_toggle_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        try:
            await self._set_code_mode(not self._code_mode_enabled)
        except OSError as exc:
            self.notify(f"Could not save Code Mode preference: {exc}", severity="error")
            return
        self.query_one("#prompt", PromptInput).focus()

    async def _set_code_mode(self, enabled: bool) -> None:
        """Save and show Code Mode; the button and a paired phone share this."""
        from novacode_cli.config.nova_config import NovaConfig

        await asyncio.to_thread(lambda: NovaConfig().set_code_mode_enabled(enabled))
        self._code_mode_enabled = enabled
        self._refresh_code_mode_toggle()

    def _refresh_freehand_toggle(self) -> None:
        self.query_one("#freehand-toggle", Button).set_class(self._freehand_enabled, "enabled")
        # Freehand replaces the whole harness, so the other modes have nothing to act on.
        for toggle in FREEHAND_EXCLUSIVE:
            self.query_one(toggle, Button).disabled = self._freehand_enabled
        if not self._freehand_enabled:
            self._update_mode_badge()  # Passing stays off in a child session

    @on(Button.Pressed, "#freehand-toggle")
    async def _freehand_toggle_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        try:
            await self._set_freehand(not self._freehand_enabled)
        except OSError as exc:
            self.notify(f"Could not save Freehand preference: {exc}", severity="error")
            return
        self.query_one("#prompt", PromptInput).focus()

    async def _set_freehand(self, enabled: bool) -> None:
        """Save and show Freehand; the button and a paired phone share this."""
        from novacode_cli.config.nova_config import NovaConfig

        await asyncio.to_thread(lambda: NovaConfig().set_freehand_enabled(enabled))
        self._freehand_enabled = enabled
        self._refresh_freehand_toggle()
        self.notify("Freehand on: one bash tool, self-managed context." if enabled else "Freehand off.")

    def _refresh_caveman_toggle(self) -> None:
        toggle = self.query_one("#caveman-toggle", Button)
        mode = getattr(self, "_compression_mode", "off")
        enabled = mode != "off"
        # State lives in the colour: caveman and ponytail tint differently.
        toggle.set_class(enabled, "enabled")
        toggle.set_class(mode == "caveman", "mode-caveman")
        toggle.set_class(mode == "ponytail", "mode-ponytail")

    async def _set_caveman_enabled(self, enabled: bool) -> None:
        await self._set_compression_mode("caveman" if enabled else "off")

    async def _set_compression_mode(self, mode: str) -> None:
        from novacode_cli.config.nova_config import NovaConfig

        try:
            await asyncio.to_thread(NovaConfig().set_compression_mode, mode)
        except (OSError, ValueError) as exc:
            self.notify(f"Could not save compression preference: {exc}", severity="error")
            return
        self._compression_mode = mode
        self._caveman_enabled = mode == "caveman"
        self._refresh_caveman_toggle()
        self._refresh_composer_modes()
        self.query_one("#prompt", PromptInput).focus()

    async def _run_ponytail_helper(self, text: str) -> None:
        from novacode_cli.agents.ponytail import helper_prompt

        await self._add_message(self._user_label(), "user", _user_message_body(text))
        await self._stream_prompt(helper_prompt(text))

    @on(Button.Pressed, "#caveman-toggle")
    async def _caveman_toggle_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        await self._run_lite_mode(
            "/lite-mode off" if self._compression_mode != "off" else "/lite-mode on"
        )

    def _refresh_oracle(self) -> None:
        from novacode_cli.core.oracle import initialize

        initialize(self.session_state)
        try:
            toggle = self._w("#oracle-toggle", Button)
            enabled = self.session_state.oracle_enabled
            label = "Oracle"
            if str(toggle.label) != label:
                toggle.label = label
            toggle.set_class(enabled, "enabled")
            # Runs on every keystroke. A disabled panel is hidden, so once it
            # has been painted off for this session/run there is nothing to redo
            # (update_report walks ~25 widgets); enabling goes through here again.
            run = getattr(self.session_state, "oracle_run", None)
            painted = getattr(self, "_oracle_painted_off", None)
            if enabled or painted is None or painted != (self.session_state, run):
                self._w("#oracle-panel", OraclePanel).update_report(self.session_state)
                self._oracle_painted_off = None if enabled else (self.session_state, run)
        except NoMatches:
            pass

    async def _check_oracle_freshness(self) -> None:
        self._refresh_oracle()
        state = self.session_state
        run = getattr(state, "oracle_run", None)
        key = (
            (id(state), run.identity, run.revision)
            if getattr(state, "oracle_enabled", False)
            and run is not None
            and run.revision
            and run.status in {"passed", "waiting", "accepted"}
            else None
        )
        if key != getattr(self, "_oracle_watch_key", None):
            self._oracle_watch_key = key
            self.workers.cancel_group(self, "oracle-freshness")
            if key is not None:
                self.run_worker(
                    self._watch_oracle_changes(state, run, key),
                    group="oracle-freshness",
                    exit_on_error=False,
                )

    async def _watch_oracle_changes(self, state, run, key) -> None:
        import subprocess

        from watchfiles import awatch

        from novacode_cli.core.oracle import (
            snapshot,
            workspace_changes_relevant,
            workspace_watch_paths,
        )

        def current() -> bool:
            return (
                self.session_state is state
                and state.oracle_enabled
                and state.oracle_run is run
                and self._oracle_watch_key == key
                and run.revision == key[2]
                and run.status in {"passed", "waiting", "accepted"}
            )

        first = True
        try:
            paths = await asyncio.to_thread(workspace_watch_paths, run.directory)
            roots = [
                path
                for path in paths
                if not any(path != other and path.is_relative_to(other) for other in paths)
            ]
            # The empty poll closes the gap between publishing scores and subscribing.
            async for changes in awatch(
                *roots, watch_filter=None, rust_timeout=500, yield_on_timeout=True
            ):
                if not current():
                    return
                if first or (
                    changes
                    and await asyncio.to_thread(
                        workspace_changes_relevant,
                        paths,
                        {name for _, name in changes},
                    )
                ):
                    first = False
                    revision = await asyncio.to_thread(snapshot, run.directory)
                    if revision.revision != key[2]:
                        break
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
            pass
        if current():
            run.status = "stale"
            run.stale = True
            self._refresh_oracle()

    async def _run_oracle_mode(self, text: str = "/oracle-mode") -> None:
        from novacode_cli.core.oracle import initialize

        initialize(self.session_state)
        action = text.partition(" ")[2].strip().lower()
        if action == "settings":
            state = self.session_state

            async def save(settings) -> None:
                if settings is None:
                    return
                from novacode_cli.config.nova_config import NovaConfig

                try:
                    await asyncio.to_thread(
                        lambda: NovaConfig().set("oracle_settings", settings.model_dump())
                    )
                except OSError as exc:
                    self.notify(f"Could not save Oracle settings: {exc}", severity="error")
                    return
                state.oracle_settings = settings
                self._refresh_oracle()
                self.notify("Oracle settings saved for subsequent runs and new threads")

            self.push_screen(OracleSettingsScreen(state.oracle_settings), save)
            return
        if action not in {"", "on", "off", "status"}:
            self.notify("Use /oracle-mode on, off, status or settings", severity="warning")
            return
        if action != "status":
            state = self.session_state
            state.oracle_enabled = action == "on" if action else not state.oracle_enabled
            run = getattr(state, "oracle_run", None)
            if not state.oracle_enabled and run and run.decision and not run.decision.done():
                run.decision.set_result({"action": "pause"})
        self._refresh_oracle()

    @on(Button.Pressed, "#oracle-toggle")
    async def _oracle_toggle_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        await self._run_oracle_mode()

    @on(OraclePanel.Control)
    async def _oracle_control(self, event: OraclePanel.Control) -> None:
        event.stop()
        run = getattr(self.session_state, "oracle_run", None)
        if run and run.decision and not run.decision.done():
            run.decision.set_result({"action": event.action, "target": event.value})
            self._refresh_oracle()

    @on(Button.Pressed, "#prime-toggle")
    async def _prime_toggle_pressed(self, event: Button.Pressed) -> None:
        """Share slash-command semantics without submitting the composer's draft."""
        event.stop()
        await self._run_prime("/prime")
        self._w("#prompt", PromptInput).focus()

    @on(Button.Pressed, "#passing-toggle")
    async def _passing_toggle_pressed(self, event: Button.Pressed) -> None:
        """Apply to subsequent requests without sending or changing the composer's draft."""
        event.stop()
        enabled = getattr(self.session_state, "handoff_enabled", False) is True
        await self._run_passing("/passing off" if enabled else "/passing on")
        self._w("#prompt", PromptInput).focus()

    async def _run_passing(self, text: str) -> None:  # noqa: PLR0915 - Existing browser lifecycle.
        """Browse named project handoffs, or change the local mode without execution."""
        from novacode_cli.commands.handoff_handler import handle_passing_command
        from novacode_cli.prime_memory import session_directory
        from novacode_cli.tui.handoff_screen import HandoffScreen

        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.kind == "child":
            self.notify("Use Passing from the main session (Alt+1).")
            return
        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        if args in {"", "list"} or args.startswith("preview "):
            session = self.session_state
            directory = session_directory(session)
            thread = session.thread_id

            def deleted(identity: str) -> None:
                from novacode_cli.handoff import clear_deleted_handoff

                clear_deleted_handoff(session, identity)
                if self.session_state is session:
                    self.run_worker(self._save_session(), group="handoff-save", exit_on_error=False)

            async def selected(identity: str | None) -> None:
                if not identity:
                    return
                if (
                    self._turn_running()
                    or self.session_state is not session
                    or session.thread_id != thread
                ):
                    self.notify("The session changed or is busy. Open /passing again to continue.")
                    return
                from types import SimpleNamespace

                from novacode_cli.handoff import prepare

                selection = SimpleNamespace(working_directory=directory)
                try:
                    result = await asyncio.to_thread(prepare, selection, identity)
                except Exception:  # noqa: BLE001
                    self.notify("Handoff storage unavailable.", severity="warning")
                    return
                pending = getattr(selection, "handoff_pending", None)
                if not pending or pending.get("id") != identity:
                    self.notify(result, severity="warning")
                    return
                # Use the existing pane lock: a tab switch cannot redirect the
                # conversation reset while its save is awaiting disk/checkpoints.
                async with self._pane_render_lock:
                    if (
                        self._turn_running()
                        or self.session_state is not session
                        or session.thread_id != thread
                    ):
                        self.notify("The session changed or is busy. Open /passing again.")
                        return
                    prompt = self.query_one("#prompt", PromptInput)
                    prompt.disabled = True
                    self._turn_active = True
                    try:
                        planning = session.plan_mode_enabled
                        planner, plan_backend = session.plan_agent, session.plan_backend
                        if not await self._run_clear(preserve_previous=True):
                            return
                        session.plan_mode_enabled = planning
                        if planning:
                            session.plan_agent, session.plan_backend = planner, plan_backend
                        session.handoff_pending = pending
                        session.handoff_enabled = True
                        self._update_mode_badge()
                        self.notify(result)
                        await self._save_session()
                    finally:
                        self._turn_active = False
                        prompt.disabled = False
                self._dispatch_root(
                    "Continue from the selected project handoff. Recheck its findings against "
                    "the current workspace and follow the current permissions and limits."
                )

            await self.push_screen(
                HandoffScreen(
                    directory,
                    can_continue=not self._turn_running(),
                    identity=args.split(maxsplit=1)[1] if args.startswith("preview ") else "",
                    on_deleted=deleted,
                ),
                selected,
            )
            return
        if args.startswith("resume ") and self._turn_running():
            self.notify("Wait for the active request to finish before loading a handoff.")
            return
        message = await asyncio.to_thread(handle_passing_command, self.session_state, args)
        self.notify(message)
        self._update_mode_badge()
        await self._save_session()

    @on(Button.Pressed, "#plan-toggle")
    async def _plan_toggle_pressed(self, event: Button.Pressed) -> None:
        """Toggle the existing plan agent without submitting the composer's draft."""
        event.stop()
        enabled = getattr(self.session_state, "plan_mode_enabled", False)
        await self._run_plan("/plan off" if enabled else "/plan")
        self._w("#prompt", PromptInput).focus()

    async def _run_prime(self, text: str) -> None:
        """Enable Deep Work for this session's next foreground request."""
        from novacode_cli.commands.prime_handler import handle_prime_command

        parts = text.split(maxsplit=1)
        args = parts[1] if len(parts) > 1 else ""
        action = args.strip().split(maxsplit=1)[0].lower() if args.strip() else ""
        if self._turn_running() and action in {"resume", "forget"}:
            self.notify(
                "Wait for the active request to finish before changing saved Prime context."
            )
            return
        panel = self.query_one("#prime-panel", PrimePanel)
        session = self.session_state
        message = (
            ""
            if action in {"tasks", "checks"}
            else await asyncio.to_thread(handle_prime_command, session, args)
        )
        if action in {"tasks", "checks"}:
            panel.display = True
            panel.query_one("#prime-drawer").display = True
            panel.query_one("#prime-drawer").styles.height = min(13, max(7, self.size.height // 3))
            identity = args.split()[1] if action == "checks" and len(args.split()) > 1 else ""
            await panel.show_details(session, view=action, identity=identity)
        elif action == "forget" and "Confirm local removal" in message:
            identity = args.split()[1]

            async def confirmed(accepted: bool | None) -> None:
                if not accepted:
                    session.prime_forget_pending = None
                elif self._turn_running():
                    session.prime_forget_pending = None
                    self.notify("Wait for the active request to finish before removing saved work.")
                else:
                    result = await asyncio.to_thread(
                        handle_prime_command,
                        session,
                        f"forget {identity} confirm",
                    )
                    if result.startswith("Prime record ") and result.endswith(" removed."):
                        result = f'Removed "{panel.record_label(identity)}" from Prime saved work.'
                    self.notify(result)
                    await panel.show_details(session)

            body = (
                f'Remove "{panel.record_label(identity)}" from Prime saved work?\n\n'
                "Your project files and conversation history will stay intact."
            )
            dialog = ConfirmModal("Remove saved Prime work?", Text(body))
            await self.push_screen(dialog, confirmed)
            dialog.query_one("#yes", Button).label = "Remove (y)"
            dialog.query_one("#no", Button).label = "Cancel (n)"
        elif action not in {"", "on", "off"}:
            if action == "resume" and len(args.split()) > 1:
                identity = args.split()[1]
                message = message.replace(
                    f"Prime task {identity} prepared.",
                    f'Loaded "{panel.record_label(identity)}".',
                    1,
                )
            self._log(
                Text(message),
                transcript=action in {"status", "report", "tasks", "checks", "agents", "sources"},
            )
        self._update_mode_badge(self.query_one("#prompt", PromptInput).text)
        await self._save_session()

    @on(PrimePanel.Control)
    async def _prime_panel_control(self, event: PrimePanel.Control) -> None:
        """Prepare without execution; Continue uses the ordinary foreground dispatch."""
        panel = self.query_one("#prime-panel", PrimePanel)
        if event.action == "open":
            await panel.show_details(self.session_state)
        elif event.action == "continue":
            if self._turn_running():
                self.notify("Wait for the active request to finish before continuing Prime.")
            elif getattr(self.session_state, "prime_pending", None) or getattr(
                self.session_state, "prime_factory_resume", None
            ):
                self._dispatch_root(
                    "Continue the prepared Prime task within the current permissions and limits."
                )
        elif event.identity:
            action = {"prepare": "resume", "forget": "forget"}.get(event.action)
            if action:
                if self._turn_running() and action in {"resume", "forget"}:
                    self.notify(
                        "Wait for the active request to finish before changing saved Prime context."
                    )
                    return
                await self._run_prime(f"/prime {action} {event.identity}")

    async def _run_lite_mode(self, text: str) -> None:
        """Share Lite Mode commands while keeping settings drafts and reports native."""
        from novacode_cli.config.nova_config import NovaConfig

        parts = text.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in {"", "settings"}:
            from novacode_cli.tui.caveman_screen import CavemanOptions, CavemanScreen

            config = await asyncio.to_thread(NovaConfig)

            async def save_features(options: CavemanOptions | None) -> None:
                if options is None:
                    return
                try:
                    await asyncio.to_thread(
                        config.set_caveman_options,
                        options.features,
                        options.level,
                        mode=options.mode,
                        ponytail_level=options.ponytail_level,
                    )
                    self._compression_mode = config.get_compression_mode()
                    self._caveman_enabled = config.get_caveman_enabled()
                    self._refresh_caveman_toggle()
                except (OSError, ValueError) as exc:
                    self.notify(f"Could not save Lite Mode settings: {exc}", severity="error")

            saved = config.get_caveman_feature_preferences()
            self.push_screen(
                CavemanScreen(
                    saved if isinstance(saved, dict) else {},
                    router_ready=bool(config.get_router_routes()),
                    level=config.get_caveman_level(),
                    mode=config.get_compression_mode(),
                    ponytail_level=config.get_ponytail_level(),
                ),
                save_features,
            )
            return
        if arg in {"audit", "blocks"}:
            from novacode_cli.agents.caveman_support import inspect_session

            agent, _ = self._active_agent()
            try:
                state = await self._read_state(
                    agent,
                    {"configurable": {"thread_id": self.session_state.thread_id}},
                    timeout=5,
                )
                values = state.values or {}
                result = await asyncio.to_thread(
                    inspect_session,
                    values.get("messages", []),
                    arg,
                    sources=values.get("caveman_sources"),
                    saved_blocks=values.get("caveman_blocks"),
                )
                from novacode_cli.tui.command_reports import StructuredReportScreen

                self.push_screen(StructuredReportScreen(f"Lite Mode · {arg}", result))
            except (OSError, ValueError, TimeoutError) as exc:
                self.notify(f"Could not read Lite Mode report: {exc}", severity="error")
            return
        from novacode_cli.commands.lite_mode_handler import handle_lite_mode_command

        message = await asyncio.to_thread(handle_lite_mode_command, arg)
        config = await asyncio.to_thread(NovaConfig)
        self._compression_mode = config.get_compression_mode()
        self._caveman_enabled = config.get_caveman_enabled()
        self._refresh_caveman_toggle()
        self.notify(message)

    @staticmethod
    def _default_home_theme(style: str | None) -> str:
        """Resolve style defaults while leaving explicitly chosen colors independent."""
        return {"classic": "nova-classic", "signal": "nova-signal"}.get(style or "", DEFAULT_THEME)

    def _set_home_style(self, style: str) -> None:
        """Switch the empty-chat layout without replacing conversation widgets."""
        from novacode_cli.config.nova_config import NovaConfig

        previous_default = self._default_home_theme(self._home_style)
        self._home_style = home_style(style)
        if self.theme == previous_default and not NovaConfig().get("theme"):
            self.theme = self._default_home_theme(self._home_style)
        self._home_dashboard_enabled = self._home_style == "dashboard"
        if self._home_visible:
            self._show_home_banner()
        else:
            self._set_home_visible(visible=False)
            self._refresh_home_style()
        self._refresh_usage_metrics()
        self._refresh_info_bar()
        self.call_after_refresh(self._position_palette)

    def _apply_interface_style(self) -> None:
        """Carry conversation styles into the root screen and active dialogs."""
        style_classes = {f"{style}-ui" for _, style in HOME_STYLES} | {
            "conversation-style",
            "launchpad-ui",
        }
        selected = {f"{self._home_style}-ui"}
        if self._home_style in CONVERSATION_STYLES:
            selected.add("conversation-style")
        if self._home_style in LAUNCHPAD_STYLES:
            selected.add("launchpad-ui")
        for screen in self.screen_stack:
            if screen is not None:
                classes = (screen.classes - style_classes) | selected
                if classes != screen.classes:
                    screen.set_classes(classes)

    def _on_interface_screen_changed(self, _screen: Screen) -> None:
        """Style every modal on entry, including dialogs that do not resize."""
        self._apply_responsive_layout()
        if self.is_mounted:
            self._paint_home_scene()
            self._schedule_status_tick()

    def _matrix_rain_enabled(self) -> bool:
        """Return the loaded Matrix Rain preference."""
        return self._animate_matrix_rain

    def _set_animation_fps(self, fps: object) -> None:
        """Apply a saved animation rate immediately without duplicating timers."""
        from novacode_cli.tui.animation_rate import animation_fps

        self._animation_fps = animation_fps(fps)
        self._schedule_status_tick()
        self._paint_home_scene()
        rain_fps = min(15, self._animation_fps) if self._low_resource_mode else self._animation_fps
        for rain in self.query(MatrixRain):
            rain.set_frame_rate(rain_fps)

    def _home_scene_can_animate(self) -> bool:
        """Run home-only motion when visible and permitted by preferences."""
        return bool(
            self._home_visible
            and (self._home_style in ANIMATED_HOME_STYLES or self._home_style == "signal")
            and self._home_animations_enabled
            and not self._low_resource_mode
            and len(self.screen_stack) == 1
            and self.size.width >= HOME_MOTION_MIN_WIDTH
            and self.size.height >= HOME_MOTION_MIN_HEIGHT
            and (
                self._home_style != "studio"
                or (
                    self.size.width >= PORTRAIT_HOME_MIN_WIDTH
                    and self.size.height >= PORTRAIT_HOME_MIN_HEIGHT
                )
            )
        )

    def _paint_home_scene(self) -> None:
        """Share the status clock; no hidden-home or modal animation workers."""
        if self._home_style == "signal":
            rain = self._home_banner
            if isinstance(rain, MatrixRain):
                rain.set_animation_enabled(self._home_scene_can_animate())
            return
        with suppress(NoMatches):
            self._w("#home-style-art", HomeScene).advance(
                time.monotonic(), animated=self._home_scene_can_animate()
            )

    def _set_home_animations_enabled(self, *, enabled: bool) -> None:
        """Apply reduced motion immediately without losing the selected home style."""
        self._home_animations_enabled = enabled
        self._paint_home_scene()
        self._schedule_status_tick()

    def _set_matrix_rain_enabled(self, enabled: bool) -> None:
        """Apply a Matrix Rain preference immediately to the visible banner."""
        self._animate_matrix_rain = enabled
        rain = self._home_banner
        if isinstance(rain, MatrixRain):
            rain.set_animation_enabled(
                enabled and self._home_visible and self._home_style in {"dashboard", "classic"}
            )

    def _run_token_view(self) -> None:
        self._log(self._token_text(), transcript=True)

    async def _run_context(self, text: str = "/context") -> None:
        """Open the live context dashboard or retain imported-context controls."""
        parts = text.split(maxsplit=2)
        if len(parts) > 1 and parts[1] == "recovery":
            from novacode_cli.context.archives import handle_recovery_command

            agent, _ = self._active_agent()
            try:
                result, restored = await handle_recovery_command(
                    parts[2] if len(parts) > 2 else "",
                    agent=agent,
                    thread=self.session_state.thread_id,
                )
                if restored:
                    self.session_state.thread_id = restored
                self._log(Text(result), transcript=True)
            except (ValueError, OSError) as error:
                self._log(Text(str(error), style=themed("error")))
            return
        if len(text.split()) > 1:
            await self._run_session_import(text)
            return
        await self._update_context_breakdown()
        self.push_screen(ContextScreen(self.token_tracker, self.model_name))

    def _paint_avatar(self) -> None:
        """Show /nova's avatar when the terminal has room, and step its animation."""
        from textual.geometry import Offset

        from novacode_cli.tui.avatar import HEIGHT, WIDTH

        try:
            avatar = self._w("#nova-avatar", NovaAvatar)
            prompt = self._w("#prompt-dock", Vertical)
        except NoMatches:
            return
        right = min(prompt.region.right - 1, self.size.width - 1)
        bottom = prompt.region.y - 1
        show = (
            self._avatar_on
            and bool(self.screen_stack)
            and self.screen is self._root_screen
            and not self._w("#cmdpalette", OptionList).display
            and self.size.width >= _AVATAR_MIN_WIDTH
            and self.size.height >= _AVATAR_MIN_HEIGHT
            and right >= WIDTH
            and bottom >= HEIGHT
        )
        if avatar.display != show:
            avatar.display = show
        if show:
            position = Offset(right - WIDTH, bottom - HEIGHT)
            if avatar.absolute_offset != position:
                avatar.absolute_offset = position
                avatar.refresh(layout=True)
            avatar.animate_to(
                busy=self._turn_active,
                talking=self._stream_msg is not None,
                working=bool(self._tool_group_running or self._tool_components),
            )

    def _avatar_react(self, mood: str) -> None:
        with suppress(NoMatches):
            self._w("#nova-avatar", NovaAvatar).react(mood)

    def _run_nova(self) -> None:
        from novacode_cli.config.nova_config import NovaConfig

        self._avatar_on = not self._avatar_on
        NovaConfig().set("nova_avatar", self._avatar_on)
        if self._avatar_on:
            self._avatar_react("happy")
        self._paint_avatar()
        if self._avatar_on and (
            self.size.width < _AVATAR_MIN_WIDTH or self.size.height < _AVATAR_MIN_HEIGHT
        ):
            self._log(
                Text(
                    f"Nova appears once the terminal is at least "
                    f"{_AVATAR_MIN_WIDTH} columns by {_AVATAR_MIN_HEIGHT} rows.",
                    style="dim",
                )
            )

    def _run_verbose(self) -> None:
        new = self.session_state.toggle_verbose()
        self._log(
            Text(
                f"Verbose mode {'on' if new else 'off'} — internal context "
                f"{'shown' if new else 'collapsed'}.",
                style=themed("success") if new else "dim",
            )
        )

    async def _run_middleware(self) -> None:
        await self.push_screen_wait(PluginsScreen())
        # Reload plugin commands so newly-enabled command plugins work this
        # session (middleware/subagents still need a restart, as noted).
        self._load_plugin_commands()

    async def _run_plugins(self, text: str) -> None:
        from novacode_cli.commands.plugin_install_handler import command_arguments
        from novacode_cli.plugins.cli import execute

        arguments = command_arguments(text.partition(" ")[2])
        if not arguments or arguments == ["list"]:
            await self.push_screen_wait(ClaudePluginsScreen())
            return
        try:
            result = await asyncio.to_thread(execute, arguments)
            if result.report:
                self._log(Text("\n".join(result.lines)), transcript=True)
            else:
                self.notify("\n".join(result.lines), timeout=8)
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.notify(f"Plugin operation failed: {exc}", severity="error")

    async def _run_reload_plugins(self) -> None:
        """``/reload-plugins`` — rebuild the agent to pick up plugins added/changed
        this session (skills, subagents, MCP), reload hooks, and refresh autocomplete.

        Reuses the agent-rebuild path (``reload_mcp_servers``): a fresh
        ``create_agent_with_config`` re-scans plugin skills/agents/MCP.
        """
        self._set_status(status_phrases.status_line("working"))
        try:
            # AgentRuntimeState captures startup chatter inside its build thread.
            new_agent, new_backend = await self.session_state.reload_mcp_servers()
            self.agent = new_agent
            self.backend = new_backend
        except Exception as e:  # noqa: BLE001
            self._log(Text(f"Reload failed: {e}", style=themed("error")))
            self._set_status("ready")
            return

        from novacode_cli import hooks as _hooks
        from novacode_cli.plugins import claude_plugins as cp

        _hooks.reload_hooks()  # plugin hooks re-read on next dispatch
        self._skill_names_cache = None  # refresh skill autocomplete
        self._load_plugin_commands()  # entry-point + Claude plugin commands

        n = len(cp.list_plugins())
        self._log(
            Text(
                f"● Reloaded {n} plugin(s) — skills, subagents, MCP, hooks, commands refreshed.",
                style=themed("success"),
            )
        )
        self._set_status("ready")

    def _load_plugin_commands(self) -> None:
        """Discover slash commands from enabled plugins and register them.

        Discovery scans every installed distribution's metadata and reads each
        plugin command file, which froze the UI for 2-3 s at start-up on a busy
        disk (freeze.log), so it runs on a thread and only the registration
        happens on the UI thread.
        """

        self._plugin_command_generation += 1
        generation = self._plugin_command_generation

        def work() -> None:
            found = self._discover_plugin_commands()
            try:
                if self.is_running:
                    self.call_from_thread(self._register_plugin_commands, found, generation)
            except Exception:  # noqa: BLE001 — the app closed while we were scanning
                pass

        threading.Thread(target=work, name="nova-plugin-commands", daemon=True).start()

    def _register_plugin_commands(
        self,
        found: dict[str, Any],
        generation: int | None = None,
    ) -> None:
        """Replace this session's commands, discarding stale discovery workers."""
        if generation is not None and generation != self._plugin_command_generation:
            return
        self._plugin_commands = found
        if getattr(self, "session_state", None) is not None:
            self._schedule_remote_command_menu()

    def _discover_plugin_commands(self) -> dict[str, Any]:
        """Name → async handler for every enabled plugin's commands. Thread-safe.

        Built-ins are matched first in :meth:`_run_slash`, so a plugin can't
        shadow a core command.
        """
        found: dict[str, Any] = {}
        try:
            from novacode_cli.plugins.loader import (
                collect_plugin_commands,
                discover_enabled_plugins,
            )

            cmds = collect_plugin_commands(discover_enabled_plugins())  # type: ignore
            found = {name: c["handler"] for name, c in cmds.items() if c.get("handler")}
        except Exception:  # noqa: BLE001 — a bad plugin must not break startup
            found = {}

        # Claude-compatible plugin commands (commands/*.md|*.toml). Invoking one
        # streams its body — with $ARGUMENTS / {{args}} substituted — to the agent
        # as a prompt (mirrors the console's _register_claude_plugin_commands).
        # Entry-point handlers above win on a name collision (setdefault).
        try:
            from novacode_cli.plugins.claude_plugins import plugin_commands

            def _make_claude_handler(body: str):
                async def _handler(args: str) -> str:
                    a = (args or "").strip()
                    prompt = body.replace("$ARGUMENTS", a).replace("{{args}}", a)
                    await self._stream_prompt(prompt)
                    return ""

                return _handler

            for cname, _desc, body in plugin_commands():
                found.setdefault(cname.lower(), _make_claude_handler(body))
        except Exception:  # noqa: BLE001 — a bad plugin must not break startup
            pass
        return found

    async def _run_plugin_command(self, text: str) -> bool:
        """Dispatch a plugin-contributed slash command. Returns True if handled.

        Built-ins are matched earlier in :meth:`_run_slash`, so they always win.
        The plugin handler is ``async (args) -> str``; its returned text is logged.
        """
        parts = text[1:].split(maxsplit=1)
        cmd = parts[0].lower() if parts else ""
        args = parts[1] if len(parts) > 1 else ""
        handler = self._plugin_commands.get(cmd)
        if handler is None:
            return False
        try:
            result = await handler(args)
            if result:
                self._log(Text(str(result)), transcript=True)
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"Plugin command /{cmd} failed: {ex}", style=themed("error")))
        return True

    async def _run_copy(self, text: str) -> None:
        """Copy agent output to the clipboard.

        ``/copy``      — copy the last Nova response.
        ``/copy all``  — copy the whole conversation (You/Nova turns).
        """
        parts = text[1:].split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        msgs = list(self._transcript().query(ChatMessage))
        if not msgs:
            self._log(Text("Nothing to copy yet.", style="dim"))
            return

        if arg == "all":
            blocks: list[str] = []
            for m in msgs:
                body = (m.raw_text or "").strip()
                if not body:
                    continue
                who = "You" if m.has_class("user") else "Nova"
                blocks.append(f"## {who}\n{body}")
            payload = "\n\n".join(blocks)
            label = "conversation"
        else:
            nova = [m for m in msgs if m.has_class("nova")]
            if not nova:
                self._log(Text("No agent response to copy yet.", style="dim"))
                return
            payload = (nova[-1].raw_text or "").strip()
            label = "last response"

        if not payload:
            self._log(Text("Nothing to copy.", style="dim"))
            return
        try:
            self.copy_to_clipboard(payload)
            self._log(
                Text(
                    f"≡ Copied {label} ({len(payload):,} chars) to clipboard",
                    style="dim",
                )
            )
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"Copy failed: {ex}", style=themed("error")))

    async def _run_skill(self, text: str) -> bool:
        """Resolve a ``/skill:<name>`` (or bare ``/<name>``) and run it natively.

        Renders the "◇ Invoking skill" block as native widgets (the resolver is
        presentation-free) and streams the skill prompt. Returns ``True`` when a
        skill matched, ``False`` otherwise so the caller can fall back to the
        "command unavailable" notice.
        """
        raw = text[1:]
        if raw.lower().startswith("skill:"):
            raw = raw[len("skill:") :]
        parts = raw.split(maxsplit=1)
        name = parts[0] if parts else ""
        args = parts[1] if len(parts) > 1 else None
        if not name:
            self._log(Text("Usage: /<skill-name> [args]", style=themed("warning")))
            return True

        from novacode_cli.commands.skill_invoke import _try_skill_invocation

        try:
            skill = await _try_skill_invocation(name, args, self.session_state, self.assistant_id)
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"/skill:{name} failed: {ex}", style=themed("error")))
            return True
        if skill is None:
            return False

        t = Text()
        if skill.pinned_prompt:
            label = self._user_label()
            label.append(f" · pinned skill: {skill.name}", style=themed("bold primary"))
            await self._add_message(label, "user", _user_message_body(text))
        t.append(
            f"◇ {'Pinning' if skill.pinned_prompt else 'Invoking'} skill: {skill.name}",
            style=themed("bold primary"),
        )
        if skill.description:
            t.append(f"\n  {skill.description}", style="dim")
        t.append(f"\n  Source: {skill.source}", style="dim")
        if skill.args:
            t.append(f"\n  Arguments: {skill.args}", style="dim")
        if skill.supporting_files:
            t.append(
                f"\n  Supporting files: {', '.join(skill.supporting_files)}",
                style="dim",
            )
        self._log(t, transcript=True)
        await self._stream_prompt(skill.pinned_prompt or skill.prompt)
        return True

    async def _run_onboard(self, text: str) -> None:
        """Show transient progress while the shared command maps the workspace."""
        from novacode_cli.tui import motion

        self._set_home_visible(visible=False)
        self._close_tool_group()
        row = Static(classes="nova-event nova-onboard-progress")
        started = time.monotonic()
        timer = None

        def animate() -> None:
            elapsed = time.monotonic() - started
            frame = motion.spinner(int(elapsed * motion.CLOCK_FPS))
            row.update(
                Text(
                    f"{frame} Onboarding project…  {elapsed:.1f}s",
                    style=self._palette.accent,
                )
            )

        self._set_status("reading project map…")
        try:
            animate()
            await self._transcript().mount(row)
            self._scroll_end()
            timer = self.set_interval(0.2 if self._low_resource_mode else 0.1, animate)
            await self._passthrough_command(text)
        finally:
            if timer is not None:
                timer.stop()
            with contextlib.suppress(Exception):  # The session may be closing or cleared.
                await row.remove()
            self._set_status("ready")

    async def _run_cache(self, text: str) -> None:
        from novacode_cli.commands.cache_handler import control_cache
        from novacode_cli.tui.command_reports import CacheScreen

        parts = text.split(maxsplit=1)
        action = parts[1].strip().lower() if len(parts) > 1 else "status"
        if action not in {"status", "clear", "on", "off"}:
            self.notify("Usage: /cache status|clear|on|off", severity="warning")
            return
        state, assistant, sandbox = self.session_state, self.assistant_id, self._sandbox_type

        async def control(operation: str) -> dict:
            return await control_cache(state, assistant, operation, sandbox)

        self.push_screen(CacheScreen(control, initial_action=action))

    async def _passthrough_command(self, text: str) -> None:
        """Run a print/toggle-only legacy slash command and show its output.

        Captures the global console so the existing handler's ``console.print``
        calls render into the transcript instead of the real terminal.
        """
        from novacode_cli.commands.commands import handle_command

        try:
            with _rich_console.capture() as cap:
                result = await handle_command(
                    text,
                    self.agent,
                    self.token_tracker,
                    self.session_state,
                    self.assistant_id,
                    model_name=self.model_name,
                    image_tracker=self.image_tracker,
                    sandbox_id=self._sandbox_id,
                    sandbox_type=self._sandbox_type,
                )
            out = cap.get()
            if out.strip():
                self._log(Text.from_ansi(out), transcript=True)
            # Sync active TUI agent/backend in case model was switched dynamically.
            # SessionState exposes these as `_agent` / `_backend`; fall back to the
            # current values so a command that doesn't touch them can't blow up.
            if self.session_state is not None:
                self.agent = getattr(self.session_state, "_agent", self.agent)
                self.backend = getattr(self.session_state, "_backend", self.backend)
                model = getattr(self.session_state, "model", None)
                if model:
                    self.model_name = getattr(model, "model_name", None) or getattr(
                        model, "model", "unknown"
                    )
                    if self.token_tracker is not None:
                        try:
                            self.token_tracker.set_model(self.model_name)
                        except Exception:  # noqa: BLE001
                            pass
            # Some handlers return a prompt string to feed back to the agent.
            if isinstance(result, str):
                await self._stream_prompt(result)

            # Reset the voice pipeline on `/voice` settings change so it is re-initialized with the new config.
            if text.strip().lower().startswith(("/voice ", "/voice")):
                self._voice_pipeline = None
                if hasattr(self.session_state, "_voice_pipeline"):
                    self.session_state._voice_pipeline = None
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"/{text[1:].split()[0]} failed: {ex}", style=themed("error")))

    @work(group="voice_cmd", exclusive=True)
    async def _run_voice(self, text: str) -> None:
        """Run a ``/voice`` subcommand off the UI coroutine.

        ``/voice test`` and ``/voice download`` can take seconds (model load /
        synthesis / download). Running them in a worker keeps the TUI responsive
        instead of freezing on the captured-output passthrough. Fast subcommands
        (status, on/off, settings…) work here too — the worker just returns
        quickly. Output is captured the same way as ``_passthrough_command``.
        """
        from novacode_cli.audio.downloads import download_progress
        from novacode_cli.commands.commands import handle_command
        from novacode_cli.remote.command_ui import command_output

        parts = text.split(maxsplit=1)
        if (parts[1].strip().lower() if len(parts) > 1 else "") in ("", "settings") and (
            command_output.get() is None
        ):
            # The settings live in /settings; subcommands (test, doctor…) still run here.
            from novacode_cli.tui.screens import SettingsScreen

            self.push_screen(SettingsScreen(section="voice"))
            return
        try:
            with (
                _rich_console.capture() as cap,
                download_progress(self._post_voice_download_progress),
            ):
                await handle_command(
                    text,
                    self.agent,
                    self.token_tracker,
                    self.session_state,
                    self.assistant_id,
                    model_name=self.model_name,
                    image_tracker=self.image_tracker,
                    sandbox_id=self._sandbox_id,
                    sandbox_type=self._sandbox_type,
                )
            out = cap.get()
            if out.strip():
                self._log(Text.from_ansi(out), transcript=True)
            # A config-changing subcommand (on/off/mode/speak/settings) must
            # rebuild the cached pipeline so the next use picks up the new config.
            # test/download/status/doctor don't change config — leave the warmed
            # pipeline intact.
            sub = text.split(maxsplit=1)
            subcmd = sub[1].split()[0].lower() if len(sub) > 1 and sub[1].split() else ""
            if subcmd in ("on", "off", "mode", "speak", "settings"):
                self._voice_pipeline = None
                if hasattr(self.session_state, "_voice_pipeline"):
                    self.session_state._voice_pipeline = None
        except Exception as ex:  # noqa: BLE001 — a voice command must never crash the TUI
            self._log(Text(f"/voice failed: {ex}", style=themed("error")))

    async def _run_model(self) -> None:
        """Native /model: pick a model from the provider-grouped list, hot-swap.

        The list carries two kinds of choice. A chat model hot-swaps the agent; a
        voice row (Deepgram, ElevenLabs, a local STT/TTS provider) only rewrites
        the voice config and rebuilds the cached pipeline. The row's ``kind``
        decides which, because a voice provider id is absent from
        ``MODEL_PRESETS`` and would raise there.

        A provider with no usable credential is not a dead end either way: the
        picker reports ``needs_auth``, the user is routed into ``/auth`` for that
        provider, and the picker reopens afterwards.
        """
        from novacode_cli.config.model_manager import MODEL_PRESETS, ModelManager

        mm = ModelManager()
        current_id = mm.get_current_provider_id()
        picker_tab = "model"

        while True:
            result = await self.push_screen_wait(
                ModelScreen(current_id, self.model_name, initial_tab=picker_tab)
            )
            if not result:
                return
            if result.get("needs_auth"):
                provider = str(result["provider"])
                await self._run_auth(provider)
                # Reopen with the same provider highlighted: the user's next
                # action is picking a model now that the key exists.
                current_id = provider
                if result.get("kind") in {"vision", "voice"}:
                    picker_tab = str(result["kind"])
                continue
            break

        if result.get("kind") == "vision":
            self._apply_vision_pick(result)
            return

        if result.get("kind") == "voice":
            self._apply_voice_pick(result)
            return

        if result.get("kind") == "decision":
            state = "on" if result.get("enabled") else "off"
            await self._rebuild_agent(
                f"Decision settings saved ({result['model']}, pruning {state})."
            )
            return

        role = str(result.get("role") or "main")
        if role != "main":
            await self._apply_role_pick(result, role)
            return

        provider = result["provider"]
        preset = MODEL_PRESETS[provider]
        model = result["model"] or preset["default_model"]

        # The endpoint travels with the credential, and `/auth` owns that field,
        # so it is read back here rather than re-entered in the picker.
        base_url = self._credential_base_url(provider)

        # Ensure the API key is present in the environment (model creation reads
        # os.environ). `resolve_api_key` exports a keychain/env key when one
        # exists; a custom endpoint (LM Studio, vLLM, a local proxy) usually
        # needs no key at all, so a URL alone is enough to proceed.
        if preset["requires_api_key"] and not mm.resolve_api_key(provider) and not base_url:
            self._log(
                Text(
                    f"{preset['name']} has no API key — run /auth to add one.",
                    style=themed("error"),
                )
            )
            return

        mm.set_provider(provider, model, base_url or None)
        try:
            from novacode_cli.config.model_create import create_model

            with _rich_console.capture():
                new_model = create_model()
            new_agent, new_backend = await self.session_state.switch_model(new_model)
            self.agent = new_agent
            self.backend = new_backend
            self.model_name = getattr(new_model, "model_name", None) or getattr(
                new_model, "model", "unknown"
            )
            # Keep the recorded provider in step with the live model, so the
            # next save records what the user actually switched to and a later
            # resume restores it rather than the pre-switch model.
            self._model_provider = provider
            if self.token_tracker is not None:
                try:
                    self.token_tracker.set_model(self.model_name)
                except Exception:  # noqa: BLE001
                    pass
            self._set_status("ready")
            await self._update_context_breakdown()
            self._refresh_info_bar()  # reflect the new model in the footer at once
            self._remember_model(provider, model)
            self._log(
                Text(
                    f"● Switched to {preset['name']} · {self.model_name}",
                    style=themed("success"),
                )
            )
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"Model switch failed: {ex}", style=themed("error")))

    async def _run_router(self) -> None:
        """Native /router: configure per-turn model routing, then rebuild the agent.

        The screen owns the editing and dismisses a payload; this method owns the
        writing, matching the ``/model`` contract. Routing is a middleware, so a
        change only takes effect once the agent is rebuilt -- which is why the
        hot-swap below is not optional.
        """
        from novacode_cli.config.nova_config import NovaConfig

        config = NovaConfig()
        result = await self.push_screen_wait(RouterScreen(config))
        if not result:
            return

        try:
            new_profiles = result.get("new_profiles", {})
            for profile_id, profile in result["profiles"].items():
                if profile_id in new_profiles:
                    created_id = config.create_router_profile(new_profiles[profile_id])
                    if created_id != profile_id:
                        raise ValueError(f"Profile name maps to unexpected id {created_id!r}.")
                else:
                    config.set_active_router_profile(profile_id)
                config.set_router_routes(profile.get("routes", []))
                config.set_router_enabled(bool(profile.get("enabled", False)))
                config.set_router_default_route(profile.get("default_route"))
                config.set_router_decision_endpoint(
                    str(profile.get("decision_endpoint") or config.ROUTER_DEFAULT_ENDPOINT)
                )
                config.set_router_decision_model(
                    str(profile.get("decision_model") or config.ROUTER_DEFAULT_MODEL)
                )
            config.set_active_router_profile(result["profile_id"])
        except ValueError as ex:
            self._log(Text(f"Router settings not saved: {ex}", style=themed("error")))
            return

        active_settings = result["profiles"][result["profile_id"]]
        self._router_mode_enabled = bool(active_settings.get("enabled"))
        self._routed_model_name = None
        self._refresh_info_bar()
        if not active_settings.get("enabled"):
            self._log(Text("Model routing disabled.", style=themed("success")))
        else:
            self._log(
                Text(
                    f"Model routing enabled · {len(active_settings.get('routes', []))} route(s) · "
                    f"decided by {active_settings.get('decision_model', config.ROUTER_DEFAULT_MODEL)}",
                    style=themed("success"),
                )
            )

        # The router is middleware, so the running agent has to be rebuilt for the
        # change to apply. Rebuild on the live model rather than a fresh
        # create_model(): the user's /model choice is not what changed here.
        live_model = getattr(self.session_state, "_model", None)
        if live_model is None:
            self._log(Text("Saved; applies from your next session.", style=themed("warning")))
            return
        try:
            self.agent, self.backend = await self.session_state.switch_model(live_model)
        except Exception:  # noqa: BLE001 — settings persist even if rebuilding fails
            self._log(Text("Saved; restart Nova to apply them.", style=themed("warning")))

    async def _apply_role_pick(self, result: dict, role: str) -> None:
        """Save a model for one non-main role, and say when it takes effect.

        The main agent keeps ``/model``'s original behaviour and hot-swaps the live
        agent. Every other role is a setting that applies when it is next used, so
        this writes it, drops the cached subagent specs (they are cached for 60s,
        which would otherwise make the change look ignored), and reports both facts
        rather than implying the running agent changed.
        """
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.config.role_models import ROLE_LABELS

        provider = str(result.get("provider") or "")
        model = str(result.get("model") or "")
        if not provider or not model:
            self._log(Text("That row had no usable model to save.", style=themed("error")))
            return
        try:
            NovaConfig().set_role_model(role, provider, model, self._credential_base_url(provider))
            # New rows must resolve against the written config, not the cached one.
            self._panel_config = None
            self._panel_model_cache.clear()
            self._panel_model_generation += 1
            from novacode_cli.agents.core_agent import clear_named_subagents_cache

            clear_named_subagents_cache()
            if role == "async":
                # The watcher caches agent specs for its whole life; without
                # this, running polls keep the old model's launch config.
                watcher = getattr(self, "_async_watcher", None)
                if watcher is not None:
                    await watcher.invalidate_specs()
        except Exception as ex:  # noqa: BLE001 — a pick must never crash the TUI
            label = ROLE_LABELS.get(role, role)
            self._log(Text(f"Could not set the {label} model: {ex}", style=themed("error")))
            return
        when = (
            "on the next server launch (recreate the container to pick it up)"
            if role == "async"
            else "on the next dispatch"
        )
        self._log(
            Text(
                f"● {ROLE_LABELS.get(role, role)} → {provider}:{model} — takes effect {when}",
                style=themed("success"),
            )
        )

    def _apply_voice_pick(self, result: dict) -> None:
        """Persist a voice row chosen in the picker and rebuild the pipeline.

        The cached pipeline has to go: `_ensure_voice_pipeline` returns early
        while one exists, so a config change alone would look like the picker did
        nothing. This mirrors what ``/voice settings`` does in ``_run_voice``.

        Args:
            result: The picker's payload, carrying ``space``, ``provider``,
                ``field`` and ``model`` (the voice/model name).
        """
        from novacode_cli.audio.providers import STT_PROVIDERS, TTS_PROVIDERS
        from novacode_cli.config.nova_config import NovaConfig

        space = str(result.get("space") or "")
        provider = str(result.get("provider") or "")
        field = str(result.get("field") or "model")
        name = str(result.get("model") or "")
        registry = STT_PROVIDERS if space == "stt" else TTS_PROVIDERS
        meta = registry.get(provider) or {}
        if not name:
            return

        try:
            config = NovaConfig()
            config.set_voice_provider_config(provider, **{field: name})
            # Selecting a voice also makes its provider the active one for that
            # axis: choosing "nova-3" while faster-whisper is active would
            # otherwise save a setting with no effect.
            config.set_voice_config(**{f"{space}_provider": provider})
        except Exception as ex:  # noqa: BLE001 — a config failure must be visible
            self._log(Text(f"Could not save the voice setting: {ex}", style=themed("error")))
            return

        self._voice_pipeline = None
        if hasattr(self.session_state, "_voice_pipeline"):
            self.session_state._voice_pipeline = None

        label = meta.get("name") or provider
        axis = "speech to text" if space == "stt" else "text to speech"
        self._log(Text(f"● {label} · {name} for {axis}", style=themed("success")))
        if meta.get("requires_key"):
            self._log(Text("Used on the next capture; /voice test to check it.", style="dim"))

    def _apply_vision_pick(self, result: dict) -> None:
        """Save the independently selected model used by the VISION side-call."""
        from novacode_cli.config.nova_config import NovaConfig

        provider = str(result.get("provider") or "")
        model = str(result.get("model") or "")
        if not provider or not model:
            self._log(Text("That row had no usable vision model to save.", style=themed("error")))
            return
        try:
            NovaConfig().set_vision_model_config(provider, model)
        except Exception as ex:  # noqa: BLE001 — a config failure must be visible
            self._log(Text(f"Could not save the vision model: {ex}", style=themed("error")))
            return
        self._log(
            Text(
                f"● Vision side-call → {provider}:{model} — used only when the main model calls VISION",
                style=themed("success"),
            )
        )

    @staticmethod
    def _credential_base_url(provider: str) -> str:
        """Return the endpoint paired with *provider*'s stored credential.

        Empty for a provider that takes no endpoint, and empty when the stored
        credential has none — both mean "use the provider default".

        Args:
            provider: Provider id.

        Returns:
            The endpoint URL, or an empty string.
        """
        from novacode_cli.config.credentials import credential_meta
        from novacode_cli.config.model_manager import ENDPOINT_PROVIDERS
        from novacode_cli.config.provider_auth import credential_env_var

        if provider not in ENDPOINT_PROVIDERS:
            return ""
        env_var = credential_env_var(provider)
        meta = credential_meta(env_var) if env_var else None
        return (meta.base_url or "") if meta is not None else ""

    @staticmethod
    def _remember_model(provider: str, model: str) -> None:
        """Record a successful pick so the picker can pin it next time.

        Args:
            provider: Provider id that was switched to.
            model: Model id that was switched to.
        """
        try:
            from novacode_cli.config.nova_config import NovaConfig

            NovaConfig().push_recent_model(f"{provider}:{model}")
        except Exception:  # noqa: BLE001 — recents are a convenience, never a failure
            pass

    async def _run_auth(self, provider: str | None = None) -> None:
        """Native /auth: manage the API keys stored on this machine.

        Keys live in the OS credential store, so what is added here applies to
        every Nova session rather than to this one. `/model` routes here when it
        is handed a provider with no usable credential.

        Args:
            provider: Optional credential name (provider or service id) whose row
                should start highlighted.
        """
        from novacode_cli.config.model_manager import MODEL_PRESETS, ModelManager
        from novacode_cli.config.provider_auth import provider_display_name
        from novacode_cli.tui.auth_screens import AuthManagerScreen

        screen = AuthManagerScreen(focus=provider)
        await self.push_screen_wait(screen)

        changed = set(screen.saved) | set(screen.model_settings_changed)
        if not (changed or screen.deleted):
            return

        if changed & MODEL_PRESETS.keys():
            from novacode_cli.agents.core_agent import clear_named_subagents_cache
            from novacode_cli.config.model_create import create_model_from_config

            clear_named_subagents_cache()
            live_provider = self._model_provider or ModelManager().get_current_provider_id()
            try:
                if live_provider in changed:
                    model = await asyncio.to_thread(
                        _quiet_call, create_model_from_config, live_provider, self.model_name
                    )
                    if model is None:
                        self._log(
                            Text(
                                "Provider settings saved; select a usable model in /model.",
                                style=themed("warning"),
                            )
                        )
                    else:
                        self.agent, self.backend = await self.session_state.switch_model(model)
                else:
                    # A different provider can back a subagent in this graph.
                    model = getattr(self.session_state, "_model", None)
                    if model is not None:
                        self.agent, self.backend = await self.session_state.switch_model(model)
            except Exception:  # noqa: BLE001 -- never expose credential-bearing SDK errors
                self._log(
                    Text(
                        "Provider settings saved, but the model could not refresh. Retry /model.",
                        style=themed("warning"),
                    )
                )

        if not (screen.saved or screen.deleted):
            return
        for name in screen.saved:
            self._log(Text(f"● Saved the API key for {provider_display_name(name)}", style=themed("success")))
            if name == "tavily":
                # tools/web_tools.py builds its Tavily client at import time, so
                # a key added now only gates web_search after a restart.
                self._log(Text("Web search picks it up after a restart.", style=themed("warning")))
            if name == "jev":
                self._log(Text("Configure Jev in /model → Decisions.", style="dim"))
        for name in screen.deleted:
            self._log(
                Text(
                    f"Deleted the stored API key for {provider_display_name(name)}",
                    style=themed("warning"),
                )
            )

        # Say what the change was worth: the point of storing a key is the
        # provider becoming usable, and that count is the honest summary.
        available = len(ModelManager().get_available_providers())
        self._log(
            Text(
                f"{available} of {len(MODEL_PRESETS)} providers configured (/model to switch).",
                style="dim",
            )
        )

    async def _run_session_import(self, text: str) -> None:
        from novacode_cli.tui.session_import import dispatch_import_command

        await dispatch_import_command(self, text)

    def on_prompt_input_command_center_requested(self, event: Any) -> None:
        event.stop()
        self.run_worker(self._run_command_center(), group="command-center", exclusive=True)

    def on_prompt_input_help_requested(self, event: Any) -> None:
        """`?` on an empty composer: the shortcuts/command reference."""
        event.stop()
        self._run_help()

    async def _run_command_center(self) -> None:
        """Inspect all saved projects and live tabs without replacing a running turn."""
        from novacode_cli.tui.command_center import CommandCenterScreen, live_sessions

        selected = await self.push_screen_wait(
            CommandCenterScreen(self.session_manager, lambda: live_sessions(self))
        )
        if selected is None:
            return
        pane = next(
            (pane for pane in self._panes if selected.pane_id and pane.sid == selected.pane_id),
            None,
        )
        if pane is None and selected.session_id:
            pane = self._saved_session_pane(selected.session_id)
        if pane is not None:
            await self._switch_to(pane)
        elif selected.session_id:
            # Reuse capacity, workspace approval and saved-identity checks.
            # A saved conversation opens in its own tab, preserving this turn.
            await self._resume_tab(selected.session_id)

    async def _run_proactive(self, _text: str) -> None:
        from novacode_cli.prime_memory import session_directory
        from novacode_cli.tui.proactive import ProactiveScreen, start_proactive

        runtime = await start_proactive(self, create=True)
        if runtime is not None:
            self.push_screen(ProactiveScreen(runtime.store, session_directory(self.session_state)))

    async def _run_loop(self, text: str) -> None:
        from novacode_cli.tui.loop_commands import run_loop_command

        await run_loop_command(self, text)

    @work(group="turn")
    async def _run_loop_job(self, state, job) -> None:
        from novacode_cli.tui.loop_commands import run_loop_iteration

        await run_loop_iteration(self, state, job)

    async def _run_sessions(self) -> None:
        """Open the saved-sessions screen (list + delete)."""
        from novacode_cli.session.session_persistence import SessionManager

        sm = self.session_manager or SessionManager()
        await self.push_screen_wait(
            SessionsScreen(sm, getattr(self.session_state, "session_id", None))
        )

    async def _run_resume(self, text: str) -> None:
        """Resume saved history in the current or original workspace.

        ``/resume``       → pick from sessions saved across all projects.
        ``/resume <id>``  → resume that session id directly (any path).

        The current conversation is saved after the choices are complete.
        Current-directory resumes replace it on a fresh thread; another
        directory opens in an isolated, approved session tab.
        """
        if self.session_manager is None:
            self._log(Text("Session resume is unavailable.", style=themed("warning")))
            return

        from novacode_cli.config.config import (
            get_default_coding_instructions,
            settings,
        )
        from novacode_cli.session.session_prompt_builder import (
            build_continuation_prompt,
            load_NOVA_md,
        )
        from novacode_cli.session.session_restore import (
            _truncate,
            format_session_age,
            restore_session,
        )
        from novacode_cli.tracking.workspace_anchoring import scan_workspace

        sm = self.session_manager
        workspace_root = settings.get_workspace_root()
        parts = text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""

        # Resolve the target session id: explicit arg, else a cross-project picker.
        if arg:
            target_id = arg
        else:
            sessions = [
                s
                # Reads every session's metadata file: off the UI loop.
                for s in await asyncio.to_thread(sm.list_sessions, limit=200)
                if self._saved_session_pane(s.session_id) is None
                and not getattr(s, "cleared", False)
            ]
            if not sessions:
                self._log(
                    Text(
                        "No saved sessions available yet. "
                        "(Sessions autosave as you work; use /save to force one.)",
                        style=themed("warning"),
                    )
                )
                return
            from novacode_cli.tui.resume_picker import ResumeSessionScreen

            idx = await self.push_screen_wait(ResumeSessionScreen(sessions))
            if idx is None or not (0 <= idx < len(sessions)):
                return
            target_id = sessions[idx].session_id

        open_pane = self._saved_session_pane(target_id)
        if open_pane is not None:
            await self._switch_to(open_pane)
            self._log(Text("That session is already open; switched to its tab.", style="dim"))
            return

        from novacode_cli.tui.resume_picker import ResumeModeScreen

        choice = await self.push_screen_wait(ResumeModeScreen())
        if choice not in (0, 1):
            return
        compact = choice == 0

        # Load the session and build the continuation prompt off the event loop
        # (mirrors the --continue startup path in main.py).
        result = await asyncio.to_thread(restore_session, sm, target_id, workspace_root)
        if not result:
            self._log(Text(f"Session '{target_id[:8]}' not found.", style=themed("warning")))
            return
        session_data, warnings = result

        from novacode_cli.session.resume_workspace import choose_resume_directory
        from novacode_cli.tui.resume_picker import ResumeDirectoryScreen

        async def pick_directory(session: Path, current: Path) -> int | None:
            return await self.push_screen_wait(ResumeDirectoryScreen(session, current))

        try:
            directory = await choose_resume_directory(
                session_data.meta, workspace_root, pick_directory
            )
        except (OSError, ValueError) as exc:
            self._log(Text(f"Could not resume session: {exc}", style=themed("warning")))
            return
        if directory is None:
            return
        if directory != workspace_root.resolve():
            from novacode_cli.path_approval import PathApprovalManager

            approval = PathApprovalManager()
            if not await asyncio.to_thread(approval.is_path_approved, directory):
                scope = await self.push_screen_wait(
                    PickScreen(
                        "Allow Nova to work in the saved workspace?",
                        ["Allow folder and subfolders", "Allow this folder only"],
                        hint=f"{directory}\nThis saves workspace trust. Tool approvals still apply.",
                    )
                )
                if scope not in (0, 1):
                    return
                await asyncio.to_thread(approval.approve_path, directory, recursive=scope == 0)
            await self._save_session()
            await self._resume_tab(
                session_data.meta.session_id,
                compact_on_resume=compact,
                expected_directory=directory,
            )
            return

        recent_messages, current_workspace, nova_md = await asyncio.gather(
            asyncio.to_thread(sm.load_recent_messages, session_data.meta.session_id),
            asyncio.to_thread(scan_workspace, workspace_root),
            asyncio.to_thread(load_NOVA_md, workspace_root),
        )
        session_data.messages = list(session_data.messages or []) or recent_messages
        initial_messages = build_continuation_prompt(
            session_data=session_data,
            system_prompt=get_default_coding_instructions(),
            NOVA_md_content=nova_md,
            workspace_state=current_workspace,
            keep_all=compact,
        )

        # Auto-save the CURRENT conversation before replacing it, then take a
        # clean slate (fresh thread_id → empty checkpointer) and adopt the
        # resumed session's identity + todos.
        await self._save_session()
        previous_session_id = getattr(self.session_state, "session_id", "") or ""
        try:
            from novacode_cli.commands.share_handler import stop_session_shares

            stop_session_shares(previous_session_id, exclude=("artifacts",))
        except Exception:  # noqa: BLE001
            pass
        resumed_id = session_data.meta.session_id
        resumed_todos = session_data.todos
        self.session_state.reset_conversation()  # fresh thread_id, cleared state
        self.session_state.session_id = resumed_id
        self._refresh_session_identity()
        try:
            from novacode_cli.artifacts.registry import bind_session as bind_artifacts
            from novacode_cli.artifacts.registry import get_registry as get_artifact_registry

            restored_artifacts = bind_artifacts(
                resumed_id,
                getattr(sm, "sessions_dir", None),
            )
            self._refresh_artifacts_component()
            if restored_artifacts:
                self._log(
                    Text(
                        f"◈ restored {restored_artifacts} artifact(s) from this session",
                        style="dim",
                    )
                )
            if get_artifact_registry().count():
                self.run_worker(
                    self._auto_start_artifact_share(resumed_id),
                    group="artifact_share",
                    exclusive=True,
                )
            else:
                from novacode_cli.commands.share_handler import stop_session_shares

                stop_session_shares(previous_session_id)
        except Exception:  # noqa: BLE001 — artifact recovery must not block resume
            pass
        self.session_state.is_continued = True
        if resumed_todos:
            self.session_state.todos = resumed_todos

        # Re-own any live sandbox to the resumed session id so the orphan sweep
        # never reclaims a container this chat still uses (mirrors /clear).
        if self._sandbox_id:
            try:
                from novacode_cli.integrations import sandbox_registry

                sandbox_registry.retie(self._sandbox_id, resumed_id)
            except Exception:  # noqa: BLE001
                pass

        # Restore the resumed session's own model, the way the `--continue`
        # startup path does. Without this the agent kept running on whatever
        # model the *previous* conversation was using, so the picker at the top
        # of this command showed the session's recorded model while the chat
        # quietly ran on a different one -- and the next autosave overwrote the
        # recorded model with the live one, losing the session's original
        # model for good.
        #
        # Non-fatal by design: a model that cannot be rebuilt must never abort
        # the resume. Losing the conversation over a missing API key would be
        # strictly worse than continuing on the current model, so every failure
        # below falls through and says why.
        resumed_provider = getattr(session_data.meta, "model_provider", None)
        if resumed_provider:
            try:
                from novacode_cli.config.model_create import create_model_for_session

                resumed_model, model_warning = _quiet_call(
                    create_model_for_session,
                    resumed_provider,
                    getattr(session_data.meta, "model_name", None),
                )
                if resumed_model is not None:
                    # switch_model() takes only the model: it reads session_id
                    # off session_state, which is already resumed_id from the
                    # reset above, so hook dispatch attributes the rebuilt
                    # agent to the resumed session.
                    new_agent, new_backend = await self.session_state.switch_model(
                        resumed_model,
                    )
                    self.agent = new_agent
                    self.backend = new_backend
                    self.model_name = (
                        getattr(resumed_model, "model_name", None)
                        or getattr(resumed_model, "model", None)
                        or self.model_name
                    )
                    # Keep the recorded provider in step with the live model, so
                    # the next save records the model we actually switched to
                    # rather than the one we just replaced.
                    self._model_provider = resumed_provider
                    if self.token_tracker is not None:
                        try:
                            self.token_tracker.set_model(self.model_name)
                        except Exception:  # noqa: BLE001
                            pass
                    self._log(
                        Text(
                            f"● Restored session model {resumed_provider}:{self.model_name}.",
                            style=themed("success"),
                        )
                    )
                elif model_warning:
                    # (None, warning): the session recorded a model that cannot
                    # be rebuilt now. Warn and keep the current one.
                    warnings.append(model_warning)
            except Exception as exc:  # noqa: BLE001
                self._log(Text(f"Model restore failed: {exc}", style=themed("error")))
        # (None, None) is a legacy session that predates provider recording:
        # nothing to restore, so no warning and no wasted agent rebuild.

        # Seed the fresh thread with the continuation history.
        from novacode_cli.session.imported_context import (
            MESSAGE_ID,
            estimated_tokens,
            import_budget,
            restore_imported_reference,
        )

        sessions_dir = getattr(sm, "sessions_dir", None)
        if sessions_dir is not None:
            retained = [message for message in initial_messages if message.id != MESSAGE_ID]
            window = getattr(self.token_tracker, "context_window_size", 128000)
            used = estimated_tokens("\n".join(str(message.content) for message in retained))
            initial_messages = await asyncio.to_thread(
                restore_imported_reference,
                initial_messages,
                sessions_dir,
                resumed_id,
                import_budget(window, used),
            )
        config = {"configurable": {"thread_id": self.session_state.thread_id}}
        try:
            await self.agent.aupdate_state(config, values={"messages": initial_messages})
        except Exception as exc:  # noqa: BLE001
            self._log(Text(f"Resume failed while seeding state: {exc}", style=themed("error")))
            return

        from novacode_cli.commands.side_commands import restore_goal_state

        restore_goal_state(self.session_state, getattr(session_data.meta, "goal", None))

        from novacode_cli.prime import restore_prime
        from novacode_cli.handoff import restore_handoff

        restore_prime(self.session_state, getattr(session_data.meta, "prime", None))
        self.session_state.oracle_enabled = (
            getattr(session_data.meta, "oracle_enabled", None) is True
        )
        self.session_state.oracle_run = None
        restore_handoff(self.session_state, getattr(session_data.meta, "handoff", None))
        from novacode_cli.remote.session import connection_payload, reconnect_remote

        self.session_state.remote_connections = connection_payload(
            getattr(session_data.meta, "remote_connections", []),
        )
        for notice in await reconnect_remote(
            self._remote_owner_state(),
            connections=self.session_state.remote_connections,
        ):
            self._log(Text(notice, style="dim"))
        self._ensure_remote_consumer()
        self._update_mode_badge()

        # Reset per-conversation UI/tracking and re-baseline token accounting.
        self._reset_streaming()
        self._clear_live_steers()
        self._seen.clear()
        if self.token_tracker is not None:
            try:
                self.token_tracker.reset()
            except Exception:  # noqa: BLE001
                pass

        # Replace the transcript with the resumed session's recent history.
        transcript = self._transcript()
        if isinstance(transcript, TranscriptScroll):
            transcript.reset_scrollback()
        await transcript.remove_children()
        self._restored_messages = list(session_data.messages or recent_messages or [])
        self._replay_history()
        if compact:
            self.run_worker(self._run_compact(""), exclusive=False)
        # Paint the resumed checklist. Previously the restored todos only
        # reached session_state and nothing rendered them, so a resumed
        # session showed no todos until the agent next emitted an update.
        self._todos = list(resumed_todos or [])
        self._todos_agent = None
        self._paint_todos(self._todos)
        self._update_mode_badge()
        # Re-measure ctx from the seeded history. `token_tracker.reset()` above
        # drops back to the baseline, which is correct for the API counters (no
        # call has been made on this thread yet) but wrong for the display: the
        # continuation prompt is already in the window, so ctx% read ~0 until
        # the next turn finished. Measuring the state here shows the real size.
        await self._update_context_breakdown()
        self._refresh_status()

        for w in warnings:
            self._log(Text(f"! {w}", style=themed("warning dim")))
        self._log(
            Text(
                f"● Resumed session {resumed_id[:8]} — "
                f"{len(recent_messages or [])} recent message(s) replayed.",
                style=themed("success"),
            )
        )

    async def _run_artifacts(self) -> None:
        """Open the artifacts list (same as clicking the ◈ Artifacts component)."""
        self._open_artifacts_list()

    async def _run_subagents(self) -> None:
        """Open the subagents manager, where both kinds are created.

        One file makes either kind: an agent is in-process by default, and
        `async: true` in its frontmatter also runs it in the background on the
        agent server. `alt+s`, or clicking the dock, still toggles the live
        panel.
        """
        await self.push_screen_wait(AgentsScreen())

    async def _run_agent_server(self, text: str = "") -> None:
        """The local LangGraph server the async subagents run on.

        Status is the default; the actions exist because a launch that fails is
        otherwise invisible (it soft-fails to the in-process subagents), so there
        has to be somewhere to look.
        """
        from novacode_cli.agents import server_launcher
        from novacode_cli.agents.default_subagents.async_subagents import (
            async_agents_available,
        )

        parts = (text or "").strip().split(maxsplit=1)
        action = parts[0].lower() if parts else ""
        status = server_launcher.agent_server_status()

        if action in ("", "status"):
            reachable = await asyncio.to_thread(async_agents_available, refresh=True)
            from novacode_cli.agents.default_subagents.async_subagents import (
                async_agents_see_workspace,
            )

            here = await asyncio.to_thread(async_agents_see_workspace)
            lines = [
                f"local server : {'running' if status['running'] else 'stopped'}"
                + (f" at {status['url']}" if status["url"] else ""),
                f"async agents : {'available' if reachable else 'unavailable'}"
                + (" (this session's server)" if status["running"] else "")
                # Reachable is not the same as usable: the server reads its own
                # root, so in another project it is deliberately left unused.
                + (
                    " — not used here: the server is rooted at another project"
                    if reachable and not here
                    else ""
                ),
                "extra        : "
                + (
                    "installed"
                    if server_launcher.server_extra_available()
                    else "missing (uv sync --extra agents-server)"
                ),
            ]
            if status["log_path"]:
                lines.append(f"log          : {status['log_path']}")
            if status["graphs"]:
                lines.append(f"graphs       : {len(status['graphs'])} registered")
            self._log(Text("agent server", style=f"bold {self._palette.primary}"), transcript=True)
            for line in lines:
                self._log(Text(line, style="dim"), transcript=True)
            return

        if action == "logs":
            if not status["log_path"]:
                self._log(Text("no agent server log: nothing has been launched", style="dim"))
                return
            tail = await asyncio.to_thread(_read_tail, str(status["log_path"]))
            self._log(
                Text("agent server log (tail)", style=f"bold {self._palette.primary}"),
                transcript=True,
            )
            for line in tail.splitlines()[-20:]:
                self._log(Text(line, style="dim"), transcript=True)
            return

        if action == "stop":
            preserved = await asyncio.to_thread(server_launcher.shutdown_agent_server)
            note = f" (log kept at {preserved})" if preserved else ""
            self._log(Text(f"agent server: stopped{note}", style="dim"))
            return

        if action in ("start", "restart"):
            if action == "restart":
                await asyncio.to_thread(server_launcher.shutdown_agent_server)
            started = await server_launcher.ensure_agent_server()
            if started is None:
                self._log(
                    Text(
                        "agent server: not started - another server already answers, "
                        "or the agents-server extra is not installed",
                        style=f"bold {self._palette.warning}",
                    )
                )
                return
            self._log(Text(f"agent server: running at {started.url}", style="dim"))
            return

        self._log(
            Text(
                "usage: /agent-server [status|start|stop|restart|logs]",
                style=f"bold {self._palette.warning}",
            )
        )

    async def _run_tasks(self) -> None:
        """Open the Background Tasks panel (same as clicking the ● indicator)."""
        self._open_tasks_panel()

    async def _run_cowork(self, text: str) -> None:
        """Launch (or focus) the Nova Cowork desktop app in the browser.

        Reuses Nova's FastAPI agent server + the /cowork UI + WorkspacePolicy
        broker. Server startup is heavy, so it runs off the event loop.
        """
        parts = text.split(maxsplit=1)
        task = parts[1].strip() if len(parts) > 1 else None
        self._log(
            Text("◆ Launching Nova Cowork desktop… (grant a folder to begin)", style=themed("primary"))
        )
        self._launch_cowork(task)

    @work(thread=True, exclusive=True, group="cowork")
    def _launch_cowork(self, task: str | None) -> None:
        try:
            from novacode_cli.cowork.launcher import cowork_url

            sid = getattr(self.session_state, "session_id", None)
            url = cowork_url(session_id=sid, task=task)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self._log, Text(f"Cowork failed to launch: {e}", style=themed("error")))
            return
        import webbrowser

        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
        self.call_from_thread(
            self._log,
            Text.assemble(("◆ Nova Cowork ready — ", themed("bold primary")), (url, themed("underline primary"))),
        )

    def _poll_mcp_connections(self) -> None:
        """Start discovery after paint and surface failures as temporary notices."""
        warm = getattr(self, "_mcp_warm", None)
        if warm is not None and not warm.is_set():
            return  # still importing off the loop; the next poll runs once it lands
        from novacode_cli.mcp import get_shared_mcp_middleware

        middleware = get_shared_mcp_middleware()
        task = middleware.start_background_discovery()
        if task.done() and not task.cancelled() and task.exception() is not None:
            middleware.connection_errors["setup"] = type(task.exception()).__name__
        for name, error in list(middleware.connection_errors.items()):
            key = (id(middleware), name, error)
            if key not in self._mcp_failure_notices:
                self._mcp_failure_notices.add(key)
                self.notify(
                    f"MCP {name}: connection failed ({error}). Open /mcp and select Retry.",
                    severity="warning",
                    timeout=10,
                )

    async def _run_mcp(self) -> None:
        """Open the MCP servers screen (view + remove)."""
        await self.push_screen_wait(McpScreen())

    def _build_init_agent(self) -> tuple[Any, Any]:
        """Build a dedicated **no-HITL, LOCAL-filesystem** agent for /init.

        Two deliberate deviations from the session agent:

        1. ``auto_approve=True`` → ``interrupt_on={}``: the main agent AND every
           subagent (incl. deepagents' auto-injected general-purpose one) run
           tools without approval interrupts. A subagent's HITL interrupt is
           unresolvable (it bubbles out of `task`'s ainvoke as a GraphInterrupt),
           so this is required for /init's `task` workers to run unattended.

        2. ``sandbox=None`` → a LOCAL FilesystemBackend rooted at the project
           (virtual_mode). /init is inherently a local operation: graphify reads
           the local files, and the graph fragments must be written to the local
           ``.nova/graph_fragments/`` so `_read_and_merge_fragments` can read
           them back. Running through the session's *sandbox* backend broke this
           two ways — `/`-prefixed virtual paths resolve to the container root
           (project is at ``/workspace`` → every read_file 404'd), and any
           fragment write would land inside the sandbox, invisible to the local
           merge step. Forcing the local backend fixes both.

        Reuses the session model/tools/store. Raises if no model is configured.
        """
        from novacode_cli.agents.core_agent import create_agent_with_config

        ss = self.session_state
        model = getattr(ss, "_model", None)
        if model is None:
            raise RuntimeError("no model configured")
        return _quiet_call(
            create_agent_with_config,
            model=model,
            assistant_id=getattr(ss, "_assistant_id", None) or self.assistant_id,
            tools=getattr(ss, "_tools", None) or [],
            sandbox=None,  # ← LOCAL filesystem (see docstring #2)
            sandbox_type=None,
            store=getattr(ss, "_store", None),
            checkpointer=getattr(ss, "_checkpointer", None),
            auto_approve=True,  # ← no HITL anywhere (see docstring #1)
            session_id=getattr(ss, "session_id", None) or getattr(ss, "thread_id", None),
        )

    async def _run_init(self, text: str) -> None:
        """Generate NOVA.md: delegates orchestration to :class:`InitOrchestrator`."""
        from pathlib import Path

        from novacode_cli.commands.init_handler import InitFlags, InitOrchestrator
        from novacode_cli.config.config import settings

        cmd_args = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else None
        project_root = settings.project_root
        if not project_root:
            self._log(Text("/init requires a project with a .git directory.", style=themed("warning")))
            return
        nova_md_path = Path(project_root) / ".nova" / "NOVA.md"
        self._log(Text(f"⌕ Initializing NOVA.md for {Path(project_root).name}…", style="bold"))

        self._turn_active = True
        self._turn_start = time.monotonic()
        self._set_status("exploring codebase…")
        _prev_auto = self.session_state.auto_approve
        self.session_state.auto_approve = True

        try:
            renderer = TuiInitRenderer(self)
            orchestrator = InitOrchestrator(
                project_root=Path(project_root),
                nova_md_path=nova_md_path,
                flags=InitFlags(cmd_args),
                renderer=renderer,
                agent=self.agent,
                session_state=self.session_state,
                assistant_id=self.assistant_id,
                token_tracker=self.token_tracker,
            )
            await orchestrator.run()
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"/init failed: {ex}", style=themed("error")))
        finally:
            self.session_state.auto_approve = _prev_auto
            self._turn_active = False
            self._set_status("ready")

        if nova_md_path.exists():
            self._log(Text(f"● NOVA.md ready → {nova_md_path}", style=themed("success")))

    async def _run_trace(self, text: str) -> None:
        """Native LangSmith tracing: setup / status / enable / disable / projects / traces."""
        parts = text.split()
        args = parts[1:]
        # Without a subcommand the status is shown: a bare /trace must never
        # open a form, because that would block the command on user input.
        sub = parts[1].lower() if len(parts) > 1 else "status"

        if sub in ("setup", "config"):
            await self._open_langsmith_setup()
        elif sub in ("enable", "on"):
            await self._trace_enable(args)
        elif sub in ("disable", "off"):
            await self._trace_disable()
        elif sub == "projects":
            self._trace_projects()
        elif sub in ("traces", "recent"):
            self._trace_traces(args)
        elif sub in ("-h", "--help", "help"):
            self._trace_help()
        elif sub in ("status", ""):
            self._trace_status()
        else:
            self._log(Text(f"Unknown trace subcommand: {sub} (try /trace help)", style=themed("warning")))

    async def _trace_enable(self, args: list[str]) -> None:
        """Enable tracing, asking for the environment when no key was given."""
        from novacode_cli.tracking.tracing import (
            apply_langsmith_env,
            persist_langsmith_settings,
        )

        api_key = args[1] if len(args) > 1 and not args[1].startswith("-") else None
        project_name = None
        for i, a in enumerate(args):
            if a == "--project" and i + 1 < len(args):
                project_name = args[i + 1]
                break
        if not api_key:
            # No key on the command line: ask for the environment instead.
            await self._open_langsmith_setup(project_name=project_name)
            return
        # Only the values that were given are changed: an existing project in
        # the environment stays in use.
        values = {"LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": api_key}
        if project_name:
            values["LANGSMITH_PROJECT"] = project_name
        await asyncio.to_thread(persist_langsmith_settings, values)
        cfg = apply_langsmith_env(values)
        if cfg.is_configured():
            t = Text()
            t.append("● LangSmith tracing enabled\n", style=themed("success"))
            t.append(f"  project: {cfg.project_name}\n", style="dim")
            t.append("  new prompts will be traced to this project\n", style="dim")
            self._log(t)
        else:
            self._log(
                Text(
                    "Failed to enable tracing — LANGSMITH_API_KEY is required.",
                    style=themed("error"),
                )
            )

    async def _trace_disable(self) -> None:
        """Turn tracing off for this session."""
        from novacode_cli.tracking.tracing import (
            apply_langsmith_env,
            persist_langsmith_settings,
        )

        # Goes through the helper so LangSmith's cached environment is
        # cleared too — otherwise the tracer stays attached.
        apply_langsmith_env({"LANGSMITH_TRACING": "false"})
        await asyncio.to_thread(persist_langsmith_settings, {"LANGSMITH_TRACING": "false"})
        self._log(
            Text(
                "● LangSmith tracing disabled; this setting will stay off in future sessions.",
                style=themed("success"),
            )
        )

    def _trace_projects(self) -> None:
        """List the LangSmith projects."""
        from novacode_cli.tracking.tracing import list_projects

        projects = list_projects()
        t = Text()
        t.append("LangSmith projects\n", style="bold")
        if projects:
            for p in projects[:20]:
                t.append(f"  {p['name']}", style=themed("primary"))
                t.append(f"  {p['url']}\n", style="dim")
        else:
            t.append("  (none found or tracing not configured)\n", style="dim")
        self._log(t, transcript=True)

    def _trace_traces(self, args: list[str]) -> None:
        """Show the most recent traces."""
        from novacode_cli.tracking.tracing import get_traces

        limit = 10
        for i, a in enumerate(args):
            if a in ("-n", "--limit") and i + 1 < len(args):
                try:
                    limit = int(args[i + 1])
                except ValueError:
                    pass
        traces = get_traces(limit=limit)
        t = Text()
        t.append(f"Recent traces (last {limit})\n", style="bold")
        if traces:
            for tr in traces[:limit]:
                created = (tr.get("created_at", "") or "")[:19] or "unknown"
                inputs = str(tr.get("inputs", {}))[:40]
                t.append(f"  {tr['name']}", style=themed("primary"))
                t.append(f"  {created}  {inputs}\n", style="dim")
        else:
            t.append(
                "  (none — make a request with tracing enabled first)\n",
                style="dim",
            )
        self._log(t, transcript=True)

    def _trace_help(self) -> None:
        """List the /trace subcommands."""
        t = Text()
        t.append("/trace — LangSmith tracing\n", style="bold")
        for name, desc in (
            ("setup", "enter the LangSmith environment and activate tracing"),
            ("status", "show current tracing configuration"),
            ("enable [KEY] [--project P]", "enable tracing"),
            ("disable", "disable tracing for this session"),
            ("projects", "list LangSmith projects"),
            ("traces [--limit N]", "show recent traces"),
        ):
            t.append(f"  /trace {name}\n", style=themed("primary"))
            t.append(f"      {desc}\n", style="dim")
        self._log(t, transcript=True)

    def _trace_status(self) -> None:
        """Show whether tracing is available, configured and enabled."""
        from novacode_cli.tracking.tracing import get_tracing_config, get_tracing_status

        st = get_tracing_status()
        t = Text()
        t.append("LangSmith tracing\n", style="bold")
        if not st.get("available"):
            t.append("  langsmith not installed\n", style="dim")
        elif st.get("configured"):
            cfg = get_tracing_config()
            t.append("  ● enabled\n", style=themed("success"))
            t.append(f"  project: {cfg.project_name}\n", style="dim")
            if getattr(cfg, "workspace_id", None):
                t.append(f"  workspace: {cfg.workspace_id}\n", style="dim")
            t.append("  view: https://smith.langchain.com\n", style="dim")
            t.append("  send a new prompt to create a trace in this project\n", style="dim")
        else:
            t.append("  ○ not configured\n", style=themed("warning"))
            t.append("  run /trace setup to enter the environment\n", style="dim")
        self._log(t, transcript=True)

    async def _open_langsmith_setup(self, project_name: str | None = None) -> None:
        """Ask for the LangSmith environment and activate tracing with it."""
        from novacode_cli.tracking.tracing import (
            apply_langsmith_env,
            current_langsmith_env,
            persist_langsmith_settings,
        )
        from novacode_cli.tui.screens import LangSmithSetupModal

        current = current_langsmith_env()
        if project_name:
            current["LANGSMITH_PROJECT"] = project_name
        values = await self.push_screen_wait(LangSmithSetupModal(current=current))
        if values is None:
            self._log(Text("LangSmith setup cancelled.", style="dim"))
            return
        warnings = await asyncio.to_thread(persist_langsmith_settings, values)
        cfg = apply_langsmith_env(values)
        t = Text()
        if cfg.is_configured():
            t.append("● LangSmith tracing enabled\n", style=themed("success"))
            t.append(f"  project: {cfg.project_name}\n", style="dim")
            if cfg.endpoint:
                t.append(f"  endpoint: {cfg.endpoint}\n", style="dim")
            t.append("  view: https://smith.langchain.com\n", style="dim")
            for warning in warnings:
                t.append(f"  warning: {warning}\n", style=themed("warning"))
        else:
            t.append("● LangSmith tracing is off\n", style=themed("warning"))
            if not os.environ.get("LANGSMITH_API_KEY"):
                t.append("  an API key is required to trace\n", style="dim")
        self._log(t, transcript=True)

    async def _run_log(self, text: str) -> None:
        """Native recent-runs list and `/log show <id>` detail."""
        from novacode_cli.commands.log_commands import (
            _list_runs,
            _load_json,
            _runs_dir,
        )

        parts = text.split()
        sub = parts[1].lower() if len(parts) > 1 else "list"
        ws = str(getattr(self.session_state, "workspace_root", "") or "") or None
        runs_dir = _runs_dir(ws)

        if sub == "show" and len(parts) > 2:
            run_id = parts[2]
            matches = [p for p in _list_runs(runs_dir) if p.name.startswith(run_id)]
            if not matches:
                self._log(Text(f"No run matching '{run_id}'", style=themed("error")))
                return
            run_dir = matches[0]
            t = Text()
            t.append(f"Run: {run_dir.name}\n", style="bold")
            for label, fname in (
                ("Meta", "meta.json"),
                ("Summary", "summary.json"),
                ("Verdict", "user_verdict.json"),
            ):
                data = _load_json(run_dir / fname)
                if data:
                    t.append(f"\n{label}\n", style="bold")
                    for k, v in data.items():
                        t.append(f"  {k}: {v}\n", style="dim")
            self._log(t, transcript=True)
            return

        if sub == "grep":
            import re as _re

            if len(parts) < 3:
                self._log(Text("Usage: /log grep <pattern>", style=themed("error")))
                return
            pattern = parts[2]
            limit = 50
            for i, a in enumerate(parts):
                if a == "--limit" and i + 1 < len(parts):
                    try:
                        limit = int(parts[i + 1])
                    except ValueError:
                        pass
            try:
                rx = _re.compile(pattern, _re.IGNORECASE)
            except _re.error as e:
                self._log(Text(f"Invalid pattern: {e}", style=themed("error")))
                return

            def _scan() -> tuple[Text, int]:
                """Walk the run history and build the report, off the loop.

                Every call in here is synchronous filesystem work (`_list_runs`,
                `iterdir`, `exists`, `read_text`), so running it on the loop
                blocks the whole TUI for the length of the walk. It returns the
                report and the hit count instead of logging, because `self._log`
                touches widgets and must not run on a worker thread.
                """
                out = Text()
                out.append(f"grep '{pattern}'\n", style="bold")
                found = 0
                for run_dir in _list_runs(runs_dir):
                    turns_dir = run_dir / "turns"
                    if not turns_dir.exists():
                        continue
                    for turn in sorted(turns_dir.iterdir()):
                        for fname in ("prompt.txt", "response.json"):
                            fpath = turn / fname
                            if not fpath.exists():
                                continue
                            content = fpath.read_text(encoding="utf-8", errors="replace")
                            for lineno, line in enumerate(content.splitlines(), 1):
                                if rx.search(line):
                                    out.append(
                                        f"  {run_dir.name[:16]}/{turn.name}/{fname}:{lineno}  ",
                                        style="dim",
                                    )
                                    out.append(f"{line.strip()[:120]}\n")
                                    found += 1
                                    if found >= limit:
                                        out.append(f"  … stopped at {limit} hits\n", style="dim")
                                        return out, found
                return out, found

            t, hits = await asyncio.to_thread(_scan)
            if hits == 0:
                t.append(f"  (no matches for '{pattern}')\n", style="dim")
            self._log(t, transcript=True)
            return

        if sub not in ("list", ""):  # diff / verdict / frontier
            await self._passthrough_command(text)
            return

        # /log list → recent interactive SESSIONS. The .nova/runs/ turn format the
        # other subcommands read is only produced by the offline eval harness;
        # interactive work is recorded under ~/.nova/sessions instead, so list
        # from there (that's what "recent runs" means in normal use).
        from novacode_cli.session.session_persistence import SessionManager

        sm = self.session_manager or SessionManager()
        try:
            sessions = await asyncio.to_thread(sm.list_sessions, limit=20)
        except Exception:  # noqa: BLE001
            sessions = []
        t = Text()
        t.append("Recent sessions\n", style="bold")
        if not sessions:
            t.append("  (no sessions yet — start chatting to record one)\n", style="dim")
        else:
            for s in sessions:
                t.append(f"  {self._session_log_line(s)}\n", style="dim")
        self._log(t, transcript=True)

    @staticmethod
    def _session_log_line(s: Any) -> str:
        """One-line summary of a saved session for /log list."""
        sid = (getattr(s, "session_id", "") or "")[:8]
        model = getattr(s, "model_name", None) or "?"
        msgs = getattr(s, "message_count", 0)
        status = getattr(s, "task_status", "") or ""
        when = getattr(s, "last_active", "") or ""
        try:
            from datetime import datetime

            when = datetime.fromisoformat(when).strftime("%m-%d %H:%M")
        except (ValueError, TypeError):
            when = when[:16]
        task = getattr(s, "current_task", None)
        task_str = f"  · {task[:40]}" if task else ""
        return f"{sid}  {when}  msgs={msgs}  {status}  {model}{task_str}"

    # -- plan mode ------------------------------------------------------------
    def _active_agent(self) -> tuple[Any, Any]:
        """Route to the plan agent while plan mode is active, else the main agent.

        During /init a dedicated no-HITL agent (``_init_agent``) takes priority so
        the pipeline's `task` subagents can read/write files unattended — the
        shared session agent gates those tools and a subagent's interrupt is
        unresolvable (it bubbles out of `task`'s ainvoke as a GraphInterrupt).
        """
        init_agent = getattr(self, "_init_agent", None)
        if init_agent is not None:
            return init_agent, getattr(self, "_init_backend", None)
        if getattr(self.session_state, "plan_mode_enabled", False) and (
            getattr(self.session_state, "plan_agent", None) is not None
        ):
            return self.session_state.plan_agent, getattr(self.session_state, "plan_backend", None)
        return self.agent, self.backend

    async def _enable_plan_mode(self) -> bool:
        try:
            from novacode_cli.agents.plan_agent import create_plan_agent_with_config
            from novacode_cli.tools.plan_mode_tools import (
                ask_user_question,
                enter_plan_mode,
                exit_plan_mode,
                recent_plans,
            )

            model = getattr(self.session_state, "_model", None)
            if model is None:
                self._log(Text("Plan mode needs a model; none configured.", style=themed("error")))
                return False
            plan_agent, plan_backend = create_plan_agent_with_config(
                model=model,
                assistant_id=getattr(self.session_state, "_assistant_id", None) or "nova",
                tools=[ask_user_question, enter_plan_mode, exit_plan_mode, recent_plans],
                steering_instructions=getattr(self.session_state, "steering_instructions", None),
                auto_approve=getattr(self.session_state, "auto_approve", False),
                # Share the core agent's checkpointer + store so plan mode sees
                # the ongoing conversation (same thread_id) and persists.
                checkpointer=getattr(self.session_state, "_checkpointer", None),
                store=getattr(self.session_state, "_store", None),
            )
            self.session_state.plan_mode_enabled = True
            self._update_mode_badge()
            self.session_state.plan_content = None
            self.session_state.approved_plan_content = None
            if not getattr(self.session_state, "auto_approve", False):
                self.session_state.auto_approve = False
            self.session_state.plan_agent = plan_agent
            self.session_state.plan_backend = plan_backend
            return True
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"Plan mode failed: {ex}", style=themed("error")))
            self.session_state.plan_mode_enabled = False
            self._update_mode_badge()
            return False

    async def _maybe_run_approved_plan(self) -> None:
        """After a plan-mode turn, execute an approved plan via the main agent.

        Clears the agent's conversation context first (fresh thread_id, empty
        checkpointer state) so execution starts with a clean slate — just the
        plan, no history from the planning conversation. The TUI transcript is
        also cleared so the user sees a fresh execution view.
        """
        try:
            approved = self.session_state.consume_approved_plan()
        except Exception:  # noqa: BLE001
            approved = None
        try:
            if approved:
                # Checklist initialization is part of the same turn. Keep queued
                # commands/reports from replacing its worker before execution.
                self._turn_active = True
                try:
                    self.session_state.clear_plan_agent()
                except Exception:  # noqa: BLE001
                    pass

                # Clear conversation context so the agent starts fresh with
                # only the plan execution instruction — no planning history.
                # This is the same UI/remote session with a fresh model thread.
                session_id = getattr(self.session_state, "session_id", None)
                self.session_state.reset_conversation()
                if session_id is not None:
                    self.session_state.session_id = session_id
                transcript = self._transcript()
                if isinstance(transcript, TranscriptScroll):
                    transcript.reset_scrollback()
                await transcript.remove_children()
                self._show_home_banner()
                self._log(Text("● Plan approved — starting fresh execution…", style=themed("primary")))
                _tid = getattr(self.session_state, "thread_id", "?")
                from novacode_cli.agents.plan_execution import (
                    activate_plan_todo_guard,
                    build_plan_todos,
                    execution_prompt,
                )

                todos = build_plan_todos(approved)
                self.session_state.todos = todos
                self._todos = list(todos)
                self._todos_agent = None
                self._paint_todos(todos)
                try:
                    await self.agent.aupdate_state(
                        config={"configurable": {"thread_id": _tid}},
                        values={"todos": todos},
                        as_node="model",
                    )
                except Exception as ex:  # noqa: BLE001 — don't execute without a seeded checklist
                    self._log(
                        Text(
                            f"Could not initialize the approved plan checklist: {type(ex).__name__}",
                            style=themed("error"),
                        )
                    )
                    return

                prompt = execution_prompt(approved)
                session = self.session_state
                with activate_plan_todo_guard(
                    [todo["content"] for todo in todos],
                    is_planning=lambda: bool(getattr(session, "plan_mode_enabled", False)),
                ):
                    await self._stream_prompt(prompt)
                try:
                    _st = await self.agent.aget_state({"configurable": {"thread_id": _tid}})
                    remaining = [
                        item
                        for item in (_st.values.get("todos", []) if _st else [])
                        if item.get("status") != "completed"
                    ]
                    if remaining:
                        self._log(
                            Text(
                                f"Plan execution ended with {len(remaining)} open item(s).",
                                style=themed("warning"),
                            )
                        )
                except Exception:  # noqa: BLE001 — a state read must not replace the turn result
                    pass
        finally:
            if approved:
                self._turn_active = False
            # "Auto-approve edits" was scoped to this plan run — restore, so
            # the NEXT plan prompts for approval again instead of silently
            # self-approving (see the plan-approval modal handler).
            if getattr(self, "_plan_scoped_auto_approve", False):
                self._plan_scoped_auto_approve = False
                self.session_state.auto_approve = False

    async def _answer_question(self, request: dict) -> str | None:
        """Ask the way the ask_user_question tool's interrupt is asked; None when dismissed.

        Same surfaces as that tool: the question dock here, or the remote chat
        while a Telegram/Discord message is driving the session.
        """
        if self._remote_msg is not None:
            result = await self._ask_remote_question(request)
        else:
            result = await self._show_question_dock(request)
        answer = str(((result or {}).get("response") or {}).get("answer") or "").strip()
        return answer or None

    async def _ask_planner(self, planner: Any, question: str) -> str | None:
        """One free-text question for the planner (no options); None when dismissed."""
        return await self._answer_question(
            {"question": question, "options": [], "context": f"{planner.NAME} · planning"}
        )

    async def _ask_planner_questions(self, planner: Any, turn: Any) -> str | None:
        """The planner's questions, asked as Nova's ask_user_question tool asks them."""
        from novacode_cli.commands.claude_plan import answer_questions

        return await answer_questions(planner.NAME, turn, self._answer_question)

    async def _offer_planner_install(self, planner: Any, task: str) -> bool:
        """The planner's CLI is missing: install it, plan with Nova instead, or stop.

        Always False today: a fresh install is not logged in yet, so planning
        would only fail on auth -- the user is told how to log in instead.
        """
        choice = await self.push_screen_wait(
            PickScreen(
                f"{planner.NAME} is not installed",
                [
                    f"Install {planner.NAME} now  ({planner.INSTALL_LABEL}, then log in once)",
                    "Plan with Nova instead  (/plan)",
                    "Cancel",
                ],
                hint=f"{planner.COMMAND} runs the {planner.NAME} CLI · Enter choose · Esc cancel",
            )
        )
        if choice == 1:
            await self._run_plan(f"/plan {task}")
            return False
        if choice != 0:
            return False
        self._log(
            Text(f"Installing {planner.NAME}: {' '.join(planner.install_command())}", style=themed("primary"))
        )
        self._set_status(f"installing {planner.NAME}…")
        try:
            installed = await planner.install(
                lambda line: self._log(
                    Text(f"  {line}", style="dim"),
                    transcript=True,
                )
            )
        finally:
            self._set_status("ready")
        if not installed:
            self._log(
                Text(
                    f"{planner.NAME} was not found after the installer ran. Install it by hand "
                    f"({planner.DOCS_URL}), then retry {planner.COMMAND}.",
                    style=themed("error"),
                )
            )
            return False
        self._log(Text(f"● {planner.NAME} installed. {planner.LOGIN_HINT}", style=themed("success")))
        return False

    async def _planner_card(
        self,
        planner: Any,
        cwd: Any,
        verb: str = "is planning…",  # noqa: ANN401
    ) -> tuple[Any, Any]:
        """A collapsed card for one planning turn's steps, like a tool-call group.

        Returns ``(on_step, settle)``: ``on_step(line)`` adds a step (paths shown
        relative to the project), ``settle(state)`` sets the final title. One
        Static holds every line, so a long exploration adds one widget, not one
        per step.
        """
        steps: list[str] = []
        body = Static("", classes="planner-steps")
        card = Collapsible(body, title=f"◆ {planner.NAME} {verb}", collapsed=True)
        card.add_class("tool")
        await self._mount(card)
        root = str(cwd).rstrip("\\/")

        def title(state: str) -> str:
            count = f"{len(steps)} step{'' if len(steps) == 1 else 's'}"
            return f"◆ {planner.NAME} {state} · {count}"

        def on_step(step: str) -> None:
            for prefix in (root + "\\", root + "/"):
                step = step.replace(prefix, "")
            steps.append(step)
            body.update(Text("\n".join(f"◦ {s}" for s in steps), style="dim"))
            _retitle(card, title(verb))

        def settle(state: str) -> None:
            _retitle(card, title(state))

        return on_step, settle

    async def _run_claude_review(self, text: str) -> None:
        """/claude-review [focus]: Claude Code reviews headless; Nova reports."""
        from novacode_cli.commands import claude_plan

        await self._run_external_review(claude_plan, text)

    async def _run_codex_review(self, text: str) -> None:
        """/codex-review [focus]: Codex reviews in a read-only sandbox; Nova reports."""
        from novacode_cli.commands import codex_plan

        await self._run_external_review(codex_plan, text)

    async def _run_external_review(self, reviewer: Any, text: str) -> None:  # noqa: ANN401
        """Another agent's CLI reviews the code read-only, then Nova reports.

        The reviewer's report (findings with fixes) is shown as a collapsed card
        and handed to Nova, which checks each finding against the code and tells
        the user what holds up. Nothing is changed until the user asks.
        """
        from novacode_cli.commands import claude_plan, planner_usage
        from novacode_cli.config.config import settings

        name, command = reviewer.NAME, reviewer.REVIEW_COMMAND
        parts = text.split(maxsplit=1)
        focus = parts[1].strip() if len(parts) > 1 else ""
        if reviewer.executable() is None:
            self._log(
                Text(
                    f"{name} is not installed. Run {reviewer.COMMAND} once to install it, "
                    f"or see {reviewer.DOCS_URL}.",
                    style=themed("warning"),
                )
            )
            return
        cwd = settings.get_workspace_root()
        root = str(cwd)
        prompt = focus or "The current changes (uncommitted, else the last commit)."
        session: str | None = None
        ask = prompt
        if focus.lower() == "resume":
            saved = planner_usage.interrupted(command, root)
            if not saved:
                self._log(Text(f"No interrupted {name} review to resume here.", style=themed("warning")))
                return
            session, prompt = saved["session"], saved["task"]
            ask = claude_plan.resume_review_prompt(prompt)
            self._log(Text(f"Resuming {name}'s review: {prompt[:120]}", style="dim"))

        def on_session(session_id: str) -> None:
            planner_usage.remember_session(command, root, session_id, prompt)

        resume_hint = f"{command} resume continues this review."
        on_step, settle = await self._planner_card(reviewer, cwd, verb="is reviewing…")
        # Telegram/Discord: a review takes minutes; say so (no-op locally).
        self._remote_send(f"◆ {name} is reviewing ({prompt[:200]}). This can take a few minutes.")
        self._turn_active = True
        self._set_status(f"{name} is reviewing…")
        turn = None
        try:
            turn = await reviewer.run_turn(
                ask,
                cwd,
                session_id=session,
                on_step=on_step,
                on_session=on_session,
                **reviewer.REVIEW_ARGS,
            )
        except asyncio.CancelledError:
            if planner_usage.interrupted(command, root):
                self._log(Text(f"{name} stopped. {resume_hint}", style=themed("warning")))
                self._remote_send(f"◆ {name} stopped. {resume_hint}")
            raise
        finally:
            self._turn_active = False
            self._set_status("ready")
            settle("stopped" if turn is None or turn.error else "reviewed")
        if turn.error:
            hint = f"\n{resume_hint}" if planner_usage.interrupted(command, root) else ""
            self._log(Text(f"{command} stopped: {turn.error}{hint}", style=themed("error")))
            return
        planner_usage.forget_session(command, root)
        self._remote_send(f"◆ {name} finished its review. Nova is checking the findings…")
        report = turn.text.strip() or "(the reviewer returned an empty report)"
        card = Collapsible(
            Static(Markdown(report)), title=f"◆ {name}'s review report", collapsed=True
        )
        card.add_class("tool")
        await self._mount(card)
        await self._stream_prompt(claude_plan.review_handoff(name, prompt, report))

    async def _run_claude_plan(self, text: str) -> None:
        """/claude-plan <task>: Claude Code plans in its plan mode (``commands/claude_plan``)."""
        from novacode_cli.commands import claude_plan

        await self._run_external_plan(claude_plan, text)

    async def _run_codex_plan(self, text: str) -> None:
        """/codex-plan <task>: Codex plans in a read-only sandbox (``commands/codex_plan``)."""
        from novacode_cli.commands import codex_plan

        await self._run_external_plan(codex_plan, text)

    async def _run_external_plan(self, planner: Any, text: str) -> None:
        """Another agent's CLI plans headless; Nova approves and implements.

        ``planner`` is a module such as ``commands.claude_plan``. Its questions
        are answered in Nova's question dock and resume the same session. The
        finished plan goes through Nova's plan approval, and an approved plan
        is executed by Nova exactly as /plan's is (``_maybe_run_approved_plan``).
        Esc stops the planner; Esc in the dock ends the planning.
        """
        from novacode_cli.commands import claude_plan, planner_usage
        from novacode_cli.config.config import settings

        name, label = planner.NAME, Text(planner.NAME, style=f"bold {planner.COLOR}")
        parts = text.split(maxsplit=1)
        task = parts[1].strip() if len(parts) > 1 else ""
        cwd = settings.get_workspace_root()
        root = str(cwd)
        if not task:
            self._log(
                Text(
                    f"Usage: {planner.COMMAND} <what to build or change>, or "
                    f"{planner.COMMAND} resume to continue an interrupted planning",
                    style=themed("warning"),
                )
            )
            return
        session: str | None = None
        prompt = claude_plan.plan_prompt(task)
        if task.lower() == "resume":
            saved = planner_usage.interrupted(planner.COMMAND, root)
            if not saved:
                self._log(Text(f"No interrupted {name} planning to resume here.", style=themed("warning")))
                return
            session, task = saved["session"], saved["task"]
            prompt = claude_plan.resume_plan_prompt(task)
            self._log(Text(f"Resuming {name}'s planning: {task[:120]}", style="dim"))
        if planner.executable() is None and not await self._offer_planner_install(planner, task):
            return

        def on_session(session_id: str) -> None:
            planner_usage.remember_session(planner.COMMAND, root, session_id, task)

        resume_hint = f"{planner.COMMAND} resume continues this planning."
        while True:
            on_step, settle = await self._planner_card(planner, cwd)
            self._turn_active = True
            self._set_status(f"{name} is planning…")
            turn = None
            try:
                turn = await planner.run_turn(
                    prompt, cwd, session_id=session, on_step=on_step, on_session=on_session
                )
            except asyncio.CancelledError:
                if planner_usage.interrupted(planner.COMMAND, root):
                    self._log(Text(f"{name} stopped. {resume_hint}", style=themed("warning")))
                    self._remote_send(f"◆ {name} stopped. {resume_hint}")
                raise
            finally:
                self._turn_active = False
                self._set_status("ready")
                settle(
                    "stopped"
                    if turn is None or turn.error
                    else "planned"
                    if turn.plan is not None
                    else "has questions"
                )
            if turn.error:
                hint = (
                    f"\n{resume_hint}" if planner_usage.interrupted(planner.COMMAND, root) else ""
                )
                self._log(Text(f"{planner.COMMAND} stopped: {turn.error}{hint}", style=themed("error")))
                return
            session = turn.session_id
            if turn.text:
                await self._add_message(label, "nova", Markdown(turn.text))
            if turn.plan is None:  # the planner asked something
                answers = await self._ask_planner_questions(planner, turn)
                if answers is None:
                    planner_usage.forget_session(planner.COMMAND, root)
                    self._log(Text("Planning ended; nothing was changed.", style=themed("warning")))
                    return
                prompt = answers
                continue
            choice = await NovaApp._ask_plan_approval(
                self, turn.plan, f"{name}'s plan requires approval"
            )
            if choice in ("auto", "manual"):
                planner_usage.forget_session(planner.COMMAND, root)
                # Both choices are an explicit user approval. "Auto" only
                # changes permissions for the subsequent implementation run.
                from novacode_cli.tools.plan_mode_tools import persist_approved_plan

                try:
                    saved = await asyncio.to_thread(
                        persist_approved_plan, turn.plan, auto_approved=False
                    )
                    if saved:
                        self._log(Text(f"Plan saved to {saved}", style="dim"))
                except OSError:
                    self._log(Text("The approved plan could not be saved to disk.", style=themed("warning")))
                if choice == "auto":
                    # Scoped to this plan's run, as in the /plan approval handler.
                    if not getattr(self.session_state, "auto_approve", False):
                        self._plan_scoped_auto_approve = True
                    self.session_state.auto_approve = True
                self.session_state.set_approved_plan(turn.plan)
                await self._maybe_run_approved_plan()
                return
            feedback = await self._ask_planner(planner, f"What should {name} change in the plan?")
            if feedback is None:
                planner_usage.forget_session(planner.COMMAND, root)
                self._log(Text("Planning ended; nothing was changed.", style=themed("warning")))
                return
            prompt = claude_plan.revise_plan_prompt(feedback)

    async def _run_plan(self, text: str) -> None:
        """Native /plan: status / off / enable (+ optional prompt)."""
        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        low = args.lower()
        if (
            getattr(self.session_state, "browser_mode_enabled", False)
            and self._turn_running()
            and low != "status"
        ):
            self.notify("Wait for the browser request to finish before changing modes.")
            return
        if low == "status":
            enabled = getattr(self.session_state, "plan_mode_enabled", False)
            self._log(
                Text(
                    f"Plan mode: {'enabled' if enabled else 'disabled'}",
                    style=themed("primary") if enabled else "dim",
                ),
                transcript=True,
            )
            return
        if low == "off":
            self.session_state.plan_mode_enabled = False
            self._update_mode_badge()
            try:
                self.session_state.clear_plan_agent()
            except Exception:  # noqa: BLE001
                pass
            return
        if not await self._enable_plan_mode():
            return
        if args:
            await self._stream_prompt(args)

    async def _run_goal(self, text: str) -> None:
        """Manage the thread's goal and its autonomous execution.

        Usage:
          /goal <description>   — set the goal and kick off the agent
          /goal                 — show the current goal
          /goal pause|resume    — control continuation
          /goal budget <turns>  — set the turn budget
          /goal clear           — remove the active goal
        """
        from novacode_cli.commands.side_commands import handle_goal_command

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""

        # Shared parse + state mutation (kept identical across TUI / REPL / remote).
        result = handle_goal_command(self.session_state, args)

        if result.action in {"status", "pause", "budget", "rubric-clear", "rubric-set"}:
            self._update_mode_badge()
            self._log(Text(result.message, style="dim"), transcript=result.action == "status")
            if result.action != "status":
                await self._save_session()
            return

        if result.action == "clear":
            self._update_mode_badge()
            self._log(Text("Goal cleared.", style=themed("warning")))
            await self._save_session()
            return

        if result.action == "usage":
            self._log(Text(result.message, style="dim"), transcript=True)
            return

        # Setting or resuming a goal starts its next agent turn.
        self._update_mode_badge()
        t = Text()
        t.append(
            "◇ Goal resumed\n" if result.action == "resume" else "◇ Goal set\n",
            style=f"bold {self._palette.accent}",
        )
        t.append(result.goal or "", style="italic")
        self._log(t, transcript=True)

        if result.kickoff:
            await self._stream_prompt(result.kickoff)

    # -- btw (concurrent side-channel question with web search) ----------------

    def _get_btw_agent(self) -> Any:
        """Return the cached btw agent (shared process-wide with the remote bridge)."""
        from novacode_cli.commands.side_commands import get_btw_agent

        return get_btw_agent()

    async def _run_btw(self, text: str) -> None:
        """Dispatch a /btw side question — runs concurrently with the main agent."""
        import uuid

        parts = text.split(maxsplit=1)
        question = parts[1].strip() if len(parts) > 1 else ""

        if not question:
            self._log(Text("Usage: /btw <question>", style="dim"))
            return

        try:
            agent = self._get_btw_agent()
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"↩ btw: could not start web-search agent — {ex}", style=themed("error")))
            return

        thread_id = f"btw-{uuid.uuid4().hex[:12]}"
        self._btw_worker(question, agent, thread_id)

    @work(group="btw")
    async def _btw_worker(self, question: str, agent: Any, thread_id: str) -> None:
        """Run the btw question on its own thread, concurrently with the main agent.

        Uses a dedicated ``group="btw"`` work group so it never blocks — or is
        blocked by — the main ``group="turn"`` agent. Multiple /btw calls queue
        within the "btw" group and run one at a time (sequential but not blocking
        the main UI).
        """
        from novacode_cli.agent_stream import run_agent_stream
        from novacode_cli.ui_events import AssistantMessage, Done, Error

        # Minimal session-state shim: only thread_id matters for the btw agent
        # (no checkpointer sharing, no goal/plan injection).
        class _BtwSession:
            def __init__(self) -> None:
                self.thread_id = thread_id
                self.active_goal: str | None = None
                self.plan_mode_enabled: bool = False
                self.auto_approve: bool = True

        btw_state = _BtwSession()

        q_short = question if len(question) <= 55 else question[:52] + "…"
        # Show a transient "btw thinking" note while the request is in flight.
        indicator = Static(
            Text(f"↩ btw: {q_short}…", style="dim italic"),
            classes="logline",
        )
        self._close_tool_group()
        await self._transcript().mount(indicator)
        self._scroll_end()

        answer_parts: list[str] = []
        try:
            async for e in run_agent_stream(
                question,
                agent,
                "btw-agent",
                btw_state,
                backend=None,
                seen_message_ids=set(),
            ):
                if isinstance(e, AssistantMessage):
                    answer_parts.append(e.text)
                elif isinstance(e, (Done, Error)):
                    break
                # ToolCall / ToolResult / StatusUpdate / TextDelta — silently
                # consumed; tool activity is invisible to the user by design.
        except asyncio.CancelledError:
            indicator.remove()
            return
        except Exception as ex:  # noqa: BLE001
            indicator.update(Text(f"↩ btw failed: {ex}", style=themed("error")))
            return

        # Replace the "thinking" indicator with the finished answer card.
        answer = "\n\n".join(answer_parts).strip() or "(no response)"
        title_q = question if len(question) <= 50 else question[:47] + "…"
        body = Static(Markdown(answer), classes="btw-body")
        card = Collapsible(body, title=f"↩ btw: {title_q}", collapsed=False)
        card.add_class("btw-card")
        await indicator.remove()
        self._close_tool_group()
        await self._transcript().mount(card)
        self._prune_transcript()
        self._scroll_end()

    def _schedule_nova_update_check(self) -> None:
        self.run_worker(self._check_nova_update(), name="nova-update-check", group="nova-updates")

    async def _check_nova_update(self, *, force: bool = False) -> None:
        import os

        from novacode_cli.updates import check_for_update, release_details

        if not force and os.environ.get("NOVA_DISABLE_UPDATE_CHECK", "").lower() in {
            "1",
            "true",
            "yes",
        }:
            return
        status = await asyncio.to_thread(check_for_update, force=force)
        if status.available:
            if force or getattr(self, "_notified_nova_update", None) != status.latest:
                from novacode_cli.tui.update_notice import UpdateNotice

                status = await asyncio.to_thread(release_details, status)
                # Another check may have finished while release notes were loading.
                if not force and getattr(self, "_notified_nova_update", None) == status.latest:
                    return
                self._notified_nova_update = status.latest
                release = status.release_title or f"NovaCode update ({status.latest[:12]})"
                message = f"{release} is available. View its changelog below or use /update."
                await self._transcript().mount(UpdateNotice(status))
                self._prune_transcript()
                self._scroll_end()
                self.notify(message, title="Nova update", timeout=12)
        elif force:
            self._log(
                Text(
                    f"Could not check for updates: {status.error}"
                    if status.error
                    else "Nova is up to date.",
                    style=themed("warning") if status.error else "dim",
                )
            )

    async def _run_update_check(self, _text: str) -> None:
        """/update: download the release while Nova keeps working, then offer the restart."""
        if getattr(self, "_update_downloading", False):
            self.notify("The update is still downloading.", title="Nova update")
            return
        self.run_worker(self._download_then_offer_restart(), group="update-download")

    async def _download_then_offer_restart(self) -> None:
        from novacode_cli.updates import check_for_update, prefetch_update, release_details

        self._update_downloading = True
        try:
            self.notify("Checking for updates…", title="Nova update", timeout=3)
            status = await asyncio.to_thread(check_for_update, force=True)
            if status.error:
                self.notify(
                    f"Could not check for updates: {status.error}",
                    title="Nova update",
                    severity="warning",
                )
                return
            if not status.available:
                self.notify(
                    f"NovaCode {status.current[:12]} is the latest.", title="Nova update"
                )
                return
            self._notified_nova_update = status.latest
            status = await asyncio.to_thread(release_details, status)
            version = status.release_version or status.latest[:12]
            panel = self.query_one("#update-download", UpdateDownload)
            if getattr(self, "_update_ready", None) != status.latest:
                panel.downloading(version, 0.0, "Starting the download")

                def progress(fraction: float, label: str) -> None:
                    # uv's output arrives on the download thread.
                    self.call_from_thread(panel.downloading, version, fraction, label)

                try:
                    await asyncio.to_thread(prefetch_update, status, on_progress=progress)
                except OSError as error:
                    panel.hide()
                    self.notify(
                        f"{error}\n\nRun /update to try again.",
                        title="Nova update",
                        severity="error",
                        timeout=15,
                    )
                    return
                self._update_ready = status.latest
        finally:
            self._update_downloading = False
        panel.ready(status, version)

    @on(Button.Pressed, "#project-rooms")
    def action_rooms(self) -> None:
        """Open project conversations without starting agent work."""
        self._run_rooms("")

    def _run_rooms(self, _text: str) -> None:
        from novacode_cli.config.config import settings
        from novacode_cli.tui.rooms import RoomsScreen

        self.push_screen(
            RoomsScreen(Path(settings.get_workspace_root()), str(self.session_state.thread_id))
        )

    def _run_teammates(self, _text: str) -> None:
        """Connect to the profile's detached local teammate."""
        from novacode_cli.tui.teammate_updates import TeammateFeed
        from novacode_cli.tui.teammates import TeammatesScreen

        if not hasattr(self, "_teammate_feed"):
            self._teammate_feed = TeammateFeed(self)
            self.set_interval(2, self._teammate_feed.refresh)
        self.push_screen(TeammatesScreen())

    @work(group="computer-command")
    async def _run_computer(self, text: str) -> None:
        """Control this session's opt-in guest without running VM work on the UI loop."""
        import webbrowser

        from novacode_cli.computer.runtime import get_computer

        parts = text.split()
        action = parts[1].lower() if len(parts) == 2 else "status" if len(parts) == 1 else ""
        if action not in {"start", "preview", "pause", "resume", "stop", "status"}:
            self._log(Text("Usage: /computer start|preview|pause|resume|stop|status"))
            return
        if action == "start" and self._sandbox_id:
            self._log(Text("Computer controls require a local Nova session.", style=themed("warning")))
            return
        sid = self.session_state.session_id or self.session_state.thread_id
        try:
            computer = get_computer(sid)
            if action in {"start", "preview"}:
                url = computer.preview_url()
                self._log(Text(f"Computer preview: {url}", style=f"link {url}"), transcript=True)
                await asyncio.to_thread(webbrowser.open, url)
            if action == "start":
                self._log(
                    Text(
                        "Preparing a local Linux VM (2 CPUs, 4 GiB RAM). "
                        "First startup downloads the guest image. QEMU must be installed…"
                    )
                )
            status = await computer.call("status" if action == "preview" else action)
            message = f"Computer: {status['phase']}"
            if status.get("error"):
                message += f" · {status['error']}"
            elif status["phase"] == "starting":
                message += f" · {status['stage']} · {status['elapsed_seconds']}s elapsed"
            if status["phase"] == "ready":
                if status["paused"]:
                    message += " · input paused"
                message += ". Ask Nova to use its computer; /computer preview opens the live view."
            self._log(Text(message), transcript=True)
        except Exception as exc:
            self._log(Text(f"Computer: {exc}", style=themed("warning")))
        finally:
            from novacode_cli.tui.windows_input import restore_input_mode

            restore_input_mode(getattr(self, "_driver", None), force=True)

    async def _update_and_restart(self) -> None:
        """Start one update preparation and keep failures visible without exiting."""
        if getattr(self, "_update_preparing", False):
            self.notify("Update preparation is already running.", title="Nova update")
            return
        self._update_preparing = True
        try:
            self._set_status("checking whether Nova can update…")
            self.notify("Checking running sessions before updating…", title="Nova update")
            await self._prepare_update_restart()
        except Exception as error:  # noqa: BLE001 — keep the current installation/session usable
            logger.exception("Update preparation failed")
            self._log(Text(f"Update not started: {error}", style=themed("error")))
        finally:
            self._update_preparing = False
            from novacode_cli import updates

            if updates.restart_request is None:
                self._set_status("working" if self._turn_running() else "ready")

    async def _prepare_update_restart(self) -> None:
        """/update's "Update now": save, close the TUI, then update and come back.

        The install itself runs after Nova exits (``updates.restart_after_update``,
        called from ``main``), in this terminal with ``nova update``'s progress,
        and Nova restarts into this session. On Windows a fresh interpreter takes
        over once this one exits, so uv can replace loaded native modules. A
        running turn is stopped first and continued after the restart.
        """
        from novacode_cli import updates

        from novacode_cli.update_guard import check_update_blockers

        supervisor = getattr(self, "_session_supervisor", None)
        owned = (
            {
                child.proc.pid
                for child in supervisor.list()
                if child.proc is not None and child.alive
            }
            if supervisor is not None
            else set()
        )
        try:
            await asyncio.to_thread(check_update_blockers, ignore_pids=owned)
        except (OSError, ValueError) as error:
            self._log(Text(f"Update not started: {error}", style=themed("warning")))
            return

        running = self._turn_running()
        if running:
            choice = await self.push_screen_wait(
                PickScreen(
                    "Nova is working on a turn",
                    ["Stop it, update, and continue it after the restart", "Cancel"],
                    hint="The session is saved first · Enter choose · Esc cancel",
                )
            )
            if choice != 0:
                return
            await self._stop_main_turn()
            for _ in range(100):  # the cancel lands within a step
                if not self._turn_running():
                    break
                await asyncio.sleep(0.05)
            if self._turn_running():
                self._log(
                    Text(
                        "Update not started: the turn is still stopping. Retry /update once it stops.",
                        style=themed("warning"),
                    )
                )
                return
        self._set_status("saving the session before the update…")
        if not await self._save_session(pane=getattr(self, "_root_pane", None)):
            self._log(
                Text(
                    "Update not started: could not save the session. Retry /save, then /update.",
                    style=themed("error"),
                )
            )
            return
        session_id = getattr(self.session_state, "session_id", None)
        manager = self.session_manager
        saved = bool(session_id and manager and manager.load_session_meta(session_id))
        updates.restart_request = {"session": session_id if saved else None, "continue": running}
        self.exit()

    async def _run_compact(self, text: str) -> None:
        """Compact the conversation natively (spinner + result component)."""
        from novacode_cli.compaction import compact_conversation
        from novacode_cli.config.model_create import create_model

        parts = text.split(maxsplit=1)
        focus = parts[1].strip() if len(parts) > 1 else None
        self._turn_active = True
        self._turn_start = time.monotonic()
        self._set_status("compacting…")
        try:
            # Summarize with the SESSION's live model (honors an in-session /model
            # switch), falling back to config only if none is set.
            model = getattr(self.session_state, "_model", None) or _quiet_call(create_model)
            # Resolve the agent dir so durable learnings can be persisted to memory.
            agent_dir = None
            try:
                from novacode_cli.config.config import settings

                if getattr(self, "assistant_id", None):
                    agent_dir = settings.get_agent_dir(self.assistant_id)
            except Exception:  # noqa: BLE001 — persistence is best-effort
                agent_dir = None
            result = await compact_conversation(
                agent=self.agent,
                model=model,
                thread_id=self.session_state.thread_id,
                focus_instructions=focus,
                # The tracker's effective window (accounts for Ollama num_ctx) so
                # the summarizer input is budgeted to what this model can accept.
                context_window=getattr(self.token_tracker, "context_window_size", None),
                agent_dir=agent_dir,
            )
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"/compact failed: {ex}", style=themed("error")))
            return
        finally:
            self._turn_active = False
            self._set_status("ready")
        if getattr(result, "success", False):
            if self.token_tracker is not None:
                try:
                    # reset() clears the stale pre-compaction peak; recompute the
                    # breakdown from the actual post-compaction messages so ctx%
                    # is accurate immediately (not just after the next turn).
                    self.token_tracker.reset()
                    await self._update_context_breakdown()
                except Exception:  # noqa: BLE001
                    pass
                self._refresh_status()
            # A compaction is a one-off housekeeping event, not conversation
            # content: it collapses to a single line so it never buries the
            # transcript, and expands on demand for the stats and the summary.
            learnings = getattr(result, "learnings", "") or ""
            summary = getattr(result, "summary", "") or ""
            body = Text()
            body.append(
                f"messages: {result.messages_before} → {result.messages_after}\n",
                style="dim",
            )
            body.append(f"tokens saved: ~{result.tokens_saved:,}\n", style="dim")
            if learnings:
                # `learnings` is the summary text itself, written as ONE memory
                # entry — counting its newlines reported "42 learnings" for a
                # 42-line summary, which overstated what was saved.
                body.append("◈ summary preserved to memory\n", style=themed("success"))
            body_widgets = [Static(body)]
            if summary:
                body_widgets.append(Static(Markdown(summary)))
            card = Collapsible(
                Vertical(*body_widgets, classes="compact-body"),
                title=(
                    f"● Conversation compacted  ·  "
                    f"{result.messages_before} → {result.messages_after} msgs  ·  "
                    f"~{result.tokens_saved:,} tokens saved"
                ),
                collapsed=True,
            )
            card.add_class("compact-card")
            self._close_tool_group()
            await self._transcript().mount(card)
            self._prune_transcript()
            self._scroll_end(force=False)
        else:
            self._log(
                Text(
                    f"Compaction skipped: {getattr(result, 'error', '') or 'unknown'}",
                    style=themed("warning"),
                )
            )

    async def _run_save(self) -> None:
        """Manually persist the session (native confirmation)."""
        if self.session_manager is None:
            self._log(Text("Session saving is unavailable.", style=themed("warning")))
            return
        await self._save_session()
        sid = str(getattr(self.session_state, "session_id", "") or "")[:8]
        self._log(
            Text(
                f"● Session saved — resume with:  nova --continue {sid}",
                style=themed("success"),
            )
        )

    async def _run_clear(self, *, preserve_previous: bool = False) -> bool:  # noqa: PLR0915 - Existing session lifecycle.
        """Start a fresh chat — a total reset. Save the current conversation first.

        Clearing only the transcript would leave the agent's full history in the
        checkpointer (same thread_id), so it would still "remember" everything.
        A real reset assigns a new thread_id + session_id (fresh checkpointer
        state) AND clears every piece of carried-over context — todos, steering
        instructions, and plan mode — then drops per-conversation UI/tracking
        state and re-baselines token usage. Long-term memory, the Nova learning
        store, and the agent itself are preserved. The previous conversation is
        saved first so nothing is lost.
        With preserve_previous, a failed save aborts before changing any conversation state.
        """
        saved = self.session_manager is not None
        # /clear hides the old chat from continuation pickers; a handoff keeps
        # the previous conversation available under its original identity.
        saved_ok = await self._save_session(cleared=not preserve_previous)
        if preserve_previous and not saved_ok:
            self.notify(
                "Could not save the current chat. Passing continuation was stopped; "
                "your conversation and draft are unchanged.",
                severity="warning",
            )
            return False
        # Distil this conversation's un-reviewed work before it's gone.
        await self._consolidate_learning()
        # Belt-and-suspenders: explicitly mark the session cleared even if the
        # save above early-returned (e.g. the checkpointer read timed out or had
        # no messages) but a prior /save had already written it as not-cleared.
        if self.session_manager is not None and not preserve_previous:
            try:
                self.session_manager.mark_cleared(self.session_state.session_id)
            except Exception:  # noqa: BLE001
                pass

        cleared_session_id = getattr(self.session_state, "session_id", "") or ""
        try:
            from novacode_cli.commands.share_handler import stop_session_shares

            stop_session_shares(cleared_session_id)
        except Exception:  # noqa: BLE001 — clearing the chat must still succeed
            pass
        # Total reset of session/conversation state: new thread+session id
        # (empty checkpointer state), cleared todos / steering / plan mode.
        self.session_state.reset_conversation()

        try:
            from novacode_cli.artifacts.registry import bind_session as bind_artifacts
            from novacode_cli.artifacts.registry import get_registry as get_artifact_registry

            bind_artifacts(
                getattr(self.session_state, "session_id", "") or "",
                getattr(self.session_manager, "sessions_dir", None),
            )
            self._artifact_registry = get_artifact_registry()
            self._refresh_artifacts_component()
        except Exception:  # noqa: BLE001
            pass

        self._refresh_session_identity()

        # Re-own the live sandbox to the new session so resume reconnects to it
        # and the orphan sweep never reclaims a container the new chat still uses
        # (the container's Docker label is immutable; the registry is the source
        # of truth for ownership).
        if self._sandbox_id:
            try:
                from novacode_cli.integrations import sandbox_registry

                sandbox_registry.retie(self._sandbox_id, self.session_state.session_id)
            except Exception:  # noqa: BLE001
                pass

        # Drop per-conversation UI/tracking state.
        self._reset_streaming()
        self._routed_model_name = None
        self._refresh_info_bar()
        self._reset_subagents()
        self._paint_subagents()
        self._clear_live_steers()
        self._todos = []
        self._todos_agent = None
        self._paint_todos(None)
        self._seen.clear()
        self._restored_messages = []
        # Discard anything queued for the (now-cleared) conversation.
        self._deferred_commands.clear()
        self._deferred_prompts.clear()
        # Stale background-task completion notes must not bleed into the new chat.
        self._pending_job_notes.clear()
        # Attached images are conversation context (re-attached to every turn) —
        # clear them so the fresh chat doesn't inherit the old conversation's images.
        if self.image_tracker is not None:
            try:
                self.image_tracker.clear()
            except Exception:  # noqa: BLE001
                pass

        transcript = self._transcript()
        if isinstance(transcript, TranscriptScroll):
            transcript.reset_scrollback()
        await transcript.remove_children()

        # Re-baseline context/token accounting for the fresh chat.
        if self.token_tracker is not None:
            try:
                self.token_tracker.reset(reset_session=True)
            except Exception:  # noqa: BLE001
                pass
        # Tools still ship with an empty conversation. Rebuild the same full
        # estimate as /context instead of displaying the prompt-only baseline.
        await self._update_context_breakdown()
        # Paint the home panels after resetting the old conversation's usage.
        self._show_home_banner()
        # Plan/steer were cleared above — refresh the input badge to match.
        self._update_mode_badge()
        self._refresh_usage_metrics()

        self._log(
            Text(
                "● Started a new chat" + (" — previous conversation saved." if saved else "."),
                style=themed("success"),
            )
        )
        return True

    def _banner_compact(self, height: int | None) -> bool:
        """A tight rain box: the dashboard's, or a window too short for the full one."""
        from novacode_cli.brand import TALL_MIN_HEIGHT

        return bool(self._home_dashboard_enabled) or (
            height is not None and height < TALL_MIN_HEIGHT
        )

    def _show_home_banner(self) -> None:
        """Show the Matrix lockup in the chosen home layout."""
        if self._home_style not in {"dashboard", "classic", "signal"}:
            self._set_home_visible(visible=True)
            return
        try:
            try:
                width, height = self.size.width or None, self.size.height or None
            except Exception:  # noqa: BLE001
                width = height = None
            art = self._home_banner_art(width, height)
            compact = self._banner_compact(height)
            viewport_height = (
                max(1, (height or 30) - 5) if self._home_style in {"classic", "signal"} else None
            )
            rain = self._home_banner
            if isinstance(rain, MatrixRain) and rain.is_mounted:
                rain.reflow(
                    art,
                    width,
                    compact=compact,
                    viewport_height=viewport_height,
                    matrix3=self._home_style == "signal",
                )
                self._set_home_visible(visible=True)
                return
            rain = MatrixRain(
                matrix3=self._home_style == "signal",
                art=art,
                width=width,
                compact=compact,
                viewport_height=viewport_height,
                animate=self._matrix_rain_enabled(),
                fps=min(15, self._animation_fps)
                if self._low_resource_mode
                else self._animation_fps,
            )
            self._home_banner = rain
            self.query_one("#home-banner-slot", Vertical).mount(rain)
            self._set_home_visible(visible=True)
        except Exception:  # noqa: BLE001
            self._home_banner = None

    def _home_banner_art(self, width: int | None, height: int | None) -> str:
        """Keep Classic's wordmark low beside the portrait, using the shared art."""
        from novacode_cli._version import __version__
        from novacode_cli.brand import art_for

        classic = self._home_style in {"classic", "signal"}
        return art_for(
            width=(width - 3 if width is not None and classic else width),
            height=0 if self._home_style == "dashboard" else height,
            version=__version__,
            lower_wordmark=classic,
        )

    def _set_home_visible(self, *, visible: bool) -> None:
        """Keep the dashboard tied to the empty-chat state."""
        with _batched_restyle(self):
            NovaApp._set_home_visible_now(self, visible=visible)

    def _set_home_visible_now(self, *, visible: bool) -> None:
        self._home_visible = visible
        root = self._root_screen or self.screen
        styled = visible and self._home_style in STYLED_HOME_STYLES
        home_classes = {f"{style}-home" for style in STYLED_HOME_STYLES} | {
            "home",
            "classic-home",
            "signal-home",
            "styled-home",
            "scene-roomy",
        }
        classes = set(root.classes) - home_classes
        if visible and self._home_dashboard_enabled:
            classes.add("home")
        if visible and self._home_style in {"classic", "signal"}:
            classes.add("classic-home")
            if self._home_style == "signal":
                classes.add("signal-home")
        if styled:
            classes.update({"styled-home", f"{self._home_style}-home"})
        if (
            visible
            and self.size.width >= PORTRAIT_HOME_MIN_WIDTH
            and self.size.height >= PORTRAIT_HOME_MIN_HEIGHT
        ):
            classes.add("scene-roomy")
        if classes != root.classes:
            root.set_classes(classes)
        self._apply_interface_style()
        rain = self._home_banner
        if isinstance(rain, MatrixRain):
            rain.set_animation_enabled(
                visible
                and self._home_style in {"dashboard", "classic", "signal"}
                and self._matrix_rain_enabled()
            )
        if visible:
            self._apply_responsive_layout()
            self._refresh_home_dashboard()
        self._paint_home_scene()
        self._schedule_status_tick()

    def _refresh_home_dashboard(self) -> None:
        """Refresh session facts and schedule one local resource sample."""
        if not self._home_visible and self._home_style not in CONVERSATION_STYLES:
            return
        self._refresh_home_style()
        if not self._home_visible or not self._home_dashboard_enabled:
            return
        try:
            intro_widget = self.query_one("#home-intro", Static)
            workspace_widget = self.query_one("#home-workspace", Static)
            model_widget = self.query_one("#home-model", Static)
            tasks_widget = self.query_one("#home-tasks", Static)
            context_widget = self.query_one("#home-context", Static)
        except NoMatches:
            # The refresh timer can fire after teardown removes these widgets.
            return
        from novacode_cli.config.config import settings

        pal = self._palette
        intro = Text()
        intro.append("What are we building?\n", style=f"bold {pal.text}")
        intro.append("Choose a starting point, or describe your task below.\n", style=pal.muted)
        # Route through _paint: identity skip + repaint-only frames. Six whole
        # screen arranges every 2s otherwise, though nothing about these cards'
        # size changes between refreshes.
        _paint(intro_widget, intro)
        _paint(
            workspace_widget,
            Text(
                str(settings.get_workspace_root()),
                style=f"bold {pal.success}",
                no_wrap=True,
                overflow="ellipsis",
            ),
        )
        workspace_widget.tooltip = str(settings.get_workspace_root())
        model = Text(no_wrap=True, overflow="ellipsis")
        model.append("MODEL\n", style=f"bold {pal.accent}")
        model.append(self._routed_model_name or self.model_name or "unknown", style=pal.text)
        if self._model_provider:
            model.append(f"\n{self._model_provider}", style=pal.muted)
        _paint(model_widget, model)
        registry = getattr(self, "_task_registry", None)
        active = registry.active_count() if registry is not None else 0
        tasks = Text()
        tasks.append("BACKGROUND TASKS\n", style=f"bold {pal.accent}")
        tasks.append(
            f"{active} background job{'s' if active != 1 else ''} running\n", style=pal.text
        )
        tasks.append("Ctrl+B to inspect", style=pal.muted)
        _paint(tasks_widget, tasks)
        context = Text()
        context.append("CONTEXT WINDOW\n", style=f"bold {pal.accent}")
        try:
            breakdown = self.token_tracker.get_breakdown() if self.token_tracker else None
            if breakdown is not None and breakdown.context_window_size:
                context.append(
                    f"{breakdown.usage_percentage:.0f}% of context window", style=pal.text
                )
            else:
                context.append("No usage yet", style=pal.muted)
        except Exception:  # noqa: BLE001
            context.append("Usage unavailable", style=pal.muted)
        _paint(context_widget, context)
        self._sample_home_system()

    def _refresh_home_style(self) -> None:
        """Render the reference-inspired layouts with real session details."""
        if self._home_style not in STYLED_HOME_STYLES:
            return
        # A periodic refresh may arrive while shutdown removes the layout.
        root = self._root_screen or self.screen
        try:
            art = root.query_one("#home-style-art", HomeScene)
            details = root.query_one("#home-style-details", Static)
            tip = root.query_one("#home-style-tip", Static)
            metadata = root.query_one("#home-composer-meta", Static)
            heading_widget = root.query_one("#conversation-style-heading", Static)
            shortcuts = root.query_one("#home-shortcuts", Static)
        except NoMatches:
            return
        from novacode_cli._version import __version__
        from novacode_cli.config.config import settings

        pal = self._palette
        identity = HomeIdentity(
            version=__version__,
            model=self._routed_model_name or self.model_name or "unknown",
            provider=self._model_provider or "model",
            workspace=str(settings.get_workspace_root()),
            session_id=str(getattr(self.session_state, "session_id", "")),
            context_percent=self.token_tracker.get_breakdown().usage_percentage
            if self.token_tracker
            else None,
        )
        # The 2 s dashboard tick lands here even when nothing changed. The art
        # and every detail line are deterministic from (style, size, theme,
        # identity), so skip the full rebuild unless one of those moved or the
        # home widgets were remounted (holding the widget in the signature
        # keeps its identity stable — id() alone could be recycled).
        signature = (
            self._home_style,
            self.size.width,
            self.size.height,
            art,
            self.theme,
            identity.version,
            identity.model,
            identity.provider,
            identity.workspace,
            identity.session_id,
            identity.context_percent,
        )
        if signature == getattr(self, "_home_style_signature", None):
            return
        self._home_style_signature = signature
        presentation = home_presentation(
            self._home_style, self.size.width, identity, pal, self.size.height
        )
        art.configure(self._home_style, presentation.art, pal, time.monotonic())
        art.advance(time.monotonic(), animated=self._home_scene_can_animate())
        details.update(presentation.details)
        tip.update(presentation.tip)
        if self._home_style in LAUNCHPAD_STYLES:
            root.query_one("#home-style-actions", HomeActions).set_presentation(self._home_style)
        metadata.update(presentation.metadata)
        heading = Text("Nova Code", style=pal.accent)
        heading.append(f"  ·  {identity.workspace}", style=pal.muted)
        if identity.session_id:
            heading.append(f"  ·  {identity.session_id[:8]}", style=pal.muted)
        heading_widget.update(heading)
        send = "Enter" if self._submit_on_enter else "Ctrl+Enter"
        shortcuts.update(
            Text(
                f"/ commands  @ files  {send} send  Shift+Enter line  /settings",
                style=pal.muted,
            )
        )

    @work(thread=True, exclusive=True, group="home-system")
    def _sample_home_system(self) -> None:
        """Read host counters away from the event loop."""
        snapshot = self._system_sampler.sample()
        with suppress(RuntimeError):
            self.call_from_thread(self._show_home_system, snapshot)

    def _show_home_system(self, snapshot: SystemSnapshot | None) -> None:
        if self._home_visible and self._home_dashboard_enabled:
            pal = self._palette
            # A resource sample can arrive after shutdown has removed the panel.
            with suppress(NoMatches):
                _paint(
                    self.query_one("#home-system", Static),
                    system_text(snapshot, accent=pal.accent, muted=pal.muted),
                )

    @on(HomeNavItem.Activated)
    def _open_home_navigation(self, event: HomeNavItem.Activated) -> None:
        """Route dashboard links through the same commands as the composer."""
        destination = (event.item.id or "").removeprefix("home-nav-")
        if destination == "chat":
            self.query_one("#prompt", PromptInput).focus()
            return
        command = {
            "codebase": "/files",
            "run": "/tests",
            "tools": "/mcp",
            "agents": "/agents",
            "artifacts": "/artifacts",
            "settings": "/settings",
        }.get(destination)
        if command:
            self._set_home_visible(visible=False)
            self._dispatch(command)

    @on(Button.Pressed, ".home-action")
    def _prepare_home_prompt(self, event: Button.Pressed) -> None:
        """Put a suggested task in the composer for the user to edit and send."""
        action = event.button.name or (event.button.id or "").removeprefix("home-action-")
        draft = {
            "explain": "Explain how this codebase works.",
            "refactor": "Refactor this code for clarity and performance: ",
            "build": "Build this feature: ",
            "debug": "Investigate and fix this issue: ",
        }.get(action)
        if draft:
            prompt = self.query_one("#prompt", PromptInput)
            prompt.value = draft
            prompt.move_cursor(prompt.document.end)
            prompt.focus()

    def on_resize(self, event: events.Resize) -> None:
        """Reflow the home banner and apply responsive breakpoints on resize.

        The rain grid width and the ASCII-art size variant are chosen from the
        terminal width, so on resize we re-pick the art variant and re-grid the
        rain. Only acts while the banner is still on screen (home screen).
        """
        self._apply_responsive_layout(event)
        # The strip's visibility depends on the tiny/short breakpoints; a resize
        # can flip them, and two stale footer rows overflow a short terminal.
        self._refresh_info_bar()
        self.call_after_refresh(self._refresh_tabs)
        self.call_after_refresh(self._position_palette)
        self.call_after_refresh(self._paint_avatar)
        self._avatar_react("window")
        if self._home_visible:
            self._refresh_home_style()
        rain = self._home_banner
        if not isinstance(rain, MatrixRain) or not rain.is_mounted:
            return
        try:
            size = getattr(event, "size", None) or self.size
            width, height = size.width or None, size.height or None
            rain.reflow(
                self._home_banner_art(width, height),
                width,
                compact=self._banner_compact(height),
                matrix3=self._home_style == "signal",
                viewport_height=(
                    max(1, (height or 30) - 5)
                    if self._home_style in {"classic", "signal"}
                    else None
                ),
            )
        except Exception:  # noqa: BLE001
            pass

    def on_screen_resume(self, event: Any) -> None:
        """Apply current terminal breakpoints when opening or returning from a modal."""
        self.call_after_refresh(self._apply_responsive_layout)

    def _apply_responsive_layout(self, event: events.Resize | None = None) -> None:
        with _batched_restyle(self):
            NovaApp._apply_responsive_layout_now(self, event)

    def _apply_responsive_layout_now(self, event: events.Resize | None = None) -> None:
        """Toggle breakpoint classes from the terminal size.

        - ``narrow`` and ``compact`` progressively shed footer columns.
        - ``short`` reduces optional dock heights and frees footer rows.
        - ``tiny`` (below the _MIN_* floor): hide nonessential chrome.
          one-shot notice rather than render a broken, clipped screen.

        Only repaints when a breakpoint actually flips, so a drag-resize that
        stays in one band costs nothing extra.
        """
        self._apply_interface_style()
        size = getattr(event, "size", None) or self.size
        width = size.width or 0
        height = size.height or 0
        narrow, compact, short, tiny = _responsive_breakpoints(width, height)
        changed = not (
            narrow == self._narrow
            and compact == self._compact
            and short == self._short
            and tiny == self._tiny
        )
        self._narrow = narrow
        self._compact = compact
        self._short = short
        self._tiny = tiny
        for target in (getattr(self, "_root_screen", None), self.screen):
            if target is None:
                continue
            with suppress(Exception):
                target.set_class(narrow, "narrow")
                target.set_class(compact, "compact")
                target.set_class(short, "short")
                target.set_class(tiny, "tiny")
                roomy = width >= PORTRAIT_HOME_MIN_WIDTH and height >= PORTRAIT_HOME_MIN_HEIGHT
                if target.has_class("scene-roomy") != roomy:
                    target.set_class(roomy, "scene-roomy")
                if getattr(self, "_home_visible", False):
                    target.set_class(width < _HOME_RIGHT_MIN_WIDTH, "dashboard-narrow")
                    target.set_class(width < _HOME_LEFT_MIN_WIDTH, "dashboard-compact")
                    target.set_class(height < _HOME_BANNER_MIN_HEIGHT, "dashboard-low")
                    target.set_class(height < _CLASSIC_BANNER_MIN_HEIGHT, "classic-low")
        if not changed:
            return
        # Status line's right-side counts are baked into a Text (not a widget),
        # so CSS can't hide them — rebuild the tail to add/drop them.
        self._status_tail = None
        self._refresh_status()
        if tiny:
            self._set_nova_indicator(
                "! terminal too small — enlarge the window", style=themed("warning"), auto_clear=4.0
            )

    async def _run_learning(self, text: str) -> None:
        """Handle /learning natively: toggle the Hermes autonomous-learning loop.

        The middleware's ``enabled`` flag is baked at agent-build time, so
        changing it rebuilds the agent for the running session.
        """
        from novacode_cli.config.model_create import create_model
        from novacode_cli.config.nova_config import NovaConfig

        parts = text.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        cfg = NovaConfig()
        current = cfg.get_learning_enabled()

        if arg == "review":
            from novacode_cli.hermes.memory_tiers import project_memory_key
            from novacode_cli.config.config import settings

            await self.push_screen_wait(
                LearningScreen(
                    settings.get_agent_dir(self.assistant_id),
                    project_memory_key(Path.cwd()),
                )
            )
            return

        if arg.split(maxsplit=1)[0:1] and arg.split(maxsplit=1)[0] in {
            "approve",
            "reject",
            "rollback",
        }:
            from novacode_cli.commands.learning_handler import handle_learning_review
            from novacode_cli.hermes.memory_tiers import project_memory_key
            from novacode_cli.config.config import settings

            try:
                result = await asyncio.to_thread(
                    handle_learning_review,
                    arg,
                    agent_dir=settings.get_agent_dir(self.assistant_id),
                    project=project_memory_key(Path.cwd()),
                )
                self._log(Text(result), transcript=True)
            except (ValueError, OSError) as error:
                self._log(Text(str(error), style=themed("error")))
            return

        if arg.startswith("evaluate"):
            from novacode_cli.config.config import settings
            from novacode_cli.hermes.candidate_eval import evaluate_all, evaluate_now
            from novacode_cli.hermes.memory_tiers import project_memory_key

            reference = arg.removeprefix("evaluate").strip()
            if not reference:
                self._log(
                    Text("Usage: /learning evaluate <id@revision>|all", style=themed("warning"))
                )
                return
            self.notify(
                "Evaluating every pending proposal…" if reference == "all"
                else f"Evaluating {reference}…",
                timeout=4,
            )
            scope = {
                "agent_dir": settings.get_agent_dir(self.assistant_id),
                "project": project_memory_key(Path.cwd()),
                "model": getattr(self.session_state, "_model", None),
            }
            try:
                result = await (
                    evaluate_all(**scope)
                    if reference == "all"
                    else evaluate_now(reference, **scope)
                )
                self._log(Text(result), transcript=True)
            except (ValueError, OSError) as error:
                self._log(Text(str(error), style=themed("error")))
            return

        if arg in ("auto on", "auto off"):
            cfg.set_learning_auto_approve(arg == "auto on")
            self._log(
                Text(
                    "● New skills and lessons will be approved automatically once they pass "
                    "evaluation against the failures they address; prompt changes, habits and "
                    "user notes still wait for /learning review."
                    if arg == "auto on"
                    else "● New skills, wiki lessons and prompt changes will wait for /learning review.",
                    style=themed("success"),
                )
            )
            return

        if arg in ("", "status"):
            auto = cfg.get_learning_auto_approve()
            t = Text()
            t.append("Nova Learning (Hermes)\n", style="bold")
            t.append("Status: ", style="dim")
            t.append(
                "on\n" if current else "off\n", style=themed("bold success") if current else themed("bold warning")
            )
            t.append("Auto-approve generated skills: ", style="dim")
            t.append("on\n" if auto else "off\n", style=themed("bold success") if auto else themed("bold warning"))
            t.append(
                "\nWhen on, Nova reviews completed coding tasks and extracts\n"
                "proposals for review. Approve a displayed revision to activate it.\n",
                style="dim",
            )
            t.append(
                "Usage: /learning on|off|status|auto on|auto off|review|approve|reject|rollback"
                "|evaluate\n",
                style="dim",
            )
            self._log(t, transcript=True)
            return

        if arg not in ("on", "off"):
            self._log(
                Text(f"Invalid option '{arg}'. Usage: /learning <on|off|status>", style=themed("error"))
            )
            return

        want = arg == "on"
        if want == current:
            self._log(Text(f"Nova learning already {arg}.", style="dim"))
            return

        cfg.set_learning_enabled(want)
        t = Text(
            f"● Nova learning {'enabled' if want else 'disabled'} and saved to config.\n",
            style=themed("success"),
        )

        applied = False
        if self.session_state is not None:
            try:
                new_agent, new_backend = await self.session_state.switch_model(
                    _quiet_call(create_model)
                )
                self.agent = new_agent
                self.backend = new_backend
                applied = True
            except Exception as e:  # noqa: BLE001
                t.append(f"! Could not apply to the running session: {e}\n", style=themed("warning"))

        if applied:
            t.append(
                "● Applied to this session." if want else "● Stopped for this session.",
                style=themed("success"),
            )
        else:
            t.append("Takes effect on restart.", style="dim")

        self._log(t)
        self._refresh_status()

    def _statusline_values(self, fields: Collection[str]) -> dict[str, str]:
        """Read optional status details from cached, active-session state."""
        from novacode_cli._version import __version__
        from novacode_cli.config.config import settings

        pane = getattr(self, "_active_pane", None)
        directory = (
            (getattr(pane, "worktree", None) or settings.get_workspace_root())
            if "directory" in fields
            else ""
        )
        branch = getattr(pane, "branch", None) or self._status_branch
        if pane is not None and pane.kind == "child" and not pane.branch:
            branch = "—"  # The root's branch is not the child workspace's branch.
        model = getattr(self, "_routed_model_name", None) or self.model_name or "unknown"
        phase = (
            "browsing"
            if getattr(self.session_state, "browser_mode_enabled", False)
            else "planning"
            if getattr(self.session_state, "plan_mode_enabled", False)
            else "implementation"
        )
        task_count = 0
        if "background" in fields:
            task_count = len(self._tasks_registry().active())
            task_count += sum(task.status == "running" for task in self._background_agent_tasks())
        return {
            "model": str(model),
            "directory": str(directory),
            "branch": f"branch: {branch}",
            "session": f"session: {getattr(pane, 'title', None) or self.assistant_id or 'Nova'}",
            "version": f"v{__version__}",
            "phase": phase,
            "permissions": "auto-approve"
            if getattr(self.session_state, "auto_approve", False)
            else "ask approvals",
            "background": f"tasks: {task_count}",
        }

    def _statusline_preview(self, fields: Sequence[str]) -> Text:
        """Render the draft selection without touching live settings."""
        line = Text(str(self._activity).upper() if "activity" in fields else "")
        left, right = self._build_status_tail(fields)
        line.append_text(left)
        if right:
            if line:
                line.append("   ·   ")
            line.append_text(right)
        return line

    async def _run_statusline(self, text: str) -> None:
        """Open the preview picker and persist only an explicitly saved draft."""
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.tui.statusline_screen import StatusLineScreen

        if len(text.split()) > 1:
            self._log(Text("Usage: /statusline", style=themed("warning")))
            return
        selected = await self.push_screen_wait(
            StatusLineScreen(self._statusline_fields, self._statusline_preview)
        )
        if selected is None:
            return
        await asyncio.to_thread(lambda: NovaConfig().set("statusline_fields", selected))
        self._statusline_fields = tuple(selected)
        self._status_tail = None
        self._refresh_status()

    async def _set_auto_approve(self, text: str, *, pane: SessionPane | None = None) -> str:
        """Change one session's approval preference, never a persistent default."""
        parts = text.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else "toggle"
        state = pane.state.get("session_state") if pane is not None else self.session_state
        if state is None:
            return "Session is unavailable."
        current = bool(getattr(state, "auto_approve", False))
        if arg == "status":
            return f"Auto-approve is {'on' if current else 'off'} for this session."
        if arg not in {"toggle", "on", "off"}:
            return "Usage: /auto-approve [on|off|status]"
        enabled = not current if arg == "toggle" else arg == "on"
        if not await self._apply_auto_approve(state, enabled, pane=pane):
            return "Could not update auto-approve: session is unreachable."
        return f"Auto-approve {'on' if enabled else 'off'} for this session."

    async def _apply_auto_approve(
        self, state: Any, enabled: bool, *, pane: SessionPane | None = None
    ) -> bool:
        """The one way to change a session's auto-approve: /auto-approve, Shift+Tab, "Approve all".

        Setting the flag alone is not enough. A child pane's worker process
        decides its own approvals, and two saved copies would later restore the
        old value: the plan-scoped grant (cleared at the end of a plan run) and
        the pre-remote value (restored by /remote stop).
        """
        if pane is None:
            # A child's prompt is shown with its state swapped in and no pane;
            # find the pane, so its worker process changes too.
            pane = next(
                (
                    p
                    for p in getattr(self, "_panes", ())
                    if p.kind == "child" and p.state.get("session_state") is state
                ),
                None,
            )
        if (
            pane is not None
            and pane.kind == "child"
            and not await self._supervisor().set_auto_approve(pane.sid, enabled=enabled)
        ):
            return False
        state.auto_approve = enabled
        if getattr(state, "_pre_remote_auto_approve", None) is not None:
            state._pre_remote_auto_approve = enabled
        if pane is None or pane is getattr(self, "_active_pane", None):
            self._plan_scoped_auto_approve = False
            self._status_tail = None
            self._update_mode_badge()
            self._refresh_status()
        else:
            pane.state["_plan_scoped_auto_approve"] = False
        return True

    async def _run_auto_approve(self, text: str, *, pane: SessionPane | None = None) -> None:
        """Handle the explicit session permission toggle."""
        if pane is None:
            active = getattr(self, "_active_pane", None)
            pane = active if active is not None and active.kind == "child" else None
        self._log(Text(await self._set_auto_approve(text, pane=pane), style=self._palette.warning))

    async def _run_effort(self, text: str) -> None:
        """Handle /effort natively: set reasoning effort level."""
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.config.model_create import build_chat_model, reasoning_setting_note

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        nova_config = NovaConfig()
        current = self._reasoning_effort or "default"

        if not args:
            t = Text()
            t.append("Reasoning Effort Configuration\n", style="bold")
            t.append(f"Current: ", style="dim")
            t.append(f"{current}\n", style=themed("bold primary"))
            t.append("\nUsage: /effort <low|medium|high|xhigh|max|off|default>\n", style="dim")
            t.append(
                reasoning_setting_note(
                    self._model_provider, self.model_name, self._reasoning_effort
                )
            )
            self._log(t, transcript=True)
            return

        val = args.strip().lower()
        if val == "none":
            val = "default"
        if val not in ("low", "medium", "high", "xhigh", "max", "off", "default"):
            self._log(
                Text(
                    f"Invalid effort level '{args}'. "
                    "Choose: low, medium, high, xhigh, max, off, default",
                    style=themed("error"),
                )
            )
            return

        nova_config.set("reasoning_effort", None if val == "default" else val)
        t = Text(
            (
                "● Reasoning effort reset to the provider default and saved to config.\n"
                if val == "default"
                else f"● Reasoning effort set to '{val}' and saved to config.\n"
            ),
            style=themed("success"),
        )

        # Hot-swap the model
        if self.session_state is not None and self._model_provider:
            try:
                runtime_model = getattr(self.session_state, "_model", None)
                model_name = (
                    getattr(runtime_model, "model_name", None)
                    or getattr(runtime_model, "model", None)
                    or self.model_name
                )
                new_model = await asyncio.to_thread(
                    _quiet_call, build_chat_model, self._model_provider, model_name
                )
                new_agent, new_backend = await self.session_state.switch_model(new_model)
                self.agent = new_agent
                self.backend = new_backend
                self.model_name = getattr(new_model, "model_name", None) or getattr(
                    new_model, "model", "unknown"
                )
                if self.token_tracker is not None:
                    try:
                        self.token_tracker.set_model(self.model_name)
                    except Exception:  # noqa: BLE001
                        pass
                self._reasoning_effort = None if val == "default" else val
                self._status_tail = None
                t.append("● Applied to the current model.\n", style=themed("success"))
                t.append(
                    reasoning_setting_note(
                        self._model_provider, self.model_name, self._reasoning_effort
                    )
                )
            except Exception as e:
                t.append(f"! Could not recreate model dynamically: {e}", style=themed("warning"))
                t.append(
                    "\nThe change will take effect on next model switch or restart.", style="dim"
                )
        else:
            t.append("The change will take effect on restart.", style="dim")

        self._log(t)
        self._refresh_info_bar()  # the model may have been recreated — refresh footer

    async def _run_steer(self, text: str) -> None:
        """Manage persistent steering instructions natively (add/list/clear/remove)."""
        import re

        from novacode_cli.bootstrap.steering import (
            SteeringInstruction,
            classify_instruction,
        )

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        if getattr(self.session_state, "steering_instructions", None) is None:
            self.session_state.steering_instructions = []
        instr = self.session_state.steering_instructions
        low = args.lower()

        if not args or low in ("list", "ls", "show"):
            t = Text()
            t.append("Steering instructions\n", style="bold")
            if not instr:
                t.append("  (none — /steer <instruction> to add)\n", style="dim")
            else:
                for i, si in enumerate(instr, 1):
                    t.append(f"  {i}. ", style=themed("primary"))
                    t.append(f"{si.label}: {si.instruction}\n", style="dim")
            self._log(t, transcript=True)
            return
        if low in ("clear", "reset"):
            n = len(instr)
            instr.clear()
            # Mid-turn live steers die too — an explicit clear DISCARDS them, so
            # do not requeue to _deferred_prompts (that is _clear_live_steers'
            # turn-end behavior, which would resurrect them as new turns).
            self._live_steers.clear()
            self._log(Text(f"Cleared {n} steering instruction(s).", style=themed("success")))
            return
        m = re.match(r"(?:remove|rm|del|delete)\s+(\d+)", args, re.IGNORECASE)
        if m:
            idx = int(m.group(1)) - 1
            if 0 <= idx < len(instr):
                removed = instr.pop(idx)
                self._log(Text(f"Removed: {removed.label}", style=themed("success")))
            else:
                self._log(Text(f"Invalid index {idx + 1}.", style=themed("warning")))
            return
        label = classify_instruction(args)
        instr.append(SteeringInstruction(label=label, instruction=args))
        self._log(
            Text(
                f"● Added steering [{label}]: {args}\n"
                f"  {len(instr)} active — injected into every turn.",
                style=themed("success"),
            )
        )

    async def _run_notifications(self, text: str) -> None:
        """Native /notifications: list, dismiss <id>, approve <id>, or clear."""
        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        ap = args.split(maxsplit=1)
        sub = ap[0].lower() if ap else ""
        ss = self.session_state

        if sub in ("clear", "reset"):
            # Dismiss all — reject any pending approvals.
            for n in list(ss.notifications):
                if n.action_id and not n.dismissed:
                    ss.resolve_approval(n.action_id, approve=False)
            n = ss.clear_notifications()
            self._log(Text(f"Cleared {n} notification(s).", style=themed("success")))
            self._refresh_status()
            return
        if sub in ("dismiss", "rm", "ack") and len(ap) > 1:
            nid = ap[1].strip()
            n = self._find_notification(ss, nid)
            if n and n.action_id and not n.dismissed:
                ss.resolve_approval(n.action_id, approve=False)
                self._log(Text(f"Dismissed {nid} (rejected approval).", style=themed("success")))
            elif ss.dismiss_notification(nid):
                self._log(Text(f"Dismissed {nid}", style=themed("success")))
            else:
                self._log(Text(f"Notification {nid} not found", style=themed("warning")))
            self._refresh_status()
            return
        if sub == "approve" and len(ap) > 1:
            nid = ap[1].strip()
            n = self._find_notification(ss, nid)
            if n and n.action_id and not n.dismissed:
                if ss.resolve_approval(n.action_id, approve=True):
                    self._log(Text(f"Approved {nid}.", style=themed("success")))
                else:
                    self._log(Text(f"Approval {nid} already resolved.", style=themed("warning")))
            else:
                self._log(
                    Text(
                        f"Notification {nid} not found or has no pending approval.",
                        style=themed("warning"),
                    )
                )
            self._refresh_status()
            return

        notes = list(ss.notifications)
        colors = {
            "info": themed("primary"),
            "success": themed("success"),
            "warning": themed("warning"),
            "error": themed("error"),
            "approval": themed("accent"),
        }
        pending = ss.pending_approval_count()
        title = f"Notifications ({ss.unread_notification_count()} unread"
        if pending:
            title += f", {pending} pending approval"
        title += ")"
        t = Text()
        t.append(f"{title}\n", style="bold")
        if not notes:
            t.append("  (none yet — long-running tasks notify here)\n", style="dim")
        else:
            for n in notes:
                c = colors.get(n.level, "white")
                marker = "●" if not n.dismissed else "○"
                if n.action_id and not n.dismissed and n.action_type == "approve":
                    marker = f"◇{marker}"
                t.append(f"  {marker} ", style=c)
                t.append(f"{n.id} ", style="dim")
                t.append(f"{n.timestamp.strftime('%H:%M:%S')} ", style="dim")
                t.append(f"[{n.source}] ", style="dim")
                t.append(f"{n.title}", style=c)
                if n.message:
                    t.append(f" — {n.message[:60]}", style="dim")
                t.append("\n")
            t.append(
                "  /notifications dismiss <id> · /notifications approve <id>"
                " · /notifications clear\n",
                style="dim",
            )
        self._log(t, transcript=True)

    @staticmethod
    def _find_notification(ss, nid: str) -> object | None:
        """Return the Notification with the given id, or None."""
        for n in ss.notifications:
            if n.id == nid:
                return n
        return None

    async def _tui_execute_fn(
        self,
        user_input,
        agent=None,
        assistant_id=None,
        session_state=None,
        token_tracker=None,
        backend=None,
        is_subagent=False,
        image_tracker=None,
        seen_message_ids=None,
        *,
        skip_file_mentions=False,
    ) -> None:
        await self._stream_prompt(user_input, assistant_id=assistant_id)

    async def _tui_quiet_execute_fn(
        self,
        user_input,
        agent=None,
        assistant_id=None,
        session_state=None,
        token_tracker=None,
        backend=None,
        is_subagent=False,
        image_tracker=None,
        seen_message_ids=None,
        *,
        skip_file_mentions=False,
    ) -> None:
        """Execute the agent run quietly without streaming events to the TUI transcript.

        This avoids event loop flooding and unresponsiveness during intensive
        background operations like /init.
        """
        from novacode_cli.agent_stream import run_agent_stream
        from novacode_cli.ui_events import InterruptRequest, StatusUpdate

        ag = agent or self._init_agent or self.agent
        aid = assistant_id or self.assistant_id

        async for e in run_agent_stream(
            user_input,
            ag,
            aid,
            self.session_state,
            backend=backend or self._init_backend or self.backend,
            image_tracker=self.image_tracker,
            seen_message_ids=self._seen,
        ):
            if isinstance(e, StatusUpdate):
                self._set_status(e.message or "ready")
            elif isinstance(e, InterruptRequest):
                await self._handle_interrupt(e)

    async def _run_research(self, text: str) -> None:
        """Launch the research swarm, streaming the run as native widgets."""
        from novacode_cli.commands.research_handler import handle_research_command

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        if not args:
            # No query → let the handler emit its usage block, surface natively.
            with _rich_console.capture() as cap:
                await handle_research_command(
                    self.agent, self.session_state, self.token_tracker, cmd_args=None
                )
            out = Text.from_ansi(cap.get()).plain.strip()
            self._log(Text(out or "Usage: /research <query>", style="dim"), transcript=True)
            return
        self._log(Text(f"⌕ Research: {args}", style="bold"))
        # Capture (and discard) the handler's setup prints; the agent run itself
        # streams natively through _tui_execute_fn → _stream_prompt.
        with _rich_console.capture():
            await handle_research_command(
                self.agent,
                self.session_state,
                self.token_tracker,
                cmd_args=args,
                execute_fn=self._tui_execute_fn,
            )

    async def _run_ci_fix(self, text: str) -> None:
        """Fetch a failed GitHub Actions run's log and ask the agent to fix it."""
        from novacode_cli.commands.ci_fix import CIFixError, build_ci_fix_prompt
        from novacode_cli.config.config import settings

        parts = text.split(maxsplit=1)
        run_id = parts[1].strip() if len(parts) > 1 else None
        self._log(Text("Fetching the failed GitHub Actions run…", style="dim"))
        try:
            prompt = await asyncio.to_thread(
                build_ci_fix_prompt, settings.get_workspace_root() or Path.cwd(), run_id
            )
        except (CIFixError, OSError, ValueError, KeyError, TypeError) as exc:
            # Unexpected gh output must end the command, not the app.
            self._log(Text(f"/ci-fix: {exc}", style=themed("error")))
            return
        await self._stream_prompt(prompt)

    async def _run_ingest(self, text: str) -> None:
        """Ingest a raw source into the wiki."""
        from novacode_cli.commands.wiki_commands import handle_ingest

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        if not args:
            # Show usage
            with _rich_console.capture() as cap:
                from novacode_cli.commands import CommandContext

                mock_ctx = CommandContext(
                    cmd="ingest",
                    cmd_args=None,
                    agent=self.agent,
                    token_tracker=self.token_tracker,
                    session_state=self.session_state,
                    assistant_id=self.assistant_id,
                )
                await handle_ingest(mock_ctx)
            out = Text.from_ansi(cap.get()).plain.strip()
            self._log(Text(out or "Usage: /ingest <raw_path>", style="dim"), transcript=True)
            return
        self._log(Text(f"↳ Ingesting: {args}", style="bold"))
        with _rich_console.capture() as cap:
            from novacode_cli.commands import CommandContext

            mock_ctx = CommandContext(
                cmd="ingest",
                cmd_args=args,
                agent=self.agent,
                token_tracker=self.token_tracker,
                session_state=self.session_state,
                assistant_id=self.assistant_id,
            )
            await handle_ingest(mock_ctx, execute_fn=self._tui_execute_fn)
        out = cap.get().strip()
        if out:
            self._log(Text.from_ansi(out), transcript=True)

    async def _run_ask(self, text: str) -> None:
        """Ask a question with wiki context prepended."""
        from novacode_cli.commands.wiki_commands import handle_ask

        parts = text.split(maxsplit=1)
        question = parts[1].strip() if len(parts) > 1 else ""
        if not question:
            with _rich_console.capture() as cap:
                from novacode_cli.commands import CommandContext

                mock_ctx = CommandContext(
                    cmd="ask",
                    cmd_args=None,
                    agent=self.agent,
                    token_tracker=self.token_tracker,
                    session_state=self.session_state,
                    assistant_id=self.assistant_id,
                )
                await handle_ask(mock_ctx)
            out = Text.from_ansi(cap.get()).plain.strip()
            self._log(Text(out or "Usage: /ask <question>", style="dim"), transcript=True)
            return
        self._log(Text(f"≡ Asking: {question}", style="bold"))
        with _rich_console.capture() as cap:
            from novacode_cli.commands import CommandContext

            mock_ctx = CommandContext(
                cmd="ask",
                cmd_args=question,
                agent=self.agent,
                token_tracker=self.token_tracker,
                session_state=self.session_state,
                assistant_id=self.assistant_id,
            )
            await handle_ask(mock_ctx, execute_fn=self._tui_execute_fn)
        out = cap.get().strip()
        if out:
            self._log(Text.from_ansi(out), transcript=True)

    async def _run_file(self, text: str) -> None:
        """File conversation knowledge into the wiki."""
        from novacode_cli.commands.wiki_commands import handle_file

        parts = text.split(maxsplit=1)
        topic = parts[1].strip() if len(parts) > 1 else ""
        if not topic:
            with _rich_console.capture() as cap:
                from novacode_cli.commands import CommandContext

                mock_ctx = CommandContext(
                    cmd="file",
                    cmd_args=None,
                    agent=self.agent,
                    token_tracker=self.token_tracker,
                    session_state=self.session_state,
                    assistant_id=self.assistant_id,
                )
                await handle_file(mock_ctx)
            out = Text.from_ansi(cap.get()).plain.strip()
            self._log(Text(out or "Usage: /file <topic>", style="dim"), transcript=True)
            return
        self._log(Text(f"✎ Filing: {topic}", style="bold"))
        with _rich_console.capture() as cap:
            from novacode_cli.commands import CommandContext

            mock_ctx = CommandContext(
                cmd="file",
                cmd_args=topic,
                agent=self.agent,
                token_tracker=self.token_tracker,
                session_state=self.session_state,
                assistant_id=self.assistant_id,
            )
            await handle_file(mock_ctx, execute_fn=self._tui_execute_fn)
        out = cap.get().strip()
        if out:
            self._log(Text.from_ansi(out), transcript=True)

    async def _run_wiki(self) -> None:
        """Show the Obsidian LLM Wiki browser (interactive)."""
        await self.push_screen_wait(WikiScreen())

    def _dream_dirs(self) -> tuple[Path, Path]:
        """The memory root the dream consolidates, and the sessions it counts."""
        from novacode_cli.config.config import settings

        agent_dir = settings.get_agent_dir(self.assistant_id or "agent")
        sessions_dir = getattr(self.session_manager, "sessions_dir", None)
        return agent_dir, Path(sessions_dir or Path.home() / ".nova" / "sessions")

    async def _run_dream(self, text: str = "/dream") -> None:
        """Run /dream now, or show / switch the automatic dream's gates."""
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.memory import dream_gates as gates

        parts = text.split()
        sub = parts[1].lower() if len(parts) > 1 else ""
        agent_dir, sessions_dir = self._dream_dirs()

        if sub == "auto":
            choice = (parts[2:3] or [""])[0].lower()
            if choice not in {"on", "off"}:
                self._log(Text("Usage: /dream auto on|off", style=themed("warning")))
                return
            NovaConfig().set("auto_dream", choice == "on")
            self._log(Text(f"Automatic dreaming {choice}.", style=themed("success")))
            return
        if sub == "status":
            report = await asyncio.to_thread(gates.check_gates, agent_dir, sessions_dir)
            auto = NovaConfig().get("auto_dream", True) is not False
            self._log(self._dream_status(report, auto=auto), transcript=True)
            return
        if sub:
            self._log(Text("Usage: /dream · /dream status · /dream auto on|off", style=themed("warning")))
            return

        # Manual: the user asked, so only the lock gate applies.
        lock = gates.DreamLock(agent_dir)
        if not await asyncio.to_thread(lock.acquire):
            self._log(Text("A dream is already running; try again when it finishes.", themed("warning")))
            return
        try:
            await self._run_dream_now(agent_dir)
        finally:
            lock.release()

    def _dream_status(self, report: GateReport, *, auto: bool) -> Text:
        """The three gates as a short checklist."""
        from datetime import UTC, datetime

        from novacode_cli.memory import dream_gates as gates

        hours = (datetime.now(UTC) - report.since).total_seconds() / 3600
        rows = [
            (
                report.time_ok,
                f"time      {hours:.0f}h since the last dream "
                f"(needs {gates.TIME_GATE.total_seconds() / 3600:.0f}h)",
            ),
            (
                report.sessions_ok,
                f"sessions  {report.sessions} since then (needs {gates.SESSION_GATE})",
            ),
            (
                report.lock_ok,
                "lock      free" if report.lock_ok else f"lock      held by {report.lock_holder}",
            ),
        ]
        out = Text("∴ Dream gates", style="bold")
        out.append(f"   automatic dreaming {'on' if auto else 'off'}\n", style="dim")
        for ok, line in rows:
            out.append("  ✓ " if ok else "  ○ ", style=themed("success") if ok else "dim")
            out.append(line + "\n", style="" if ok else "dim")
        verdict = (
            "all three pass: the next session start will dream"
            if report.open
            else ("a gate is closed: no automatic dream yet")
        )
        out.append(f"  {verdict} · /dream runs one now", style="dim")
        return out

    async def _run_dream_now(self, agent_dir: Path) -> None:
        """Review the wiki in an isolated thread, then reset the gates."""
        from novacode_cli.commands.dream_handler import handle_dream_command
        from novacode_cli.memory import dream_gates as gates

        # Collect the handler's status lines and render them as ONE cohesive
        # native block (blank separators are dropped — no empty log widgets).
        status_lines: list[str] = []

        def _emit(message: str = "") -> None:
            if message:
                status_lines.append(message)

        result = await handle_dream_command(self.session_state, self.assistant_id, emit=_emit)

        if status_lines:
            block = Text()
            for i, line in enumerate(status_lines):
                try:
                    block.append_text(Text.from_markup(line))
                except Exception:  # noqa: BLE001 - bad markup: show literally
                    block.append(line)
                if i < len(status_lines) - 1:
                    block.append("\n")
            self._log(block, transcript=True)

        if (
            isinstance(result, str)
            and result.strip()
            and await self._stream_dream_prompt(result, agent_dir=agent_dir) is not None
        ):
            await asyncio.to_thread(gates.record_dream, agent_dir, "manual", "completed")

    @contextlib.asynccontextmanager
    async def _dream_progress(self, row: Static) -> AsyncIterator[Callable[[str], None]]:
        """Animate ``row`` while a dream runs; yields a recorder for each tool step.

        A dream has no known length, so the row shows elapsed time, the number
        of steps and the current one rather than a percentage.
        """
        from novacode_cli.tui import motion

        started = time.monotonic()
        steps, activity = 0, "reading memories"

        def paint() -> None:
            elapsed = time.monotonic() - started
            frame = motion.spinner(int(elapsed * motion.CLOCK_FPS))
            count = f" · {steps} step{'s' if steps != 1 else ''}" if steps else ""
            with contextlib.suppress(Exception):  # the row may be pruned mid-dream
                _paint(
                    row,
                    Text(
                        f"{frame} Dreaming… {elapsed:.0f}s{count} · {activity}",
                        style=themed("dim primary"),
                    ),
                )

        def step(display: str) -> None:
            nonlocal steps, activity
            steps += 1
            activity = " ".join(display.split())[:80]
            paint()

        self._close_tool_group()
        paint()
        await self._transcript().mount(row)
        self._scroll_end()
        timer = self.set_interval(0.2 if self._low_resource_mode else 0.1, paint)
        try:
            yield step
        finally:
            timer.stop()

    async def _stream_dream_prompt(
        self, prompt: str, *, agent_dir: Path | None = None
    ) -> str | None:
        """Run memory review with an isolated, read-only thread and agent."""
        import uuid

        from novacode_cli.agent_stream import run_agent_stream
        from novacode_cli.agents.dream_agent import create_dream_agent
        from novacode_cli.ui_events import AssistantMessage, Done, Error, ToolCall

        model = getattr(self.session_state, "_model", None)
        if model is None:
            self._log(Text("Dream stopped: the active model is unavailable.", style=themed("warning")))
            return None
        if agent_dir is None:
            agent_dir, _ = self._dream_dirs()
        dream_agent = await asyncio.to_thread(_quiet_call, create_dream_agent, model, agent_dir)

        class _DreamSession:
            thread_id = f"dream-{uuid.uuid4().hex[:12]}"
            active_goal = None
            plan_mode_enabled = False
            auto_approve = False

        async def _run() -> str | None:
            report: list[str] = []
            completed = False
            row = Static(classes="nova-event")
            try:
                async with self._dream_progress(row) as step:
                    async for event in run_agent_stream(
                        prompt,
                        dream_agent,
                        "dream-agent",
                        _DreamSession(),
                        backend=None,
                        seen_message_ids=set(),
                    ):
                        if isinstance(event, ToolCall):
                            step(event.display_str)
                        elif isinstance(event, AssistantMessage):
                            report.append(event.text)
                        elif isinstance(event, Error):
                            self._log(
                                Text(f"Dream stopped: {event.message[:200]}", themed("warning"))
                            )
                            return None
                        elif isinstance(event, Done):
                            completed = True
                            break
            finally:
                with contextlib.suppress(Exception):  # the session may be closing
                    await row.remove()
            if not completed:
                self._log(Text("Dream stopped before completion.", style=themed("warning")))
                return None
            result = "\n\n".join(report) or "Dream completed without a semantic proposal."
            self._log(Markdown(result), transcript=True)
            return result

        lock = getattr(self.session_state, "_remote_message_lock", None)
        if lock is None:
            return await _run()
        async with lock:
            return await _run()

    def _schedule_auto_dream(self) -> None:
        self.run_worker(self._auto_dream(), name="auto-dream", group="dream", exclusive=True)

    async def _auto_dream(self) -> None:
        """Dream in the background when the time, session and lock gates all pass."""
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.memory import dream_gates as gates

        if NovaConfig().get("auto_dream", True) is False:
            return
        agent_dir, sessions_dir = self._dream_dirs()
        report = await asyncio.to_thread(gates.check_gates, agent_dir, sessions_dir)
        if not report.open:
            logger.info("Auto-dream skipped: gates %s", report)
            return
        lock = gates.DreamLock(agent_dir)
        if not await asyncio.to_thread(lock.acquire):
            return
        line = Static(classes="logline")
        try:
            outcome, summary = await self._dream_in_background(agent_dir, line)
            if outcome:
                await asyncio.to_thread(gates.record_dream, agent_dir, "auto", outcome)
            if summary:
                line.update(summary)
        except Exception as exc:  # noqa: BLE001 - a background dream must never disturb a session
            logger.warning("Auto-dream failed", exc_info=True)
            if line.is_mounted:
                line.update(Text(f"∴ The background dream stopped: {exc}", style=themed("warning")))
        finally:
            await asyncio.to_thread(lock.release)

    async def _dream_in_background(self, agent_dir: Path, line: Static) -> tuple[str, Text | None]:
        """Run the dream agent; the outcome to record ("" = none) and the final line."""
        import uuid

        from novacode_cli.agent_stream import run_agent_stream
        from novacode_cli.agents.dream_agent import BACKGROUND_NOTE, create_dream_agent
        from novacode_cli.commands.dream_handler import handle_dream_command
        from novacode_cli.config.model_create import create_model
        from novacode_cli.ui_events import AssistantMessage, Done, Error, ToolCall

        class _DreamSession:
            thread_id = f"dream-{uuid.uuid4().hex[:12]}"
            active_goal = None
            plan_mode_enabled = False
            auto_approve = True

        prompt = await handle_dream_command(
            _DreamSession(), self.assistant_id, agent_dir=agent_dir, emit=lambda *_: None
        )
        if not isinstance(prompt, str) or not prompt.strip():
            return "nothing to do", None
        model = getattr(self.session_state, "_model", None)
        if model is None:
            model = await asyncio.to_thread(_quiet_call, create_model)
        agent = await asyncio.to_thread(_quiet_call, create_dream_agent, model, agent_dir)
        report: list[str] = []
        async with self._dream_progress(line) as step:
            async for event in run_agent_stream(
                prompt + "\n\n" + BACKGROUND_NOTE,
                agent,
                "dream-agent",
                _DreamSession(),
                backend=None,
                seen_message_ids=set(),
            ):
                if isinstance(event, ToolCall):
                    step(event.display_str)
                elif isinstance(event, AssistantMessage):
                    report.append(event.text)
                elif isinstance(event, Error):
                    # Not recorded: the gates stay open so the next start retries.
                    message = f"∴ The background dream stopped: {event.message[:200]}"
                    return "", Text(message, themed("warning"))
                elif isinstance(event, Done):
                    break
        summary = " ".join((report[-1] if report else "").split())[:240]
        return "completed", Text(f"∴ Dreamed: {summary or 'memory consolidated.'}", style="dim")

    async def _run_evolution(self) -> None:
        """Open the native evolution dashboard without tying up the turn."""
        from novacode_cli.tui.reference_screens import EvolutionScreen

        self.push_screen(
            EvolutionScreen(
                agent_id=self._current_assistant_id or self.assistant_id or "nova-agent"
            )
        )

    async def _run_reindex(self) -> None:
        """Rebuild the semantic code-search index, with a native status."""
        try:
            from novacode_cli.tools.code_search_tools import (
                _get_index,
                _is_semble_available,
                _reset_index,
            )
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"Code search unavailable: {ex}", style=themed("warning")))
            return
        if not _is_semble_available():
            from novacode_cli.install_commands import missing_package

            self._log(
                Text(
                    f"Code search is not available: {missing_package('semble')}",
                    style=themed("warning"),
                )
            )
            return

        from novacode_cli.config.config import settings as _settings

        workspace = _settings.get_workspace_root()
        self._turn_active = True
        self._turn_start = time.monotonic()
        self._set_status("re-indexing…")
        try:
            _reset_index()
            idx = await asyncio.to_thread(_get_index, workspace)
            if idx is not None:
                self._log(Text(f"● Code search index rebuilt for {workspace}", style=themed("success")))
            else:
                self._log(Text("Failed to build code search index.", style=themed("error")))
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"Reindex failed: {ex}", style=themed("error")))
        finally:
            self._turn_active = False
            self._set_status("ready")

    async def _run_images(self, text: str) -> None:
        """Native /images: list, remove, or clear conversation images."""
        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        it = self.image_tracker
        if it is None:
            self._log(Text("Image tracking not available.", style=themed("warning")))
            return
        arg_parts = args.split(maxsplit=1)
        sub = arg_parts[0].lower() if arg_parts else ""

        if not args or sub == "list":
            images = it.list_images()
            t = Text()
            t.append("Images in conversation\n", style="bold")
            if not images:
                t.append(
                    "  (none — paste with Ctrl+V or reference @path/to/image.png)\n",
                    style="dim",
                )
            else:
                for img in images:
                    t.append(f"  {img['id']}", style=themed("primary"))
                    t.append(
                        f"  {img['format'].upper()}  {img['size_kb']:.1f} KB  "
                        f"{img['placeholder']}\n",
                        style="dim",
                    )
                t.append(
                    f"  Total: {len(images)} — /images remove <id> · /images clear\n",
                    style="dim",
                )
            self._log(t, transcript=True)
            return
        if sub == "remove":
            if len(arg_parts) < 2:
                self._log(Text("Usage: /images remove <id>", style=themed("error")))
                return
            image_id = arg_parts[1].strip()
            if not image_id.startswith("image-"):
                image_id = f"image-{image_id}"
            if it.remove_image(image_id):
                self._log(Text(f"Removed {image_id}", style=themed("success")))
            else:
                avail = ", ".join(i["id"] for i in it.list_images())
                msg = f"Image not found: {image_id}"
                if avail:
                    msg += f" (available: {avail})"
                self._log(Text(msg, style=themed("error")))
            return
        if sub == "clear":
            count = it.count
            if count == 0:
                self._log(Text("No images to clear.", style="dim"))
            else:
                it.clear()
                self._log(Text(f"Cleared {count} image(s) from conversation.", style=themed("success")))
            return
        self._log(Text("Usage: /images [list | remove <id> | clear]", style=themed("error")))

    async def _run_files(self) -> None:
        """Native /files: session read/write summary from the file tracker."""
        from novacode_cli.tracking.file_tracker import get_session_tracker

        tr = get_session_tracker()
        t = Text()
        t.append("Session file operations\n", style="bold")
        t.append(f"  read: {len(tr.files_read)} files / {tr.total_reads} ops\n", style="dim")
        t.append(
            f"  modified: {len(tr.files_written)} files / {tr.total_writes} ops\n",
            style="dim",
        )
        if getattr(tr, "rejected_edits", 0):
            t.append(f"  rejected edits (unread files): {tr.rejected_edits}\n", style=themed("error"))
        if tr.files_read:
            t.append("\nRecently read\n", style="bold")
            for path in tr.read_order[-15:]:
                rec = tr.files_read[path]
                disp = path if len(path) <= 60 else "..." + path[-57:]
                t.append(f"  {disp}", style=themed("primary"))
                t.append(f"  ({rec.line_count} lines)\n", style="dim")
        if tr.files_written:
            t.append("\nRecently modified\n", style="bold")
            for path in tr.write_order[-15:]:
                recs = tr.files_written[path]
                disp = path if len(path) <= 60 else "..." + path[-57:]
                ops = ", ".join(r.operation for r in recs[-3:])
                if len(recs) > 3:
                    ops = f"({len(recs)}x) " + ops
                t.append(f"  {disp}", style=themed("warning"))
                t.append(f"  {ops}\n", style="dim")
        self._log(t, transcript=True)

    async def _run_tests(self, text: str) -> None:
        """Native /tests: detect framework (or use args) and stream results."""
        import threading

        from novacode_cli.server_runner.test_runner import (
            detect_test_framework,
            get_default_test_command,
            run_tests,
        )

        parts = text.split(maxsplit=1)
        cmd_args = parts[1].strip() if len(parts) > 1 else ""
        from novacode_cli.config.config import settings

        working_dir = str(settings.get_workspace_root())
        if not cmd_args:
            framework = detect_test_framework(working_dir)
            command = get_default_test_command(framework)
            if not command:
                self._log(
                    Text(
                        "Could not auto-detect test framework. "
                        "Specify one: /tests pytest  or  /tests npm test",
                        style=themed("warning"),
                    )
                )
                return
            self._log(Text(f"Detected {framework.value} — running: {command}", style="dim"))
        else:
            command = cmd_args
            self._log(Text(f"Running: {command}", style="dim"))

        output_log = OutputLog(
            classes="test-run-output",
            max_lines=_LOG_MAX_LINES,
            markup=False,
        )
        await self._mount(output_log)
        pending = OutputTail()
        pending_lock = threading.Lock()
        flush_timer = None
        flush_scheduled = False
        output_closed = False

        def flush_output() -> None:
            nonlocal flush_timer, flush_scheduled
            flush_timer = None
            with pending_lock:
                flush_scheduled = False
                text = pending.drain()
            if text:
                output_log.write(Text(text, style="dim"))

        def schedule_output() -> None:
            nonlocal flush_timer
            if not output_closed and flush_timer is None:
                flush_timer = self.set_timer(0.05, flush_output)

        def _cb(line: str) -> None:
            nonlocal flush_scheduled
            with pending_lock:
                if output_closed:
                    return
                pending.append(line + "\n")
                if flush_scheduled:
                    return
                flush_scheduled = True
            self._post_to_ui(schedule_output)

        self._turn_active = True
        self._turn_start = time.monotonic()
        self._set_status("running tests…")
        try:
            result = await run_tests(command=command, working_dir=working_dir, output_callback=_cb)
            t = Text()
            t.append(
                "● Tests passed\n" if result.success else "✖ Tests failed\n",
                style=themed("success") if result.success else themed("error"),
            )
            stats = []
            if result.tests_run is not None:
                stats.append(f"{result.tests_run} run")
            if result.tests_passed is not None:
                stats.append(f"{result.tests_passed} passed")
            if result.tests_failed is not None:
                stats.append(f"{result.tests_failed} failed")
            if result.duration_seconds is not None:
                stats.append(f"{result.duration_seconds:.2f}s")
            if stats:
                t.append("  " + ", ".join(stats) + "\n", style="dim")
            if result.error:
                t.append(f"  error: {result.error}\n", style=themed("error"))
            self._log(t, transcript=True)
            self._notify_test_result(result)
        except Exception as ex:  # noqa: BLE001
            self._log(Text(f"Test run failed: {ex}", style=themed("error")))
        finally:
            with pending_lock:
                output_closed = True
            if flush_timer is not None:
                flush_timer.stop()
            flush_output()
            self._turn_active = False
            self._set_status("ready")

    def _notify_test_result(self, result) -> None:
        """Record a notification summarizing a finished test run."""
        try:
            ok = bool(getattr(result, "success", False))
            passed = getattr(result, "tests_passed", None)
            failed = getattr(result, "tests_failed", None)
            total = getattr(result, "tests_run", None)
            dur = getattr(result, "duration_seconds", None)
            if passed is not None and total:
                title = f"Tests: {passed}/{total} passed"
            else:
                title = "Tests passed" if ok else "Tests failed"
            msg = f"{failed} failed" if failed is not None else ("ok" if ok else "failed")
            if dur is not None:
                msg += f" · {dur:.1f}s"
            self.session_state.add_notification(
                level="success" if ok else "error",
                title=title,
                message=msg,
                source="tests",
            )
        except Exception:  # noqa: BLE001
            pass

    async def _run_servers(self) -> None:
        """Show running servers (interactive)."""
        await self.push_screen_wait(ServersScreen())

    async def _run_kill(self, text: str) -> None:
        """Native /kill: kill a process by PID/name (arg) or via a picker."""
        from novacode_cli.process_manager import ProcessManager

        manager = ProcessManager.get_instance()
        parts = text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if arg:
            try:
                pid = int(arg)
                ok = await manager.stop_process(pid)
                self._log(
                    Text(
                        (f"● Killed process {pid}" if ok else f"No process with PID {pid}"),
                        style=themed("success") if ok else themed("warning"),
                    )
                )
                return
            except ValueError:
                pass
            ok = await manager.stop_by_name(arg)
            self._log(
                Text(
                    f"● Killed process '{arg}'" if ok else f"No process named '{arg}'",
                    style=themed("success") if ok else themed("warning"),
                )
            )
            return

        processes = manager.list_processes(alive_only=True)
        if not processes:
            self._log(Text("No managed processes running.", style=themed("warning")))
            return
        opts = [f"[{p.pid}] {p.name}" + (f" (port {p.port})" if p.port else "") for p in processes]
        idx = await self.push_screen_wait(PickScreen("Kill which process?", opts))
        if 0 <= idx < len(processes):
            info = processes[idx]
            ok = await manager.stop_process(info.pid)
            self._log(
                Text(
                    (
                        f"● Killed '{info.name}' (PID {info.pid})"
                        if ok
                        else "Failed to kill process"
                    ),
                    style=themed("success") if ok else themed("error"),
                )
            )

    async def _run_rewind(self, text: str) -> None:
        """Go back to before an earlier message, as Claude Code's /rewind does.

        Pick one of your messages; the conversation is cut back to just before
        it (its text returns to the prompt to edit and resend), and/or each file
        the agent's file tools changed since is put back as it was then
        (``novacode_cli.rewind``).
        """
        from novacode_cli import rewind

        if self._turn_active:
            self._log(Text("Stop the running turn first (Esc), then /rewind.", style=themed("warning")))
            return
        agent, _ = self._active_agent()
        thread_id = self.session_state.thread_id
        config = {"configurable": {"thread_id": thread_id}}
        try:
            state = await self._read_state(agent, config, timeout=15.0)
        except Exception as exc:  # noqa: BLE001
            self._log(Text(f"/rewind could not read the conversation: {exc}", style=themed("error")))
            return
        messages = list((state.values or {}).get("messages", []))
        turns = rewind.user_turns(messages)[-20:][::-1]  # newest first
        if not turns:
            self._log(Text("Nothing to rewind to yet.", style=themed("warning")))
            return

        changed = [
            await asyncio.to_thread(
                rewind.changes_after, thread_id, rewind.call_ids(messages[index:])
            )
            for index, _ in turns
        ]

        def label(text: str, files: dict) -> str:
            line = " ".join(text.split())
            line = line if len(line) <= 70 else line[:69] + "…"
            return f"{line}   · {len(files)} file(s) changed since" if files else line

        pick = await self.push_screen_wait(
            PickScreen(
                "Rewind to before which message?",
                [label(text, files) for (_, text), files in zip(turns, changed)],
                hint="↑/↓ select · Enter choose · Esc cancel",
            )
        )
        if not (0 <= pick < len(turns)):
            return
        index, said = turns[pick]
        files = changed[pick]

        conversation, code = True, False
        if files:
            mode = await self.push_screen_wait(
                PickScreen(
                    "Restore what?",
                    [
                        "Conversation and code",
                        "Conversation only  (files stay as they are)",
                        f"Code only  ({len(files)} file(s); the conversation stays)",
                    ],
                    hint="Enter choose · Esc cancel",
                )
            )
            if mode not in (0, 1, 2):
                return
            conversation, code = mode in (0, 1), mode in (0, 2)

        if conversation:
            try:
                await self._set_conversation(agent, config, state, messages[:index])
            except Exception as exc:  # noqa: BLE001
                self._log(Text(f"/rewind failed; nothing was changed: {exc}", style=themed("error")))
                return
        restored = await asyncio.to_thread(rewind.restore, thread_id, files) if code else []

        if conversation:
            await self._show_conversation(messages[:index], said)
        parts = []
        if conversation:
            parts.append("conversation rewound; your message is back in the prompt")
        if code:
            parts.append(f"{len(restored)} file(s) restored")
        self._log(
            Text(f"⟲ Rewound to before “{label(said, {})}”: " + ", ".join(parts), style=themed("success"))
        )

    async def _set_conversation(
        self,
        agent: Any,  # noqa: ANN401 — any compiled graph
        config: dict,
        state: Any,  # noqa: ANN401 — a LangGraph StateSnapshot
        kept: list,
    ) -> None:
        """Replace the thread's messages with ``kept`` (raises if the write fails)."""
        from langchain_core.messages import RemoveMessage
        from langgraph.graph.message import REMOVE_ALL_MESSAGES

        from novacode_cli.session.checkpoint_coordinator import CoordinatedGraph

        current = list((state.values or {}).get("messages", []))
        values: dict[str, Any] = {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept]}
        event = (state.values or {}).get("_summarization_event")
        cutoff = (event.get("cutoff_index") or 0) if isinstance(event, dict) else 0
        # A summary stays only if it covers messages the new history still has.
        if cutoff and [m.id for m in current[:cutoff]] != [m.id for m in kept[:cutoff]]:
            values["_summarization_event"] = None
        options = {}
        if isinstance(agent, CoordinatedGraph):
            options["expected_revision"] = (
                (state.config or {}).get("configurable", {}).get("checkpoint_id")
            )
        await agent.aupdate_state(config=config, values=values, as_node="model", **options)

    async def _show_conversation(self, kept: list, prompt_text: str) -> None:
        """Redraw the transcript for ``kept`` and put ``prompt_text`` in the composer."""
        self._reset_streaming()
        self._seen.clear()
        transcript = self._transcript()
        if isinstance(transcript, TranscriptScroll):
            transcript.reset_scrollback()
        await transcript.remove_children()
        self._restored_messages = kept
        self._replay_history()  # a @work method: starts the replay worker
        composer = self.query_one("#prompt", PromptInput)
        composer.text = prompt_text
        composer.focus()
        self.run_worker(self._update_context_breakdown(), exclusive=False)
        await self._save_session()

    async def _history_tree(self) -> HistoryTree | None:
        """This session's tree, synced with the conversation as it is right now."""
        if self.session_manager is None:
            self._log(Text("Session history is off for this run.", style=themed("warning")))
            return None
        await self._save_session()
        sid = self.session_state.session_id
        tree = await asyncio.to_thread(self.session_manager.history_tree, sid)
        if not tree.nodes:
            self._log(Text("Nothing in this session's history yet.", style=themed("warning")))
            return None
        return tree

    async def _run_tree(self) -> None:
        """Browse the session tree and continue from any earlier point.

        Every message ever in the session is kept: continuing from an earlier
        point starts a new branch and leaves the old one in place. Files are not
        touched (``/rewind`` restores code).
        """
        from novacode_cli.tui.history_tree_screen import HistoryTreeScreen

        if self._turn_active:
            self._log(Text("Stop the running turn first (Esc), then /tree.", style=themed("warning")))
            return
        tree = await self._history_tree()
        if tree is None:
            return
        sid = self.session_state.session_id
        pick = await self.push_screen_wait(
            HistoryTreeScreen(
                tree, lambda nid, label: self.session_manager.label_history(sid, nid, label)
            )
        )
        if not pick:
            return
        path, prompt_text = tree.continue_point(pick)
        load = self.session_manager._deserialize_message
        kept = [m for n in path if (m := load(n.msg)) is not None]
        agent, _ = self._active_agent()
        config = {"configurable": {"thread_id": self.session_state.thread_id}}
        try:
            state = await self._read_state(agent, config, timeout=15.0)
            await self._set_conversation(agent, config, state, kept)
        except Exception as exc:  # noqa: BLE001
            self._log(Text(f"/tree failed; nothing was changed: {exc}", style=themed("error")))
            return
        await self._show_conversation(kept, prompt_text)
        where = "your message is back in the prompt" if prompt_text else "continue from here"
        self._log(
            Text(f"⑂ Moved to an earlier point ({len(kept)} messages kept); {where}.", themed("success"))
        )

    def _export_page(self, tree: HistoryTree) -> str:
        from novacode_cli.session.history_export import export_html

        branches = sum(max(0, len(n.children) - 1) for n in tree.nodes.values())
        branches += max(0, len(tree.roots) - 1)
        first = next((n.text for n in tree.nodes.values() if n.kind == "user"), "")
        title = " ".join(first.split())[:80] or "Nova session"
        subtitle = (
            f"Nova session {self.session_state.session_id[:8]} · {self.model_name or 'model'}"
            f" · {len(tree.nodes)} messages · {branches + 1} branch(es)"
        )
        return export_html(tree, title=title, subtitle=subtitle)

    async def _run_export(self, text: str) -> None:
        """Ask what to export, then write the session to a file.

        The dialog chooses Markdown or JSON and which extras (thinking, tool
        activity) ride along; a destination argument still wins over the
        default location. Cancelling writes nothing.
        """
        from novacode_cli.config import config as nova_config
        from novacode_cli.session.history_export import export_json, export_markdown
        from novacode_cli.tui.screens import ExportOptionsModal

        tree = await self._history_tree()
        if tree is None:
            return
        options = await self.push_screen_wait(ExportOptionsModal())
        if not options:
            self._log(Text("Export cancelled.", style=themed("warning")))
            return
        parts = text.split(maxsplit=1)
        suffix = ".md" if options["format"] == "markdown" else ".json"
        name = f"nova-session-{self.session_state.session_id[:8]}{suffix}"
        branches = sum(max(0, len(n.children) - 1) for n in tree.nodes.values())
        branches += max(0, len(tree.roots) - 1)
        first = next((n.text for n in tree.nodes.values() if n.kind == "user"), "")
        title = " ".join(first.split())[:80] or "Nova session"
        subtitle = (
            f"Nova session {self.session_state.session_id[:8]} · {self.model_name or 'model'}"
            f" · {len(tree.nodes)} messages · {branches + 1} branch(es)"
        )
        kwargs = {
            "include_thinking": options["thinking"],
            "include_tools": options["tools"],
        }

        def write() -> Path:
            if len(parts) > 1:
                target = Path(parts[1].strip().strip('"')).expanduser()
                if not target.suffix:
                    target = target.with_suffix(suffix)
            else:
                target = Path(nova_config.HOME_DIR) / "exports" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if options["format"] == "markdown":
                page = export_markdown(tree, title=title, subtitle=subtitle, **kwargs)
            else:
                page = export_json(tree, title=title, subtitle=subtitle, **kwargs)
            target.write_text(page, encoding="utf-8")
            return target.resolve()

        try:
            target = await asyncio.to_thread(write)
        except OSError as exc:
            self._log(Text(f"/export failed: {exc}", style=themed("error")))
            return
        uri = target.as_uri()
        self._log(Text.assemble(("● Exported to ", themed("success")), (str(target), f"link {uri}")))

    async def _run_share(self, text: str = "/share") -> None:
        """Share a Nova web page temporarily, or upload the session as a gist."""
        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        if args:
            from novacode_cli.commands import CommandContext
            from novacode_cli.commands.share_handler import handle_share_command
            from novacode_cli.config.config import console

            with console.capture() as captured:
                await handle_share_command(
                    CommandContext(
                        cmd="share",
                        cmd_args=args,
                        agent=self.agent,
                        token_tracker=self.token_tracker,
                        session_state=self.session_state,
                        assistant_id=self.assistant_id,
                        session_manager=self.session_manager,
                        model_name=self.model_name,
                        image_tracker=self.image_tracker,
                    )
                )
            self._log(Text.from_markup(captured.get()), transcript=True)
            return

        import shutil
        import tempfile

        gh = shutil.which("gh")
        if gh is None:
            self._log(
                Text(
                    "/share needs the GitHub CLI: install it (https://cli.github.com) "
                    "and run `gh auth login`.",
                    style=themed("warning"),
                )
            )
            return
        tree = await self._history_tree()
        if tree is None:
            return
        choice = await self.push_screen_wait(
            PickScreen(
                "Upload this session to a secret GitHub gist? Anyone with the link can read "
                "it. Common token formats are masked, but check for other private data.",
                ["Upload", "Cancel"],
                hint="Enter choose · Esc cancel",
            )
        )
        if choice != 0:
            return
        page = self._export_page(tree)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nova-session.html"
            await asyncio.to_thread(path.write_text, page, encoding="utf-8")
            try:
                proc = await asyncio.create_subprocess_exec(
                    gh,
                    "gist",
                    "create",
                    str(path),
                    "--desc",
                    "Nova session",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
            except (OSError, TimeoutError) as exc:
                self._log(Text(f"/share failed: {exc}", style=themed("error")))
                return
        url = out.decode(errors="replace").strip().splitlines()[-1:] or [""]
        if proc.returncode != 0 or not url[0].startswith("https://"):
            detail = err.decode(errors="replace").strip() or "no gist URL returned"
            self._log(Text(f"/share failed: {detail}", style=themed("error")))
            return
        gist = url[0]
        view = f"https://gistpreview.github.io/?{gist.rstrip('/').rsplit('/', 1)[-1]}"
        self._log(
            Text.assemble(
                ("● Shared: ", themed("success")),
                (view, f"link {view}"),
                ("\n  gist: ", "dim"),
                (gist, f"dim link {gist}"),
            ),
            transcript=True,
        )

    async def _run_restore(self, text: str) -> None:
        """Native /restore: restore a file snapshot by arg or via a picker."""
        from datetime import datetime

        from novacode_cli.recovery import REASON_LABELS, get_recovery_manager

        mgr = get_recovery_manager()
        if mgr is None:
            self._log(Text("No recovery manager active for this session.", style=themed("warning")))
            return
        snapshots = mgr.list_snapshots(include_past_sessions=True)
        if not snapshots:
            self._log(
                Text(
                    "No file snapshots found. Snapshots are created before "
                    "rm/write_file/edit_file.",
                    style=themed("warning"),
                )
            )
            return

        parts = text.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""

        def _restore(idx: int) -> None:
            session_id, entry = snapshots[idx]
            ok = mgr.restore(entry, session_id=session_id)
            self._log(
                Text(
                    (
                        f"● Restored {entry.original_path}"
                        if ok
                        else f"Failed to restore {entry.original_path}"
                    ),
                    style=themed("success") if ok else themed("error"),
                )
            )

        if arg:
            if arg.isdigit():
                i = int(arg) - 1
                if 0 <= i < len(snapshots):
                    _restore(i)
                else:
                    self._log(Text(f"No snapshot at index {arg}.", style=themed("error")))
                return
            for i, (_sid, entry) in enumerate(snapshots):
                if arg in entry.original_path or entry.original_path.endswith(arg):
                    _restore(i)
                    return
            self._log(Text(f"No snapshot matching '{arg}'.", style=themed("error")))
            return

        now = datetime.now()
        opts = []
        for _sid, entry in snapshots:
            label = REASON_LABELS.get(entry.reason, entry.reason)
            try:
                secs = int((now - datetime.fromisoformat(entry.timestamp)).total_seconds())
                age = (
                    f"{secs}s ago"
                    if secs < 60
                    else (
                        f"{secs // 60}m ago"
                        if secs < 3600
                        else (f"{secs // 3600}h ago" if secs < 86400 else f"{secs // 86400}d ago")
                    )
                )
            except Exception:  # noqa: BLE001
                age = entry.timestamp
            opts.append(f"{entry.original_path}  — {label} ({age})")
        idx = await self.push_screen_wait(PickScreen("Restore which snapshot?", opts))
        if 0 <= idx < len(snapshots):
            _restore(idx)

    async def _run_hooks(self, text: str) -> None:
        """Show hooks manager (interactive)."""
        await self.push_screen_wait(HooksScreen())

    async def _run_browser_use(self, text: str) -> None:
        """Toggle browser research on the existing graph and checkpoint thread."""
        from novacode_cli.config.browser_mode import browser_mode_args

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        action, task = browser_mode_args(args)
        if action == "status":
            enabled = getattr(self.session_state, "browser_mode_enabled", False)
            self.notify(f"Browser Mode: {'on' if enabled else 'off'}")
            return
        if self._turn_running():
            self.notify("Wait for the active request to finish before changing Browser Mode.")
            return
        if action == "settings":
            from novacode_cli.config.nova_config import NovaConfig
            from novacode_cli.mcp.config import MCPConfig
            from novacode_cli.tui.browser_settings_screen import BrowserSettingsScreen

            session = self.session_state
            config = await asyncio.to_thread(NovaConfig)
            servers = await asyncio.to_thread(lambda: MCPConfig().list_servers())
            selected = await self.push_screen_wait(
                BrowserSettingsScreen(
                    {name: server.disabled for name, server in servers.items()},
                    config.get_browser_mode_servers(),
                )
            )
            if selected is not None:
                if self._turn_running() or self.session_state is not session:
                    self.notify("The session changed or is busy. Open Browser settings again.")
                    return
                try:
                    await asyncio.to_thread(config.set_browser_mode_servers, selected)
                except (OSError, ValueError):
                    self.notify("Browser settings could not be saved.", severity="error")
                    return
                self.notify("Trusted browser servers saved. Applies to subsequent tool calls.")
            return
        enabled = (
            not getattr(self.session_state, "browser_mode_enabled", False)
            if action == "toggle"
            else action == "on"
        )
        self.session_state.browser_mode_enabled = enabled
        self._update_mode_badge()
        self._refresh_status()
        self.notify(
            "Browser Mode on: selected browsers and web research."
            if enabled
            else "Browser Mode off. Findings remain in this conversation."
        )
        if task:
            await self._stream_prompt(task)

    async def _run_serena(self, text: str) -> None:
        """Toggle Serena mode: MCP-only semantic toolset with a Serena prompt."""
        from novacode_cli.agents.serena_mode import serena_mcp_ready

        parts = text.split(maxsplit=1)
        args = (parts[1].strip() if len(parts) > 1 else "").lower()
        if args == "status":
            enabled = getattr(self.session_state, "serena_mode_enabled", False)
            self.notify(f"Serena Mode: {'on' if enabled else 'off'}")
            return
        if self._turn_running():
            self.notify("Wait for the active request to finish before changing Serena Mode.")
            return
        enabled = (
            not getattr(self.session_state, "serena_mode_enabled", False)
            if not args
            else args == "on"
        )
        if not enabled:
            self.session_state.serena_mode_enabled = False
            self._update_mode_badge()
            self._refresh_status()
            self.notify("Serena Mode off. Nova's full toolset is back for this conversation.")
            return
        ready, detail = await asyncio.to_thread(serena_mcp_ready)
        if not ready:
            self.notify(detail, severity="warning", timeout=10)
            return
        self.session_state.serena_mode_enabled = True
        self._update_mode_badge()
        self._refresh_status()
        self.notify(
            f"Serena Mode on: {detail} Nova's built-in tools are set aside — "
            "work through Serena's semantic tools and the other MCP servers.",
            timeout=8,
        )

    def _ralph_mount(self, widget: Widget) -> None:
        self._set_home_visible(visible=False)
        self._close_tool_group()
        self._transcript().mount(widget)
        self._prune_transcript()
        self._scroll_end()

    def _ralph_status_renderable(self, snap: Any) -> Any:
        """Render a ``/ralph --status`` snapshot as a native table card."""
        from rich.console import Group
        from rich.table import Table

        header = Text("Ralph Background Tasks\n", style="bold")
        if not snap.rows:
            header.append("No background Ralph tasks running.", style="dim")
            return header

        table = Table(show_edge=False, pad_edge=False, expand=False)
        table.add_column("", width=2)
        table.add_column("Iter")
        table.add_column("Status")
        table.add_column("Elapsed", justify="right")
        table.add_column("Task")
        glyphs = {
            "running": ("◐", self._palette.tool_pending),
            "completed": ("●", self._palette.tool_ok),
            "failed": ("✖", self._palette.tool_fail),
        }
        for row in snap.rows:
            g, color = glyphs.get(row.status, ("•", "dim"))
            disp = (
                f"{row.iteration}/{row.max_iterations}"
                if row.max_iterations > 0
                else str(row.iteration)
            )
            desc = row.task if len(row.task) <= 50 else row.task[:50] + "…"
            table.add_row(
                Text(g, style=color),
                disp,
                Text(row.status, style=color),
                f"{row.elapsed:.0f}s",
                desc,
            )
        summary = Text()
        summary.append(f"\nTotal {snap.total}", style="dim")
        summary.append(f"  ·  running {snap.running}", style=themed("warning"))
        summary.append(f"  ·  completed {snap.completed}", style=themed("success"))
        summary.append(f"  ·  failed {snap.failed}", style=themed("error"))
        return Group(header, table, summary)

    async def _tui_ralph_execute(self, prompt, _agent, assistant_id, session, *_args, **_kwargs):
        if self.session_state is not session:
            raise RuntimeError("The active tab changed. Resume Ralph from its original workspace.")
        return await self._stream_prompt(prompt, assistant_id=assistant_id)

    async def _run_ralph(self, text: str, *, composer_task: str | None = None) -> None:
        """Run Ralph in the transcript while the normal composer stays available."""
        import threading

        from novacode_cli.commands import ralph_events as rev
        from novacode_cli.commands.ralph_handler import handle_ralph_command, request_ralph_stop
        from novacode_cli.tui.ralph import RalphProgress

        args = [composer_task] if composer_task is not None else text.partition(" ")[2].strip()
        loop_tid = threading.get_ident()
        current = asyncio.current_task()
        session = self.session_state
        card = None

        def stop() -> None:
            if request_ralph_stop(session) or (card is not None and card.run.background):
                return
            if self._turn_active and self.session_state is session:
                from novacode_cli.shell.jobs import request_kill

                request_kill()
            current.cancel()

        def _emit(message: str = "") -> None:
            if not message:
                return
            renderable = Text.from_markup(message)
            if threading.get_ident() == loop_tid:
                self._log(renderable, transcript=composer_task is None)
            else:
                with suppress(RuntimeError):
                    self.call_from_thread(self._log, renderable, transcript=True)

        def _paint_event(event: Any) -> None:
            nonlocal card
            if isinstance(event, rev.RalphStarted):
                card = RalphProgress(event, session, stop)
                self._ralph_mount(card)
            elif isinstance(event, rev.StatusSnapshot):
                self._ralph_mount(
                    Static(self._ralph_status_renderable(event), classes="ralph-status")
                )
            elif card is not None:
                card.update_run(event)

        def _on_event(event: Any) -> None:
            if threading.get_ident() == loop_tid:
                _paint_event(event)
            else:
                with suppress(RuntimeError):
                    self.call_from_thread(_paint_event, event)

        self._profile_ralph_session = session
        try:
            await handle_ralph_command(
                self.agent,
                session,
                self.assistant_id,
                self.token_tracker,
                args,
                execute_fn=self._tui_ralph_execute,
                emit=_emit,
                on_event=_on_event,
            )
        finally:
            self._profile_ralph_session = None

    async def _run_trello(self, text: str) -> None:
        """Run /trello; start the server inline, then watch for tasks in background."""
        from novacode_cli.commands.trello_handler import (
            _handle_status,
            _handle_stop,
        )
        from novacode_cli.commands.trello_server import TrelloServer

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""

        # Subcommands that don't need the processing loop
        if args == "stop":
            with _rich_console.capture() as cap:
                _handle_stop(self.session_state)
            self._log(Text.from_ansi(cap.get()))
            return
        if args == "status":
            with _rich_console.capture() as cap:
                _handle_status(self.session_state)
            self._log(Text.from_ansi(cap.get()), transcript=True)
            return

        # Check if already running
        existing_server: TrelloServer | None = getattr(self.session_state, "trello_server", None)
        if existing_server and existing_server.is_running:
            self._log(
                Text(
                    f"Trello board already running at {existing_server.url}",
                    style=themed("warning"),
                )
            )
            return

        # Start the server
        server = TrelloServer()
        await server.start()
        from novacode_cli.commands.trello_remote import connect_telegram

        owner = self.session_state

        async def connect_board_telegram():
            bridge = await connect_telegram(owner)
            self._ensure_remote_consumer()
            return bridge

        server.bind_remote(connect_board_telegram, str(getattr(owner, "session_id", "trello")))
        self.session_state.trello_server = server
        self._log(
            Text(
                f"≡ Trello board started at {server.url}",
                style=themed("bold success"),
            )
        )
        self._log(
            Text(
                "Add tasks in the browser. The agent will process them one at a time.",
                style="dim",
            )
        )

        # Launch the processing loop as a background task so the TUI stays responsive
        from novacode_cli.utils.tasks import spawn

        spawn(
            self._trello_watch_loop(
                server,
                owner_pane=self._active_pane,
                agent=self.agent,
                assistant_id=self.assistant_id,
                session_state=owner,
                token_tracker=self.token_tracker,
            )
        )

    async def _run_create(self, text: str) -> None:
        """Run /create; start the Skills & Agents web UI server."""
        from novacode_cli.commands.create_server import CreateServer

        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""

        # Subcommand: stop
        if args == "stop":
            from novacode_cli.commands.share_handler import stop_share

            stop_share("create")
            server: CreateServer | None = getattr(self.session_state, "create_server", None)
            if server and server.is_running:
                server.stop()
                self.session_state.create_server = None
                self._log(Text("Create UI stopped.", style=themed("success")))
            else:
                self._log(Text("Create UI is not running.", style=themed("warning")))
            return

        # Check if already running
        existing_server: CreateServer | None = getattr(self.session_state, "create_server", None)
        if existing_server and existing_server.is_running:
            self._log(
                Text(
                    f"Create UI already running at {existing_server.url}",
                    style=themed("warning"),
                )
            )
            return

        # Start the server
        server = CreateServer()
        await server.start()
        self.session_state.create_server = server
        self._log(
            Text(
                f"Create UI started at {server.url}",
                style=themed("bold success"),
            )
        )
        self._log(
            Text(
                "Browse, preview, edit, and create skills & agents in the browser.",
                style="dim",
            )
        )

    async def _trello_watch_loop(
        self,
        server: Any,
        *,
        owner_pane=None,
        agent=None,
        assistant_id=None,
        session_state=None,
        token_tracker=None,
    ) -> None:
        """Background loop: process board tasks via the shared watch loop."""
        from novacode_cli.commands.trello_handler import trello_watch_loop

        owner_pane = owner_pane or self._active_pane
        agent = agent or self.agent
        session_state = session_state or self.session_state
        assistant_id = assistant_id or self.assistant_id
        token_tracker = token_tracker or self.token_tracker

        def _log(message: str, style: str = "") -> None:
            self._log_task_output(owner_pane, Text(message, style=style or None))

        async def execute_card(prompt, *_args):
            # Board work must not run against whichever tab happens to be
            # selected when a queued task becomes ready. Preserve the user's
            # viewport and wait for its owning tab to be available.
            while server.is_running:
                lock = getattr(session_state, "_remote_message_lock", None)
                if (
                    owner_pane is self._active_pane
                    and not self._turn_active
                    and not (lock and lock.locked())
                ):
                    await self._tui_execute_fn(prompt, assistant_id=assistant_id)
                    return
                await asyncio.sleep(0.1)
            raise asyncio.CancelledError()

        try:
            await trello_watch_loop(
                server,
                agent,
                assistant_id,
                session_state,
                token_tracker,
                execute_card,
                _log,
            )
        except Exception:
            pass  # Server stopped, loop ends

    # ── /council — collaborative planning ───────────────────────────────────
    #
    # The council plans; it never edits. A run stops at "awaiting approval" and
    # only an explicit `/council approve N` turns a plan into work for the
    # coding agent. Approval reads the run back from its artifact rather than
    # from memory, so a plan can still be approved after a restart.

    def _council_store(self):
        from novacode_cli.council_planner import CouncilArtifactStore

        return CouncilArtifactStore(Path.cwd())

    def _council_target(self, store):
        """The run a bare /council subcommand acts on: this session's, else the
        most recent on disk."""
        run_id = getattr(self, "_council_run_id", None)
        return store.load(run_id) if run_id else store.latest()

    async def _run_council(self, text: str) -> None:
        """Run /council — plan a task, or open the Council web UI."""
        parts = text.split(maxsplit=2)
        sub = parts[1].strip().lower() if len(parts) > 1 else ""
        rest = parts[2].strip() if len(parts) > 2 else ""

        if sub == "settings":
            await self._council_settings()
            return

        # Preserved: a bare /council (and /council stop) is the web UI this
        # command has always opened.
        if sub in ("", "stop"):
            await self._run_chat(text)
            return
        if sub in ("web", "open"):
            await self._run_chat("/council")
            return
        if sub in ("view", "approve", "revise", "reject", "cancel", "history"):
            await self._council_subcommand(sub, rest)
            return

        # Anything else is the task to plan.
        self.run_worker(self._council_plan(text.split(maxsplit=1)[1].strip()))

    async def _council_settings(self) -> None:
        """Edit a private council draft and persist only an explicit Save."""
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.council_settings import default_settings, load_settings, parse_settings
        from novacode_cli.remote.command_ui import command_output
        from novacode_cli.tui.council_settings_screen import CouncilSettingsScreen

        if command_output.get() is not None:
            self._log(
                Text("Open /council settings in the terminal to edit council voices and models.")
            )
            return
        warning = ""
        try:
            settings = await asyncio.to_thread(load_settings)
        except ValueError as exc:
            settings = default_settings()
            warning = f"Saved settings are invalid: {exc}. Review defaults before saving."
        result = await self.push_screen_wait(CouncilSettingsScreen(settings, warning=warning))
        if result is None:
            return
        try:
            saved = parse_settings(result).to_dict()
            await asyncio.to_thread(lambda: NovaConfig().set("council", saved))
        except (ValueError, OSError) as exc:
            self._log(Text(f"Could not save council settings: {exc}", style=themed("error")))
            return
        self._log(
            Text("Council settings saved. They apply to the next council run.", style=themed("success"))
        )

    async def _council_subcommand(self, sub: str, rest: str) -> None:
        from novacode_cli import council_planner as cp

        store = self._council_store()

        if sub == "history":
            ids = store.history()
            if not ids:
                self._log(Text("No council runs yet.", style="dim"))
                return
            for run_id in ids:
                run = store.load(run_id)
                if run is None:
                    continue
                self._log(
                    Text.assemble(
                        (f"{run_id}  ", themed("primary")),
                        (f"{run.status:<18}", "dim"),
                        (run.prompt.splitlines()[0][:60] if run.prompt else "", ""),
                    ),
                    transcript=True,
                )
            return

        run = self._council_target(store)
        if run is None:
            self._log(Text("No council run to act on. Try /council <task>.", themed("warning")))
            return

        if sub == "view":
            if rest.isdigit():
                await self._council_show_plan(run, int(rest))
            else:
                self._council_render_plans(run)
            return

        if sub in ("reject", "cancel"):
            (cp.reject if sub == "reject" else cp.cancel)(run, store=store)
            self._log(Text(f"Council run {run.id} {run.status}.", style=themed("warning")))
            return

        if sub == "revise":
            if not rest:
                self._log(Text("Say what to change: /council revise <notes>", themed("warning")))
                return
            cp.request_revision(run, rest, store=store)
            self._log(Text("↻ Replanning with your revisions…", style=themed("primary")))
            self.run_worker(self._council_plan(run.prompt, run=run))
            return

        # approve
        if not rest.split(" ")[0].isdigit():
            self._log(Text("Which plan? /council approve 1", style=themed("warning")))
            return
        try:
            plan = cp.approve(run, int(rest.split(" ")[0]), store=store)
        except cp.CouncilApprovalError as exc:
            self._log(Text(f"✖ {exc}", style=themed("error")))
            return
        self._log(Text(f"● Plan approved — {run.approved_proposal_id}", themed("bold success")))
        self._log(Text(f"  saved to .nova/council/{run.id}/approved-plan.md", style="dim"))
        self._log(Text("Handing the approved plan to the coding agent…", themed("primary")))
        # The executor is told the plan carries the user's authorization, so it
        # implements rather than re-opening the choice the council already made.
        cp.mark_executing(run, store=store)
        try:
            await self._stream_prompt(
                "The user reviewed and APPROVED the following implementation plan "
                "from a planning council. Implement it. Do not redesign it or "
                "propose alternatives; if a step turns out to be wrong, say so and "
                "stop rather than silently substituting your own approach.\n\n" + plan
            )
        finally:
            # Even on an error, the run must not be left reading "executing"
            # forever — /council history would then misreport it as in flight.
            cp.mark_completed(run, store=store)

    async def _council_plan(self, prompt: str, run: Any = None) -> None:
        """Drive a planning council, logging each phase as it lands."""
        from novacode_cli import council_planner as cp
        from novacode_cli.council import get_council_model
        from novacode_cli.council_settings import load_settings, resolve_models

        try:
            model = getattr(getattr(self, "session_state", None), "_model", None)
            if model is None:
                model = await asyncio.to_thread(_quiet_call, get_council_model)
            settings = await asyncio.to_thread(load_settings)
            models = await asyncio.to_thread(_quiet_call, resolve_models, settings, model)
        except Exception as exc:  # noqa: BLE001 — no provider configured
            self._log(Text(f"Council unavailable: {exc}", style=themed("error")))
            return

        store = self._council_store()
        from novacode_cli.tui.council_view import CouncilCard

        # One card that updates in place: phases, every agent's progress and the
        # clock. This is genuinely slow (four phases of whole structured plans),
        # so the card keeps visibly moving rather than reading as a hang.
        card = CouncilCard(prompt)
        await self._mount(card)
        # Read the project context off the loop: `_council_context` does sync
        # filesystem work (cwd lookup, is_file, read_text) and this runs while the
        # user is watching the transcript, so it would stall the UI.
        council_context = await asyncio.to_thread(self._council_context)
        try:
            async for event in cp.run_planning_council(
                prompt,
                model,
                context=council_context,
                store=store,
                run=run,
                members=settings.personas(),
                member_models=models,
                judge_model=models["judge"],
                judge_perspective=f"{settings.judge.name}\n{settings.judge.system}",
            ):
                self._council_run_id = event["run_id"]
                card.apply(event["event"], event["payload"])
                if event["event"] == "plans.selected":
                    latest = store.load(event["run_id"])
                    if latest is not None:
                        self._council_render_plans(latest)
        except Exception as exc:  # noqa: BLE001 — a council must not kill the TUI
            card.finish("failed", f"Council failed: {exc}")
            self._log(Text(f"Council failed: {exc}", style=themed("error")))

    def _council_context(self) -> str:
        """Light repo context for the planners: the project's own NOVA.md.

        Deliberately not a retrieval engine — the council plans an approach, and
        the coding agent reads the actual files when it implements. Whatever
        NOVA.md says about the project is the highest-value context per token.
        """
        try:
            for name in ("NOVA.md", ".nova/NOVA.md"):
                path = Path.cwd() / name
                if path.is_file():
                    return path.read_text(encoding="utf-8")[:4000]
        except OSError:
            pass
        return ""

    def _council_render_plans(self, run: Any) -> None:
        """The plan cards, then buttons (and the typed verbs) to act on them."""
        from novacode_cli import council_planner as cp

        plans = run.ranked_plans()
        if not plans:
            self._log(Text("No plans were selected.", style=themed("warning")))
            return
        if run.judgment is not None and run.judgment.fell_back_to_vote:
            self._log(
                Text(
                    "! The judge was unreachable — this order is the council's "
                    "vote, not a rubric verdict.",
                    style=themed("warning"),
                )
            )
        elif run.tally.get("entropy", 0.0) >= 0.9:
            self._log(
                Text(
                    "! The council did not converge — this ranking is a "
                    "judgement call, not a consensus.",
                    style=themed("warning"),
                )
            )
        palette = getattr(self, "_palette", None)
        animated = palette is not None and hasattr(self, "_transcript")
        if animated:
            # Animated cards in the transcript (staggered fade, filling score
            # bars); a remote bridge capturing this command gets the final cards.
            from novacode_cli.remote.command_ui import command_output
            from novacode_cli.tui.council_view import STAGGER, PlanCard, plan_cards

            captured = command_output.get()
            if captured is not None:
                captured.extend(plan_cards(run, palette))
            self._close_tool_group()
            for index, plan in enumerate(plans):
                self._transcript().mount(PlanCard(run, plan, delay=index * STAGGER))
        elif palette is not None:
            from novacode_cli.tui.council_view import plan_cards

            for card in plan_cards(run, palette):
                self._log(card, classes="council-plan", transcript=True)
        else:  # no theme (a bare harness): the plain listing
            for plan in plans:
                proposal = run.proposal(plan.proposal_id)
                if proposal is not None:
                    self._log(
                        Text(f"#{plan.rank} {proposal.title} — {proposal.summary}"),
                        transcript=True,
                    )
        self._log(
            Text(
                "#1 is recommended. Use the buttons, or type /council approve <n> · "
                "view <n> · revise <notes> · reject",
                style="dim",
            ),
            transcript=True,
        )
        if run.status == cp.AWAITING_APPROVAL and hasattr(self, "_transcript"):
            from novacode_cli.tui.council_view import CouncilActions

            from novacode_cli.tui.council_view import STAGGER

            self._close_tool_group()
            self._transcript().mount(
                CouncilActions(run.id, len(plans), delay=(len(plans) + 1) * STAGGER)
            )
            self._scroll_end(force=False)

    async def _council_show_plan(self, run: Any, index: int) -> None:
        plans = run.ranked_plans()
        if not 1 <= index <= len(plans):
            self._log(Text(f"Pick a plan between 1 and {len(plans)}.", themed("warning")))
            return
        from novacode_cli.council_planner import to_implementation_plan

        selected = plans[index - 1]
        proposal = run.proposal(selected.proposal_id)
        if proposal is None:
            self._log(Text("That plan is missing from the run.", style=themed("error")))
            return
        self._log(Markdown(to_implementation_plan(run, proposal, selected)), transcript=True)

    async def _run_chat(self, text: str) -> None:
        """Run the Council web UI — start or stop it in the browser."""
        from novacode_cli.commands.chat_handler import (
            get_server_url,
            is_server_running,
            set_agent_refs,
            start_chat_server,
            stop_chat_server,
        )

        parts = text.split(maxsplit=1)
        sub = parts[1].strip().lower() if len(parts) > 1 else ""

        # Wire agent refs (same as the CLI handler does)
        set_agent_refs(
            self.agent,
            self.assistant_id,
            self.session_state,
            asyncio.get_running_loop(),
        )

        if sub == "stop":
            from novacode_cli.commands.share_handler import stop_share

            stop_share("council")
            if not is_server_running():
                self._log(Text("Council server is not running.", style=themed("warning")))
                return
            stop_chat_server()
            self._log(Text("● Council server stopped.", style=themed("success")))
            return

        if is_server_running():
            url = get_server_url()
            self._log(Text(f"Council UI already running at {url}", style=themed("success")))
            return

        url = start_chat_server()
        self._log(
            Text(
                f"Council UI started at {url} — present a topic to convene",
                style=themed("bold success"),
            )
        )

    async def _run_agents(self) -> None:
        """Show configured subagents (interactive)."""
        await self.push_screen_wait(AgentsScreen())

    async def _run_skills(self) -> None:
        """Show installed skills (interactive)."""
        selected = await self.push_screen_wait(SkillsScreen())
        self._schedule_remote_command_menu()
        if selected:
            composer = self.query_one("#prompt", PromptInput)
            composer.text = f"${selected} " + composer.text
            composer.focus()

    def _collect_skill_names(self) -> list[str]:
        from novacode_cli.skills.load import installed_skill_names

        return installed_skill_names()

    def _get_skill_names(self) -> list[str]:
        if self._skill_names_cache is None:
            self._skill_names_cache = self._collect_skill_names()
        return self._skill_names_cache

    def _cached_enabled_skill_count(self) -> int:
        """Number of *enabled* skills (installed minus curation-disabled).

        This is what the status bar shows, so it must drop when skills are
        deactivated via ``/skills``. Resolving the disabled set reads two small
        prefs files, so the result is cached ~1s to keep the throttled status
        tail cheap; ``action_toggle`` sets ``_skill_count_cache = None`` to make
        a toggle reflect immediately.
        """
        now = time.monotonic()
        fresh = self._skill_count_cache is not None and now - self._skill_count_ts < 5.0
        if not fresh and not getattr(self, "_skill_count_busy", False):
            # Computed on a worker thread, never here: this is the status-line
            # path, and the count needs two prefs files plus (first time) a
            # stat of every skill directory. On a busy disk that read blocked
            # the UI loop for up to 30 s. The status line shows the previous
            # value until the new one lands.
            self._skill_count_busy = True
            self._skill_count_ts = now

            def _compute() -> None:
                try:
                    from novacode_cli.skills.skills_prefs import effective_disabled

                    disabled = effective_disabled()
                    self._skill_count_last = sum(
                        1 for n in self._get_skill_names() if n not in disabled
                    )
                    self._skill_count_cache = self._skill_count_last
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    self._skill_count_busy = False

            threading.Thread(target=_compute, name="nova-skill-count", daemon=True).start()
        if self._skill_count_cache is not None:
            return self._skill_count_cache
        return getattr(self, "_skill_count_last", 0)

    def _cached_agent_md_count(self) -> int:
        """Project NOVA.md/CLAUDE.md count, stat'd at most ~once per second.

        ``_refresh_status`` runs at 20fps while a turn is active. Calling
        ``get_project_agent_md_paths()`` there re-stat'd four candidate paths
        every frame (~80 disk stats/sec) — the dominant in-turn UI lag. These
        files don't change mid-frame, so a 1s TTL cache is plenty.
        """
        now = time.monotonic()
        if hasattr(self, "_md_count_cache") and now - self._md_count_ts < 1.0:
            return self._md_count_cache
        try:
            from novacode_cli.config.config import settings

            count = len(settings.get_project_agent_md_paths())
        except Exception:  # noqa: BLE001
            count = 0
        self._md_count_cache = count
        self._md_count_ts = now
        return count

    def _get_agent_names(self) -> list[str]:
        if self._agent_names_cache is None:
            names: list[str] = []
            try:
                from novacode_cli.config.config import settings

                for name, _d, _scope in settings.get_all_agents():
                    names.append(name)
            except Exception:  # noqa: BLE001
                pass
            self._agent_names_cache = names
        return self._agent_names_cache

    # -- slash helpers --------------------------------------------------------
    def _help_text(self) -> Text:
        """Render /help — derived from the TUI_COMMANDS table, so a command
        registered there can never be missing here."""
        from novacode_cli.tui.reference_screens import help_entries

        t = Text()
        entries = help_entries(TUI_COMMANDS, getattr(self, "_plugin_commands", ()))
        for category in dict.fromkeys(entry.category for entry in entries):
            t.append(f"\n{category}\n", style="bold")
            for entry in entries:
                if entry.category == category:
                    t.append(f"  {entry.command}", style="bold")
                    if entry.aliases:
                        t.append(" (" + ", ".join(entry.aliases) + ")")
                    t.append(f" — {entry.description}\n")
        return t

    def _token_text(self) -> Text:
        if self.token_tracker is None:
            return Text("No token data available.", style="dim")
        try:
            bd = self.token_tracker.get_breakdown()
        except Exception:  # noqa: BLE001
            bd = None
        if not bd:
            return Text("No token usage captured yet.", style="dim")
        return Text(
            f"Context: {bd.usage_percentage:.1f}% used ({bd.total_tokens:,} tokens)",
            style="dim",
        )

    async def _render(self, e: Any) -> None:
        if harness := getattr(self, "_ui_harness", None):
            harness.observe(e)
        if isinstance(e, ev.StatusUpdate):
            self._set_status(e.message or "ready")
        elif isinstance(e, ev.ReasoningDelta):
            # Stream reasoning into a collapsed message (header shows live status).
            # The repaint is coalesced to 10fps via _schedule_stream_flush.
            self._reasoning_buf_parts.append(e.text)
            if self._reason_msg is None:
                self._reasoning_started_at = time.monotonic()
                self._reason_msg = ChatMessage(
                    Text("thinking...", style="dim italic"), "reason", collapsible=True
                )
                self._reason_msg.set_collapsed(collapsed=True)
                await self._mount(self._reason_msg)
                # Leading edge: show the first fragment now rather than waiting
                # out the coalescing interval.
                self._paint_stream()
            self._schedule_stream_flush()
            thinking_line = status_phrases.status_line("thinking", sticky_phrase=True)
            if self._activity != thinking_line:
                self._set_status(thinking_line)
        elif isinstance(e, ev.TextDelta):
            # Stream incremental prose into the in-progress Nova message widget.
            # Coalesced repaint (10fps) — see _schedule_stream_flush/_paint_stream.
            self._live_buf_parts.append(e.text)
            if self._stream_msg is None:
                name, color = self._current_agent_info()
                self._stream_msg = ChatMessage(self._agent_label(name, color), "nova")
                await self._mount(self._stream_msg)
                # Leading edge: show the first fragment now rather than waiting
                # out the coalescing interval.
                self._paint_stream()
            self._schedule_stream_flush()
            responding_line = status_phrases.status_line("responding", sticky_phrase=True)
            if self._activity != responding_line:
                self._set_status(responding_line)
        elif isinstance(e, ev.TextDiscard):
            self._stream_flush_scheduled = False
            if self._stream_msg is not None:
                try:
                    await self._stream_msg.remove()
                except Exception:  # noqa: BLE001
                    pass
                self._stream_msg = None
            self._live_buf = ""
        elif isinstance(e, ev.AssistantMessage):
            # Commit: finalize the streaming widget as rendered markdown. Cancel
            # any pending coalesced flush so it can't repaint a finalized widget.
            self._stream_flush_scheduled = False
            if self._stream_msg is not None:
                msg, self._stream_msg = self._stream_msg, None
                msg.update_header(self._agent_label(e.agent_name, e.agent_color))
                stream = getattr(msg, "_streaming", None)
                if stream is not None:
                    # Catch up on deltas the cancelled flush did not paint.
                    stream.update_text(self._rope_join(self._live_buf_parts))
                if stream is not None and stream.finish(e.text):
                    # What streamed is the answer: its blocks are already on
                    # screen, rendered once each; nothing is rendered again.
                    msg.raw_text = e.text
                else:
                    final = Markdown(e.text)
                    # A long reply is parsed and highlighted in a worker thread
                    # first, so committing it does not freeze the screen.
                    with contextlib.suppress(NoMatches):
                        await prerender_markdown(final, msg.query_one(".body"))
                    msg.update_body(final)
            else:
                await self._add_message(
                    self._agent_label(e.agent_name, e.agent_color),
                    "nova",
                    Markdown(e.text),
                )
            self._live_buf = ""
            await self._remove_reasoning()
            self._scroll_end()
            # Accumulate the reply's prose instead of speaking immediately.
            # Speech is deferred until the turn finishes (ev.Done) or pauses (ev.InterruptRequest)
            # to prevent it from getting cut off by intermediate events or subsequent steps.
            if self._voice_pipeline is not None and self._voice_speak_responses:
                # Speech needs a short summary, not another unbounded copy of
                # every intermediate answer during a long autonomous turn.
                if not e.is_subagent:
                    self._accumulated_reply = (self._accumulated_reply + "\n\n" + e.text[-16_000:])[
                        -16_000:
                    ]
            else:
                self._accumulated_reply = ""
            self._schedule_prune()
        elif isinstance(e, ev.ToolCall):
            self._set_status(f"running {e.name}…")
            base = e.display_str
            comp = CodeModePanel.for_call(
                e.name,
                e.args,
                e.display_str,
                # The turn clock is shared, so every row shows the same elapsed time.
                timing=ToolTiming(turn_started=self._turn_start or None),
            )
            body = comp.output
            await self._mount(comp)
            if isinstance(body, OutputLog):
                await comp.mount(
                    Static(
                        Text("Ctrl+B · run in background", style="dim"),
                        classes="background-shell-hint",
                    )
                )
            entry = (comp, body, base)
            if e.call_id:
                self._tool_components[e.call_id] = entry
            self._last_tool = entry
        elif isinstance(e, ev.ToolResult):
            if (e.call_id and e.call_id in self._tool_components) or (
                not e.call_id
                and self._last_tool is not None
                and isinstance(self._last_tool[0], CodeModePanel)
            ):
                # Finalize the matching row, including out-of-order results.
                self._finalize_tool(e.call_id, e.preview, e.full_output, is_error=e.is_error)
            else:
                self._mark_tool_group_result(e.call_id, is_error=e.is_error, detail=e.preview)
                if e.is_error:
                    # Keep the untruncated output so the group can expand it
                    # (see _set_tool_error_detail). Must run AFTER the mark,
                    # which is what registers the entry's index.
                    self._set_tool_error_detail(e.call_id, e.full_output)
                if e.call_id is not None:
                    self._tool_group_lines.pop(e.call_id, None)
                self._trim_tool_group_history()
            self._scroll_end()
            self._schedule_prune()
        elif isinstance(e, ev.FileOp) and e.parent_call_id:
            self._attach_nested_file_op(e)
        elif isinstance(e, ev.FileOp):
            # File operations retain their colored diff inside the compact row.
            rec = e.record
            errored = bool(getattr(rec, "error", None)) or (getattr(rec, "status", "") == "error")
            entry = (
                self._pop_tool(e.call_id)
                if (
                    (e.call_id and e.call_id in self._tool_components)
                    or (not e.call_id and self._last_tool is not None)
                )
                else None
            )
            if entry is not None:
                comp, body, base = entry
                # A bullet, not ✓/✗: the emoji are painted by the terminal's own
                # font, so /theme could not move them (see _render_tool_line).
                mark = "•"
                if isinstance(comp, CodeModePanel):
                    comp.finish(
                        e.full_output or getattr(rec, "read_output", None) or "",
                        is_error=errored,
                        preview=self._fileop_summary(rec),
                    )
                else:
                    comp.title = f"{base}  {mark} {_esc(self._fileop_summary(rec))}".rstrip()
                # Expand on failure (surface the error) AND on a successful change
                # with a diff — these dedicated write/edit panels exist precisely
                # to show what changed, so a collapsed diff defeats the purpose.
                if errored or getattr(rec, "diff", None):
                    comp.collapsed = False
                classic = self._fileop_body(rec, e.full_output)
                diff = self._fileop_diff(rec)
                if isinstance(body, DiffPreview) and diff:
                    body.set_diff(
                        diff, getattr(rec, "display_path", None), classic, self._diff_preview_style
                    )
                elif body is not None:
                    body.update(classic)
                # An agent-read image: a dedicated inspectable card under the card.
                image_path = getattr(rec, "read_image", None)
                if image_path:
                    with contextlib.suppress(Exception):
                        await self._transcript().mount(
                            ImageReadCard(str(image_path)),
                            after=comp if isinstance(comp, Widget) else None,
                        )
            else:
                self._mark_tool_group_result(
                    e.call_id, is_error=errored, detail=self._fileop_summary(rec)
                )
                image_path = getattr(rec, "read_image", None)
                if image_path:
                    with contextlib.suppress(Exception):
                        await self._transcript().mount(ImageReadCard(str(image_path)))
                if e.call_id is not None:
                    self._tool_group_lines.pop(e.call_id, None)
                self._trim_tool_group_history()
            self._scroll_end()
            self._schedule_prune()
        elif isinstance(e, ev.TodoUpdate):
            # Held in per-pane state so a session switch can repaint the
            # app-global dock with the pane the user is actually looking at.
            self._todos = list(e.todos or [])
            self._todos_agent = e.agent_name
            self._paint_todos(self._todos, e.agent_name)
        elif isinstance(e, ev.ErrorOutput):
            lines = e.text.splitlines()
            summary = next(
                (line.strip() for line in reversed(lines) if line.strip()), "Command failed"
            )
            title = f"Error output · {self._oneline(summary)} · {len(lines)} lines"
            output = OutputLog(classes="terminal-log", max_lines=_LOG_MAX_LINES, markup=False)
            output.write(Text(e.text, style=self._palette.tool_fail))
            card = Collapsible(output, title=_esc(title), collapsed=True)
            card.add_class("tool", "error-output")
            self._close_tool_group()
            await self._mount(card)
            self._scroll_end(force=False)
        elif isinstance(e, ev.CompactionNotice):
            self._stop_compaction_indicator()
            if not getattr(self, "_compaction_reported", False):
                self._log(Text("⟳ Context compacted", style="dim"))
            self._compaction_reported = False
            # A provider report from after compaction is newer than our estimate.
            # Only invalidate usage if the last report predates compaction.
            if self.token_tracker is not None:
                try:
                    if not e.preserve_api_context:
                        self.token_tracker.reset()
                    await self._update_context_breakdown()
                except Exception:  # noqa: BLE001
                    pass
                self._refresh_usage_metrics()
        elif isinstance(e, ev.ContextMessage):
            if e.event_type == "nova_oracle_progress":
                self._refresh_oracle()
                return
            if e.event_type in {"nova_prime_progress", "nova_prime_receipt"}:
                self._update_mode_badge(self.query_one("#prompt", PromptInput).text)
                if (
                    e.data
                    and e.data.get("storage_error")
                    and getattr(self, "_prime_storage_noticed", None) != e.record_id
                ):
                    self._prime_storage_noticed = e.record_id
                    self.notify(str(e.data["storage_error"]), severity="warning")
            if e.event_type == "nova_route":
                self._apply_route_event(e.data or {})
                return
            if e.event_type == "nova_compaction_start":
                self._start_compaction_indicator()
                return
            if e.event_type in ("nova_compaction_end", "nova_compaction_failed"):
                # Said when it happens, not only when the turn ends; the end-of-
                # turn CompactionNotice then does not say it again.
                ok = e.event_type == "nova_compaction_end"
                self._stop_compaction_indicator(e.message, ok=ok)
                self._compaction_reported = self._compaction_reported or ok
                return
            # Review-cycle start/complete are transient status, not log entries:
            # surface them on the live indicator above the input instead of
            # letting them scroll away in the transcript.
            if e.event_type == "nova_review_start":
                self._set_nova_indicator(
                    f"{text_icon(e.icon)} {e.message}", style=self._event_color(e.color)
                )
                return
            if e.event_type == "nova_review_complete":
                # Show briefly, then fade so the indicator doesn't linger.
                self._set_nova_indicator(
                    f"{text_icon(e.icon)} {e.message}",
                    style=self._event_color(e.color),
                    auto_clear=4.0,
                )
                return

            message = e.message
            if e.event_type == "nova_prime_receipt":
                message = message.partition("\n")[0] + ". Use /prime report for details."
            self._log(
                Text(message),
                transcript=e.event_type
                in {
                    "nova_command_output",
                    "nova_skill_read",
                    "nova_memory_read",
                },
            )
        elif isinstance(e, ev.SubagentActivity):
            await self._handle_subagent(e)
        elif isinstance(e, ev.SubagentTask):
            # Keep tracking state, but render local tasks only as inline text.
            self._ingest_subagent_task(e)
            # Code-Mode delegations live in the dock (like async tasks), not
            # as inline transcript cards.
            if e.phase_kind not in ("async", "code"):
                await self._show_inline_subagent(e)
        elif isinstance(e, ev.SubagentCompaction):
            row = self._subagent_rows.get(e.task_id)
            if row is not None:
                row.compacting = e.compacting
                self._schedule_subagents_paint()
        elif isinstance(e, ev.TeamNote):
            await self._show_team_note(e)
        elif isinstance(e, ev.SubagentPreview):
            # Collected unseen; the preview screen reads it when a row is opened.
            row = self._subagent_rows.get(e.task_id)
            if row is not None and row.phase_kind != "team":
                subagent_tasks.append_preview(
                    self._subagent_previews.setdefault(e.task_id, []), e.kind, e.text, e.call_id
                )
                subagent_tasks.record_detail(
                    self._subagent_details.setdefault(e.task_id, {}),
                    e.kind,
                    e.call_id,
                    name=e.name,
                    args=e.args,
                    output=e.output,
                )
        elif isinstance(e, ev.UsageUpdate):
            if self.token_tracker is not None:
                try:
                    self.token_tracker.add(
                        e.input_tokens,
                        e.output_tokens,
                        cache_read_tokens=e.cache_read_tokens,
                        cache_creation_tokens=e.cache_creation_tokens,
                        session_tokens=e.session_tokens,
                        # Cache reads are summed over every call of the turn, so
                        # the input they are a share of has to be as well: with
                        # only the last call's input the hit rate passed 100%.
                        session_input_tokens=e.session_input_tokens,
                        update_context=not e.context_reported,
                    )
                except Exception:  # noqa: BLE001
                    pass
                self._refresh_usage_metrics()
        elif isinstance(e, ev.ContextUsage):
            if self.token_tracker is not None and e.input_tokens > 0:
                self.token_tracker.record_context_usage(e.input_tokens)
                self._refresh_usage_metrics()
        elif isinstance(e, ev.InterruptRequest):
            if getattr(self, "_accumulated_reply", None):
                self._speak_reply(self._accumulated_reply)
                self._accumulated_reply = ""
            await self._handle_interrupt(e)
        elif isinstance(e, ev.Cancelled):
            self._stop_compaction_indicator()
            self._accumulated_reply = ""
            self._stop_foreground_subagents()
            if getattr(self, "_detach_cancelling", False):
                # The turn was cancelled by a Ctrl+B detach, not a real interrupt —
                # the command is now running as a background task.
                self._log(Text("● Command moved to background — agent is idle.", style=themed("primary")))
            else:
                self._log(Text("Interrupted.", style=themed("warning")))
        elif isinstance(e, ev.ContextOverflow):
            self._stop_compaction_indicator()
            # The provider rejected the request for being too long. Unlike other
            # provider errors this has one specific remedy — shrink the
            # conversation — so compact and retry ONCE. A second overflow after
            # compacting means the summary itself doesn't fit, and retrying
            # again would just loop.
            self._accumulated_reply = ""
            if getattr(self, "_overflow_retried", False):
                self._overflow_retried = False
                self._log(
                    Text(
                        "! Still over the context limit after compacting — the "
                        "conversation can't be shrunk further. Use /clear to start "
                        "fresh, or switch to a larger-context model.",
                        style=themed("bold error"),
                    )
                )
                for line in (e.message or "").splitlines():
                    self._log(Text(line, style=themed("warning")))
                return
            self._overflow_retried = True
            self._log(Text("! Context overflow — compacting and retrying…", style=themed("bold error")))
            # The provider's own words: an overflow is inferred from the error
            # text, so this is what tells a real one from a misread rejection.
            logger.warning("Context overflow reported by the provider: %s", e.message)
            for line in (e.message or "").splitlines()[:3]:
                self._log(Text(f"  {line[:300]}", style="dim"))
            await self._run_compact("")
            prompt = getattr(self, "_last_user_prompt", None)
            if prompt:
                await self._stream_prompt(prompt)
            else:
                self._log(
                    Text(
                        "Compacted. Re-send your message to continue.",
                        style="dim",
                    )
                )
            self._overflow_retried = False
        elif isinstance(e, ev.Error):
            self._stop_compaction_indicator()
            self._accumulated_reply = ""
            self._stop_foreground_subagents()
            # Provider failures (usage/rate limit, auth, connectivity) are
            # pre-formatted into a clean notice upstream and flagged; render them
            # as a calm warning. The formatter fallback covers any Error that
            # carries a raw provider exception without the flag.
            notice = e.message if e.is_provider_notice else None
            if notice is None and e.exception is not None:
                from novacode_cli.errors import friendly_model_error

                notice = friendly_model_error(e.exception)
            if notice:
                for line in notice.splitlines():
                    self._log(Text(line, style=themed("warning")))
            else:
                self._log(Text(f"Error: {e.message}", style=themed("error")))
        elif isinstance(e, ev.Done):
            self._stop_compaction_indicator()
            self._stop_foreground_subagents()
            if getattr(self, "_accumulated_reply", None):
                self._speak_reply(self._accumulated_reply)
                self._accumulated_reply = ""
            self._share_turn_end_reads(True)
            await self._sync_async_task_watcher()
            # The turn is over, so the panel's rows are final: leave them readable
            # (folded to the header) until the next turn's first dispatch.
            self._subagents_stale = True
            if self._subagent_rows:
                self._subagents_collapsed = True
                self._paint_subagents()

    def _notify_async_done(self, level: str, title: str, message: str) -> None:
        """Surface a finished async subagent as a notification, and — when the
        agent is idle — proactively trigger a turn that fetches and reports the
        result, so the user doesn't have to ask for a status report."""
        root = getattr(self, "_root_pane", None)
        hidden = root is not None and root is not getattr(self, "_active_pane", None)
        state = root.state.get("session_state") if hidden else self.session_state
        try:
            state.add_notification(level, title, message, source="async-agent")
        except Exception:  # noqa: BLE001
            pass
        # Extract the full task_id the watcher embeds so we can drive a turn.
        m = re.search(r"\[async_task_id=([^\]]+)\]", message)
        task_id = m.group(1) if m else None
        if not task_id:
            return
        if hidden:
            self._queue_pending_job_note(
                f"Async task {task_id} finished. Fetch it with check_async_task('{task_id}')."
            )
            return
        pending = self._pending_async_completion_ids
        if task_id not in pending:
            pending.append(task_id)
        self._schedule_pending_async_report()

    def _schedule_pending_async_report(self) -> None:
        """Fetch queued completions once the current turn has fully settled."""
        if (
            not self._pending_async_completion_ids
            or getattr(self, "_turn_active", False)
            or getattr(self.session_state, "approved_plan_content", None)
            or self._async_report_scheduled
        ):
            return
        self._async_report_scheduled = True
        self.set_timer(0.05, self._dispatch_pending_async_report)

    def _dispatch_pending_async_report(self) -> None:
        self._async_report_scheduled = False
        if (
            getattr(self, "_turn_active", False)
            or getattr(self.session_state, "approved_plan_content", None)
            or not self._pending_async_completion_ids
        ):
            return
        task_id = self._pending_async_completion_ids.pop(0)
        self._log(Text("↻ Async agent finished — fetching result…", style=themed("primary")))
        self._auto_report_async_done(task_id)

    @work(exclusive=True, group="turn")
    async def _auto_report_async_done(self, task_id: str) -> None:
        """Proactively report a finished async subagent's result.

        Injects a visible message into the transcript and runs a turn that asks
        the agent to fetch the task result and summarize it — closing the gap
        where a finished remote agent otherwise waits for the user to ask."""
        try:
            await self._report_async_result(task_id)
        except asyncio.CancelledError:
            # The exclusive turn group cancelled this report because a newer
            # one started (or the turn was replaced). The id was already popped
            # from the queue, so re-queue it — a cancelled report must not lose
            # the completion delivery.
            if task_id not in self._pending_async_completion_ids:
                self._pending_async_completion_ids.insert(0, task_id)
            raise

    async def _report_async_result(self, task_id: str) -> None:
        """The report turn body: inject the notice, then run the fetch turn."""
        if getattr(getattr(self, "_active_pane", None), "kind", "root") != "root":
            self._queue_pending_job_note(
                f"Async task {task_id} finished. Fetch it with check_async_task('{task_id}')."
            )
            return
        try:
            await self._add_message(
                self._user_label(),
                "user",
                Text(f"[async agent finished — auto-reporting result]"),
            )
        except Exception:  # noqa: BLE001
            pass
        prompt = (
            f"[Async subagent finished] A remote async subagent has completed. "
            f"Fetch its result with check_async_task('{task_id}') and give the "
            f"user a concise summary of what it produced. If the task errored, "
            f"report the error clearly."
        )
        await self._stream_prompt(prompt)

    #: How long a state read is shared (see :meth:`_read_state`).
    _STATE_SHARE_SECONDS = 2.0

    async def _read_state(self, agent: Any, config: dict, *, timeout: float | None = None) -> Any:
        """``agent.aget_state(config)``, shared by the reads that follow one another.

        A turn's end read the same state three times in a second (the async-task
        watcher, the session save, the /context breakdown). Each read rebuilds
        the message history from the checkpoint store on this loop -- 0.3 s on a
        short conversation, 2 s and more on a long one (freeze.log) -- and the
        state cannot change between them. So within that window, opened by the
        turn's ``Done`` and closed when its wrap-up ends (see
        :meth:`_share_turn_end_reads`), one read serves them all and callers
        that overlap wait on the same one. Every other read is fresh: a
        /compact or /clear just after a turn must see the state it changed.
        """
        thread = (config.get("configurable") or {}).get("thread_id")
        key = (id(agent), thread)
        now = time.monotonic()
        cached = getattr(self, "_state_read", None)
        if (
            cached is not None
            and cached[0] == key
            and now - cached[1] < self._STATE_SHARE_SECONDS
            and getattr(self, "_share_state_reads", False)
        ):
            pending = cached[2]
        else:
            pending = asyncio.ensure_future(agent.aget_state(config))
            self._state_read = (key, now, pending)
        # shield: one caller's timeout must not cancel the read the others share.
        read = asyncio.shield(pending)
        try:
            return await (asyncio.wait_for(read, timeout) if timeout else read)
        except BaseException:
            if pending.done() and (pending.cancelled() or pending.exception() is not None):
                self._state_read = None  # never share a failed read
            raise

    def _share_turn_end_reads(self, share: bool) -> None:
        """Open (at ``Done``) or close (after the wrap-up) the shared-read window."""
        self._share_state_reads = share
        if share:
            self._state_read = None  # nothing read mid-turn may be served after it

    async def _sync_async_task_watcher(self) -> None:
        """After a turn, watch any newly-launched async subagent so its completion
        surfaces as a notification. Async subagents are otherwise fire-and-forget
        (start returns a task_id and nothing pushes completion back), so without
        this a finished remote agent never reaches the user until they poll."""
        if self.agent is None or self.session_state is None:
            return
        try:
            config = {"configurable": {"thread_id": self.session_state.thread_id}}
            state = await self._read_state(self.agent, config, timeout=5.0)
            tasks = state.values.get("async_tasks") or {}
        except Exception:  # noqa: BLE001 — never let telemetry break a turn
            return
        if not tasks:
            return
        watcher = getattr(self, "_async_watcher", None)
        if watcher is None:
            from novacode_cli.remote.async_task_watcher import AsyncTaskWatcher

            watcher = AsyncTaskWatcher(self._notify_async_done)
            self._async_watcher = watcher
        watcher.sync_from_state(tasks)
        self._ingest_async_tasks(tasks)
        # Surface newly-running agents in the ⚙ tasks bar right away (and start
        # its 1s runtime ticker, which will also drop them once they finish).
        try:
            self._refresh_tasks_bar()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _remote_approval_label(pane: SessionPane | None) -> str:
        return f"Session {pane.sid}" if pane is not None else "main"

    def _cancel_remote_approvals(self, pane: SessionPane) -> None:
        """A stopped session cannot accept a decision intended for its old turn."""
        asked = getattr(pane, "remote_question", None)
        if asked is not None and not asked.done():
            asked.set_result(None)
        approvals = getattr(self, "_remote_approvals", None)
        if approvals is not None:
            approvals.cancel(NovaApp._remote_approval_label(pane))

    def _remote_approval_origin(
        self, pane: SessionPane | None = None, *, include_mirrors: bool = False
    ) -> RemoteMessage | None:
        """Only remote-origin turns can request approval in their originating chat.

        With ``include_mirrors``, a turn typed in the terminal may also be answered from the
        paired phone that is following it (the phone shows the session, so it can answer for
        it); other chat bridges never gain that.
        """
        pane = pane if pane is not None else getattr(self, "_active_pane", None)
        if pane is not None and getattr(pane, "kind", "root") == "child":
            turns = getattr(pane, "remote_turns", ())
            origin = turns[0].msg if turns else None
        else:
            origin = getattr(self, "_remote_msg", None)
        platform = getattr(getattr(origin, "platform", None), "value", None)
        if platform in {"telegram", "discord", "mobile"}:
            return origin
        if not include_mirrors:
            return None
        streams = list(getattr(pane, "remote_mirrors", {}).values()) if pane is not None else []
        if pane is None or getattr(pane, "kind", "root") != "child":
            streams += list(getattr(self, "_local_remote_streams", ()))
        for target, _status, _answer in streams:
            if getattr(getattr(target, "platform", None), "value", None) == "mobile":
                return target
        return None

    @staticmethod
    def _is_mobile(origin: RemoteMessage | None) -> bool:
        return getattr(getattr(origin, "platform", None), "value", None) == "mobile"

    async def _tool_decision(
        self, modal: Any, request: dict, origin: RemoteMessage, pane: SessionPane | None
    ) -> tuple[dict | None, str | None]:
        """The terminal and the phone share one tool decision; the first answer wins.

        Returns ``(remote_result, None)`` when the phone answered, ``(None, choice)`` for the
        terminal's choice. The loser is withdrawn, so a phone card never outlives the decision.
        """

        async def local_choice() -> str | None:
            try:
                return await self.push_screen_wait(modal)
            finally:
                if modal.is_mounted:
                    with contextlib.suppress(Exception):
                        await modal.dismiss("reject")

        remote = asyncio.create_task(NovaApp._ask_remote_approval(self, "tool", request, origin, pane))
        local = asyncio.create_task(local_choice())
        try:
            done, _ = await asyncio.wait({remote, local}, return_when=asyncio.FIRST_COMPLETED)
            if remote in done:
                return remote.result(), None
            return None, local.result()
        finally:
            for task in (remote, local):
                if not task.done():
                    task.cancel()
            await asyncio.gather(remote, local, return_exceptions=True)

    async def _ask_remote_approval(
        self,
        kind: str,
        payload: dict,
        origin: RemoteMessage,
        pane: SessionPane | None = None,
    ) -> dict:
        """Wait for a single scoped decision without changing the approval policy."""
        from novacode_cli.remote.approvals import RemoteApprovalBroker

        broker = getattr(self, "_remote_approvals", None)
        if broker is None:
            broker = self._remote_approvals = RemoteApprovalBroker()
        self.notify("Approval required in the originating remote chat.", severity="warning")
        return await broker.request(
            origin, kind, payload, label=NovaApp._remote_approval_label(pane)
        )

    async def _ask_plan_approval(
        self,
        content: str | None,
        title: str,
        *,
        origin: RemoteMessage | None = None,
        pane: SessionPane | None = None,
        payload: dict | None = None,
    ) -> str:
        """The terminal and originating chat share one single-use plan decision."""
        origin = origin or NovaApp._remote_approval_origin(self, pane, include_mirrors=True)
        modal = PlanApprovalModal(
            title, Markdown(content) if content else "Review the plan before proceeding."
        )
        if origin is None:
            return await self.push_screen_wait(modal)
        request = payload if payload is not None else {}
        request["plan"] = content
        if not content:
            # Never offer terminal approval for an unavailable remote plan.
            await NovaApp._ask_remote_approval(self, "plan", request, origin, pane)
            return "refine"

        async def local_choice() -> str:
            try:
                return await self.push_screen_wait(modal)
            finally:
                if modal.is_mounted:
                    with contextlib.suppress(Exception):
                        await modal.dismiss("refine")

        remote = asyncio.create_task(
            NovaApp._ask_remote_approval(self, "plan", request, origin, pane)
        )
        local = asyncio.create_task(local_choice())
        try:
            done, _ = await asyncio.wait({remote, local}, return_when=asyncio.FIRST_COMPLETED)
            if remote in done:
                result = remote.result()
                choice = "manual" if result.get("response", {}).get("approved") else "refine"
            else:
                choice = local.result()
        finally:
            for task in (remote, local):
                if not task.done():
                    task.cancel()
            # Retract remote buttons and the owned modal before implementation starts.
            await asyncio.gather(remote, local, return_exceptions=True)
        return choice

    async def _ask_remote_question(
        self, question_request: dict, *, msg: Any = None, pane: SessionPane | None = None
    ) -> dict:
        """Route an agent question to the remote user (the phone, Discord, Telegram).

        ``msg`` and ``pane`` name a spawned session's own conversation; without them
        it is the main session's.
        """
        from novacode_cli.remote.questions import question_text, read_answer
        from novacode_cli.ui.question_prompt import QuestionResponse

        message_text = question_text(question_request)

        retract = None
        msg = msg or self._remote_msg
        try:
            ask_fn = getattr(msg, "ask_fn", None)
            if ask_fn is not None:
                retract = await ask_fn(message_text)
            else:
                await msg.reply_fn(message_text)
        except Exception as ex:  # noqa: BLE001
            # The user never saw the question, so waiting for their answer would
            # hang the turn forever. Let the agent continue without one.
            self._log(Text(f"Failed to send remote question: {ex}", style=themed("error")))
            return {"response": QuestionResponse(answer="", selected_index=None)}

        holder, slot = (
            (self, "_remote_question_future") if pane is None else (pane, "remote_question")
        )
        future = asyncio.get_running_loop().create_future()
        setattr(holder, slot, future)
        try:
            m = await future
        finally:
            setattr(holder, slot, None)
            # Answered (or the turn was cancelled): take the question down, so
            # the chat never shows a question that is no longer open.
            if retract is not None:
                with contextlib.suppress(Exception):
                    await retract()

        if m is None:  # its session stopped
            return {}
        return read_answer(getattr(m, "text", "") or "", question_request.get("options") or [])

    @on(QuestionDock.Answered)
    def _on_question_answered(self, message: QuestionDock.Answered) -> None:
        """Resolve the pending question with the option the user chose."""
        from novacode_cli.ui.question_prompt import QuestionResponse

        self._resolve_question(
            {
                "response": QuestionResponse(
                    answer=message.answer, selected_index=message.selected_index
                )
            }
        )

    @on(QuestionDock.Dismissed)
    def _on_question_dismissed(self, _message: QuestionDock.Dismissed) -> None:
        """Escape dismisses the question only — the turn keeps running."""
        from novacode_cli.ui.question_prompt import QuestionResponse

        self._resolve_question({"response": QuestionResponse(answer="", selected_index=None)})

    def _resolve_question(self, result: dict) -> None:
        future = self._question_future
        if future is not None and not future.done():
            future.set_result(result)

    async def _show_question_dock(self, payload: object) -> dict:
        """Show the docked answer list and await the user's answer.

        The dock is already mounted inside ``#prompt-dock``; this fills it,
        reveals it, and waits for the ``Answered``/``Dismissed`` message the
        widget posts. A docked widget is not a screen, so there is no
        ``push_screen_wait`` to block on — hence the explicit future.

        Returns:
            The same ``{"response": QuestionResponse}`` shape ``QuestionModal``
            produced, so the tool and the remote bridge are unaffected.
        """
        dock = self.query_one("#question-dock", QuestionDock)
        self._question_future = asyncio.get_running_loop().create_future()
        dock.activate(payload if isinstance(payload, dict) else {})
        try:
            return await self._question_future
        finally:
            self._question_future = None
            dock.deactivate()
            # Hand focus back, or the prompt stays dead to the keyboard.
            self.query_one("#prompt", PromptInput).focus()

    async def _handle_interrupt(
        self,
        e: "ev.InterruptRequest",
        *,
        pane: SessionPane | None = None,
    ) -> None:
        # Resolve in a finally so a handler that raises before set_result fails
        # closed (reject) instead of leaving the agent loop awaiting forever.
        try:
            await self._handle_interrupt_inner(e, pane=pane)
        finally:
            if not e.future.done():
                from novacode_cli.core.agent_loop import default_interrupt_response

                e.future.set_result(default_interrupt_response(e.kind))

    async def _handle_interrupt_inner(
        self,
        e: "ev.InterruptRequest",
        *,
        pane: SessionPane | None = None,
    ) -> None:
        state = (
            pane.state.get("session_state", self.session_state)
            if pane is not None and pane is not getattr(self, "_active_pane", None)
            else self.session_state
        )
        backend = pane.state.get("backend") if pane is not None else getattr(self, "backend", None)
        origin = NovaApp._remote_approval_origin(self, pane, include_mirrors=True)
        if e.kind == "oracle":
            run = getattr(state, "oracle_run", None)
            if (
                run is not None
                and run.identity == e.payload.get("run_id")
                and self._remote_msg is None
            ):
                self._refresh_oracle()
                await e.future
            return
        if e.kind == "tool":
            req = e.payload
            from novacode_cli.ui.hitl_approval import check_plan_mode_blocked

            blocked, rejection = check_plan_mode_blocked(req, state.plan_mode_enabled)
            if blocked and rejection:
                e.future.set_result({"decisions": rejection["decisions"], "any_rejected": True})
                return
            action_requests = req["action_requests"]
            if state.auto_approve and not req.get("requires_owner_approval"):
                e.future.set_result(
                    {
                        "decisions": [{"type": "approve"} for _ in action_requests],
                        "any_rejected": False,
                    }
                )
                return
            if origin is not None and not NovaApp._is_mobile(origin):
                e.future.set_result(
                    await NovaApp._ask_remote_approval(self, "tool", req, origin, pane)
                )
                return
            review = next(
                (ar["approval_review"] for ar in action_requests if ar.get("approval_review")),
                None,
            )
            modal = ApprovalModal(
                f"Tool action requires approval · {review}"
                if review
                else "Tool action requires approval",
                _approval_details(action_requests),
            )
            if origin is not None:  # the phone: it answers here or in the terminal, once
                answered, choice = await NovaApp._tool_decision(self, modal, req, origin, pane)
                if answered is not None:
                    e.future.set_result(answered)
                    return
            else:
                choice = await self.push_screen_wait(modal)
            if choice not in {"approve", "session", "always", "auto"}:
                e.future.set_result(
                    {
                        "decisions": [
                            {"type": "reject", "message": "Rejected by user"}
                            for _ in action_requests
                        ],
                        "any_rejected": True,
                    }
                )
                return

            if choice in ("session", "always"):
                from dataclasses import replace

                from novacode_cli.security.remember import apply_remember
                from novacode_cli.security.rule_synthesis import synthesize_rule

                for ar in action_requests:
                    name, args = ar.get("name", ""), ar.get("args", {})
                    if choice == "session":
                        apply_remember("session", name, args, session=req.get("approval_session"))
                        self._log(Text(f"● Allowed `{name}` for this session.", style=themed("success")))
                    else:
                        rule = synthesize_rule(name, args)
                        out = await self.push_screen_wait(RememberRuleModal(rule))
                        if out:
                            edited = replace(rule, value=out["value"])
                            res = apply_remember(
                                "always",
                                name,
                                args,
                                target=out["target"],
                                rule=edited,
                                session=req.get("approval_session"),
                            )
                            if res.saved_path is not None:
                                self._log(Text(f"● Saved to {res.saved_path}", style=themed("success")))
                            else:
                                self._log(
                                    Text(
                                        f"! Could not save rule ({res.error}); "
                                        "kept for this session.",
                                        style=themed("warning"),
                                    )
                                )
                        else:
                            self._log(Text("Not saved — approved this call only.", style="dim"))
                e.future.set_result(
                    {
                        "decisions": [{"type": "approve"} for _ in action_requests],
                        "any_rejected": False,
                    }
                )
                return

            if choice == "auto":
                # Approve everything for the rest of this session: the worker
                # too, and kept past the end of a plan run or /remote stop.
                if await self._apply_auto_approve(state, True, pane=pane):
                    self.notify("Auto-approve on for this session.", timeout=3)
                else:
                    self.notify(
                        "Approved this call; auto-approve could not reach the session.",
                        severity="warning",
                    )
            e.future.set_result(
                {
                    "decisions": [{"type": "approve"} for _ in action_requests],
                    "any_rejected": False,
                }
            )
        elif e.kind == "question":
            if self._remote_msg is not None:
                result = await self._ask_remote_question(e.payload)
            else:
                result = await self._show_question_dock(e.payload)
            e.future.set_result(result)
        elif e.kind == "plan":
            content = None
            try:
                from novacode_cli.ui.interrupt_handlers import resolve_plan_content

                inline = e.payload.get("plan") if isinstance(e.payload, dict) else None
                if origin is not None and pane is not None and pane.kind == "child":
                    # Only the worker can resolve its own workspace's saved plan.
                    content = inline
                else:
                    content, _ = resolve_plan_content(
                        getattr(state, "todos", None),
                        state,
                        backend=backend,
                        inline_plan=inline,
                    )
            except Exception:  # noqa: BLE001
                pass
            choice = await NovaApp._ask_plan_approval(
                self,
                content,
                "Plan requires approval",
                origin=origin,
                pane=pane,
                payload=e.payload if isinstance(e.payload, dict) else None,
            )
            if choice in ("auto", "manual"):
                state.plan_mode_enabled = False
                if pane is None or pane is getattr(self, "_active_pane", None):
                    self._update_mode_badge()
                if choice == "auto" and not (
                    isinstance(e.payload, dict) and e.payload.get("factory") is True
                ):
                    # "Auto-approve edits" is scoped to THIS plan's execution
                    # run. Future plans always require their own user approval;
                    # restoring this flag also keeps later tool actions from
                    # inheriting the current plan's edit permissions.
                    # _maybe_run_approved_plan restores the flag when the run
                    # ends (unless the user had auto-approve on globally).
                    if not getattr(state, "auto_approve", False):
                        self._plan_scoped_auto_approve = True
                    state.auto_approve = True
                # A separate plan agent never executes, so retain its resolved
                # text for the main-agent handoff. Self-planning is captured by
                # the canonical loop and handed off there after approval.
                if content and getattr(state, "plan_agent", None) is not None:
                    try:
                        state.set_approved_plan(content)
                    except Exception:  # noqa: BLE001
                        pass
                e.future.set_result(
                    {
                        "response": {
                            "approved": True,
                            "mode": choice,
                        },
                        "state_update": {"plan_mode_enabled": False},
                    }
                )
            else:
                # Refine — stay in plan mode; the user's next message routes to
                # the plan agent to revise (the "chat to refine" flow).
                e.future.set_result(
                    {
                        "response": {
                            "approved": False,
                            "action": "refine",
                            "feedback": "",
                        },
                        "state_update": {},
                    }
                )
        else:
            e.future.set_result(None)


async def run_tui(
    *,
    agent,
    assistant_id,
    session_state,
    backend,
    token_tracker,
    image_tracker,
    model_name,
    model_provider: str | None = None,
    session_manager=None,
    restored_messages=None,
    sandbox_id: str | None = None,
    sandbox_type: str | None = None,
    sandbox_meta: dict | None = None,
) -> None:
    """Launch the Textual chat app and run until the user exits."""
    from novacode_cli.tui.avatar import native_image_type

    native_image_type()
    app = NovaApp(
        agent=agent,
        assistant_id=assistant_id,
        session_state=session_state,
        backend=backend,
        token_tracker=token_tracker,
        image_tracker=image_tracker,
        model_name=model_name,
        model_provider=model_provider,
        session_manager=session_manager,
        restored_messages=restored_messages,
        sandbox_id=sandbox_id,
        sandbox_type=sandbox_type,
        sandbox_meta=sandbox_meta,
    )
    # Keep stray output off the screen while Textual owns the terminal. Textual
    # redirects prints to its own capture, but the shared Rich console (on Windows
    # built around the real stdout buffer at import) and any logging handler that
    # predates the app still write underneath the frame, and that text stays
    # there until a later repaint covers those cells -- the "stale text only a
    # scroll clears" artifact. The guard collects it instead, and it is printed
    # once the terminal is ours again.
    from novacode_cli.tui.output_guard import guard_output

    stray = guard_output()
    # Give the UI loop more chances to run while shell worker threads drain output.
    previous_switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(0.002)
    try:
        with stray:
            await app.run_async()
    finally:
        sys.setswitchinterval(previous_switch_interval)
        await app._save_session(
            pane=getattr(app, "_root_pane", None),
            task_status="crashed" if getattr(app, "_exception", None) else "active",
        )
    if captured := stray.output():
        # write(), not the Rich console: this text is unfiltered library output and
        # must not be re-interpreted as markup.
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(f"Output captured while the TUI was running:\n{captured}\n")
    if not getattr(app, "_exception", None):
        from novacode_cli.ui.exit_summary import print_exit_summary

        with contextlib.suppress(OSError):
            await print_exit_summary(app)
