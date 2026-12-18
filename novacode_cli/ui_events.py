"""UI-agnostic event types for the agent stream.

These dataclasses describe *what happened* during an agent run, decoupled from
*how it is rendered*. ``execute_task`` (in :mod:`novacode_cli.ui.execution`)
produces these and hands them to a :class:`~novacode_cli.ui_renderer.StreamRenderer`,
so the same streaming/interrupt logic can drive either the legacy ``rich`` +
``prompt_toolkit`` UI or the new Textual TUI.

Display events flow one-way (agent -> renderer). Human-in-the-loop interrupts are
*not* modelled here because they require a response; those are handled by the
``request_*`` methods on the renderer protocol instead.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class StatusUpdate:
    """Spinner / activity-indicator text. ``message=None`` hides the indicator."""

    message: str | None


@dataclass
class TextDelta:
    """An incremental chunk of assistant prose (main agent), for live streaming.

    Renderers may show these in a transient "live" region. The authoritative,
    deduplicated/markdown-rendered version arrives later as
    :class:`AssistantMessage` (commit) or is dropped via :class:`TextDiscard`
    (e.g. internal-context text that should not be shown).
    """

    text: str


@dataclass
class ReasoningDelta:
    """An incremental chunk of the model's reasoning / extended-thinking trace.

    Surfaced for observability; renderers typically show it dimmed and transient
    (it is not part of the committed answer)."""

    text: str


@dataclass
class TextDiscard:
    """The currently-streaming text was suppressed; drop any live preview."""


@dataclass
class AssistantMessage:
    """A finalized chunk of assistant prose, ready to render as markdown."""

    text: str
    agent_name: str
    agent_color: str
    is_subagent: bool = False


@dataclass
class ToolCall:
    """A tool invocation by the (main) agent."""

    name: str
    display_str: str
    icon: str
    is_main_agent: bool = True
    args: dict[str, Any] = field(default_factory=dict)
    call_id: str | None = None
    parent_tool_use_id: str | None = None
    """The task id of the subagent this call belongs to (None on main-agent
    calls) — Claude-Code-style correlation for stream consumers."""


@dataclass
class ToolResult:
    """A completed tool call: a condensed preview plus the full output.

    ``preview`` is the one-line summary; ``full_output`` is the complete tool
    output so renderers can offer an expandable view. ``call_id`` ties the
    result back to its :class:`ToolCall` (for parallel tool use).
    """

    preview: str
    is_error: bool = False
    full_output: str = ""
    call_id: str | None = None
    parent_tool_use_id: str | None = None
    """The task id of the subagent this result belongs to (None on main-agent
    results) — Claude-Code-style correlation for stream consumers."""


@dataclass
class FileOp:
    """A completed file operation (read/create/edit/delete).

    ``record`` is the tracker record produced by the session file-op tracker
    (see :mod:`novacode_cli.file_ops`); renderers may pass it to
    ``render_file_operation``. ``full_output`` is the tool's raw output (e.g.
    file contents) and ``call_id`` ties it to the originating :class:`ToolCall`.
    """

    record: Any
    full_output: str = ""
    call_id: str | None = None
    parent_call_id: str | None = None
    """The call this operation happened inside, when it had no tool call of its
    own — a Code Mode snippet's nested edit. The card for ``parent_call_id``
    shows the diff; ``call_id`` stays ``None`` so consumers that pair results
    with calls are not told the outer call finished early."""


@dataclass
class TodoUpdate:
    """The current todo list changed."""

    todos: list[dict]
    agent_name: str | None = None


@dataclass
class ErrorOutput:
    """Raw error text (e.g. a failed shell command) to surface to the user."""

    text: str


@dataclass
class CompactionNotice:
    """Context was auto-compacted during the turn."""

    preserve_api_context: bool = False
    """A newer main-model request already reported its post-compaction usage."""


@dataclass
class SubagentActivity:
    """A subagent status change (dispatched / progress / completed).

    Kept intentionally loose; the legacy renderer drives the existing
    ``SubagentTracker`` directly, while the Textual renderer can show a compact
    live summary from these fields.
    """

    kind: str  # "dispatched" | "completed" | "status"
    subagent_type: str | None = None
    message: str | None = None
    detail: str | None = None
    color: str | None = None
    call_id: str | None = None  # tool call id for matching dispatch ↔ completion


@dataclass
class SubagentTask:
    """One dispatch, as a row in the dynamic-subagents panel.

    Distinct from :class:`SubagentActivity`, which drives the per-subagent card in
    the transcript and carries only a loose human summary. This is the panel's
    shape: one row per dispatch, with the fields its columns need, so a fan-out of
    parallel tasks can be listed side by side instead of as N cards.

    Producers: the ``langchain-quickjs`` ``task()`` bridge via LangGraph's custom
    stream (a fan-out shares one ``phase_id``), the sync ``task`` tool, and the
    async-task watcher. A row is emitted at dispatch and re-emitted with the same
    ``task_id`` when it finishes, so consumers upsert rather than append.
    """

    task_id: str  # quickjs "ptc_task_<uuid8>", or the tool call id
    status: str = "running"  # "running" | "done" | "failed" | "stopped"
    phase_id: str | None = None  # eval_id; None = a dispatch outside a fan-out
    phase_kind: str = "eval"  # "eval" | "code" | "direct" | "async" | "team" (execution path)
    subagent_type: str = ""
    label: str = ""  # the bridge's label, else the task description
    description: str = ""
    started_at: float = 0.0  # wall clock, stamped when the row first arrives
    duration_ms: int | None = None  # filled in by the completing event
    error: str = ""
    model: str | None = None  # what the task actually ran on
    compacting: bool = False
    context_used: int = 0
    context_window: int = 0


@dataclass
class SubagentCompaction:
    """A subagent started or finished summarizing its context."""

    task_id: str
    compacting: bool


@dataclass
class SubagentPreview:
    """One thing a running in-process subagent just did, for its panel row.

    ``task_id`` is the :class:`SubagentTask` row it belongs to. Shown only when
    the user opens that row, so consumers without a preview can ignore it.
    """

    task_id: str
    kind: str  # "text" | "tool" | "result" | "error" | "status"
    text: str = ""
    call_id: str = ""  # ties a "result"/"error" to the "tool" it answers
    # What the panel needs to draw the call the way the main page does. Local only:
    # the headless, pipe and phone feeds name their fields and never send these.
    name: str = ""  # a "tool" entry's tool name
    args: dict[str, Any] | None = None  # a "tool" entry's arguments
    output: str = ""  # a "result"/"error" entry's output, cut to a bounded length


@dataclass
class TeamNote:
    """A message between teammates, or a teammate's finished report (Team mode).

    ``sender`` and ``to`` are agent names (nova, serena, nora, ralph, bambi). ``kind`` is
    ``"message"`` for ``team_message`` traffic or ``"report"`` for a teammate's
    final answer to the lead. Shown in the transcript; consumers may ignore it.
    """

    sender: str
    to: str
    text: str
    kind: str = "message"  # "message" | "report"


@dataclass
class UsageUpdate:
    """Latest main-model context plus cumulative usage across its calls."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    session_tokens: int | None = None
    session_input_tokens: int | None = None
    context_reported: bool = False


@dataclass
class ContextUsage:
    """The size of the main model's latest request, as its provider counted it.

    Sent as each model call reports usage, so the context gauge moves during a
    long turn; :class:`UsageUpdate` arrives once, when the turn ends.
    """

    input_tokens: int = 0


@dataclass
class InterruptRequest:
    """A human-in-the-loop request that needs a response before resuming.

    The consumer fulfils ``future`` with the decision; ``run_agent_stream``
    awaits it and resumes the graph with the result.

    - kind ``"tool"``    -> payload is a ``HITLRequest``; response is
      ``{"decisions": [...], "any_rejected": bool}``.
    - kind ``"question"``-> payload is the question request dict; response is the
      HITL response object to resume with.
    - kind ``"plan"``    -> payload is the current todos list; response is
      ``{"response": <HITLResponse>, "state_update": dict}``.
    """

    kind: str  # "tool" | "question" | "plan"
    payload: Any
    future: "asyncio.Future[Any]"


@dataclass
class Done:
    """The agent run finished normally."""

    had_response: bool = False


@dataclass
class ContextMessage:
    """System-level context message (not user or assistant text).

    Used for things like review cycle notifications, skill creation, or other
    system-level status messages that should appear in the UI but are not part
    of the direct conversation flow.
    """

    message: str
    event_type: str = ""
    """Semantic type like 'nova_review_start', 'nova_review_complete', etc."""
    icon: str = "•"
    color: str = "cyan"
    record_id: str | None = None
    data: dict[str, Any] | None = None


@dataclass
class Cancelled:
    """The run was cancelled (Ctrl+C / Escape) and cleaned up."""


@dataclass
class ContextOverflow:
    """The provider rejected the request because the context was too long.

    Distinct from :class:`Error` because it is *recoverable in one specific
    way*: compact the conversation and retry. Plain backoff would fail
    identically, so renderers that can compact (the TUI) should do that and
    retry once; renderers that cannot should show ``message`` like any other
    provider notice.
    """

    message: str
    exception: BaseException | None = None


@dataclass
class Error:
    """The run failed with an error to surface.

    ``is_provider_notice`` marks a recognised model-provider failure (usage/rate
    limit, auth, connectivity) whose ``message`` has already been formatted into
    a clean, actionable notice by :func:`novacode_cli.errors.friendly_model_error`.
    Renderers use it to style the message as a warning rather than a raw error.
    """

    message: str
    exception: BaseException | None = None
    is_provider_notice: bool = False


@dataclass
class CouncilUpdate:
    """One progress event from a planning council.

    The client folds these into a single in-place card, the way the Textual
    `CouncilCard` does. Every field is additive: a newer server can send an
    event name an older client does not render without breaking the feed.
    """

    prompt: str = ""
    run_id: str = ""
    event: str = ""
    phase: str = ""
    agent_id: str = ""
    agent_name: str = ""
    reason: str = ""
    proposals: int = 0
    critiques: int = 0
    ballots: int = 0
    entropy: float | None = None
    agents: list[dict] = field(default_factory=list)
    outcome: str = ""
    status: str = ""
