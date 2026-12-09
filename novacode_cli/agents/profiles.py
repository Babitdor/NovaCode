"""Identity and working strategy for the composer agents.

Every agent has the same tools. A profile changes how the agent approaches a task
(its system prompt), never what it is allowed to call.
"""

# ruff: noqa: INP001 -- Match the existing agents namespace.

from __future__ import annotations

from contextvars import ContextVar
from importlib.resources import files
from typing import TYPE_CHECKING, Literal, cast

from deepagents.middleware._utils import append_to_system_message
from langchain.agents.middleware.types import AgentMiddleware, ModelRequest
from langchain.tools import tool as agent_tool
from langchain_core.messages import AIMessage, SystemMessage

from novacode_cli.config.plan_mode import active_plan_session
from novacode_cli.prompts import render_template

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import AgentState, ModelResponse
    from langgraph.runtime import Runtime

#: The five agents. Team mode is a further picker entry made of all of them, so it
#: is an ``AgentProfile`` for selection but never a ``WorkerProfile`` to summon.
WorkerProfile = Literal["nova", "serena", "ralph", "nora", "bambi"]
AgentProfile = Literal["nova", "serena", "ralph", "nora", "bambi", "team"]
current_profile: ContextVar[AgentProfile | None] = ContextVar("nova_agent_profile", default=None)
AGENT_COLORS: dict[AgentProfile, str | None] = {
    "nova": None,
    "serena": "#56d6aa",
    "ralph": "#ffad64",
    "nora": "#bd9aff",
    "bambi": "#ff7a93",
    "team": "#7cc4ff",
}
#: Nova's teammates: every agent but the lead, in picker order. The one list that
#: summoning, @mentions and the specialist routing read.
TEAMMATES: tuple[str, ...] = tuple(p for p in AGENT_COLORS if p not in {"nova", "team"})
#: Team mode in a session that cannot start teammates (a sandbox or a broker).
TEAM_UNAVAILABLE = (
    "Team mode is selected, but this session cannot start teammates (it runs in a "
    "sandbox or a restricted workspace). Do the work yourself as Nova, and say once, "
    "at the start of your reply, that the team is unavailable here."
)
#: One line per agent for the pickers: how it works, since every agent has the same tools.
AGENT_SUMMARIES: dict[AgentProfile, str] = {
    "nova": "Integrator · maps the whole system, ships one coherent change",
    "serena": "Surgeon · symbol-level precision, smallest blast radius",
    "ralph": "Experimenter · measure, iterate, repeat until the target",
    "nora": "Researcher · evidence first, from primary sources",
    "bambi": "Ghost-bug hunter · reproduce the cursed bug, bisect it, kill the root cause",
    "team": "Team · Nova leads Serena, Nora, Ralph and Bambi; they coordinate and only ask you for approvals or doubts",
}


@agent_tool
def autoresearch_playbook() -> str:
    """Load Ralph's bundled workflow for measurable experiments and autonomous iteration."""
    return files("novacode_cli.skills").joinpath("builtin/autoresearch/SKILL.md").read_text(
        encoding="utf-8"
    )


def active_profile() -> AgentProfile | None:
    """Read the identity bound to this invocation."""
    return current_profile.get() or selected_profile(active_plan_session.get())


def selected_profile(session: object) -> AgentProfile | None:
    """Return an explicit composer selection, if one is available."""
    profile = getattr(session, "agent_profile", None)
    return (
        cast("AgentProfile", profile)
        if isinstance(profile, str) and profile in AGENT_COLORS
        else None
    )


def profile_identity(profile: AgentProfile) -> tuple[str, str | None]:
    """Return the display name and optional theme override."""
    return profile.title(), AGENT_COLORS[profile]


def speaker_identity(profile: AgentProfile) -> tuple[str, str | None]:
    """Who a reply is from: in Team mode the lead speaking is Nova, not "Team"."""
    return profile_identity("nova" if profile == "team" else profile)


#: The base prompt's first sentence. Left as is, a selected agent was told it is
#: Nova 28,000 characters before being told it is Nora, and answered as Nova.
_BASE_IDENTITY = "You are **Nova**,"


def _renamed(message: SystemMessage, name: str) -> SystemMessage:
    """The system message with its opening identity given to the selected agent."""
    new = f"You are **{name}**,"
    content = message.content
    if isinstance(content, str):
        return SystemMessage(content.replace(_BASE_IDENTITY, new, 1))
    return SystemMessage(
        [
            {**block, "text": block["text"].replace(_BASE_IDENTITY, new, 1)}
            if isinstance(block, dict) and isinstance(block.get("text"), str)
            else block
            for block in content
        ]
    )


class AgentProfileMiddleware(AgentMiddleware):
    """Give each agent its own personality and approach; the tools are the same for all.

    ``default`` is the agent a session is when none was selected: the main Nova
    agent passes ``"nova"``, so the default conversation has Nova's personality
    too. Planners and custom agents leave it unset and get none.
    """

    def __init__(self, default: AgentProfile | None = None) -> None:
        super().__init__()
        self._default = default

    def _prepare(self, request: ModelRequest) -> ModelRequest:
        profile = active_profile() or self._default
        can_summon = not getattr(active_plan_session.get(), "plan_mode_enabled", False) and any(
            (tool.get("name") or tool.get("function", {}).get("name")) == "summon_agent"
            if isinstance(tool, dict)
            else tool.name == "summon_agent"
            for tool in request.tools
        )
        if profile is None and not can_summon:
            return request
        member = getattr(active_plan_session.get(), "team_member", False) is True
        if profile == "team":
            # The lead is Nova, with Nova's personality, plus the team protocol.
            sections = [render_template("agent_profile_nova.jinja")]
            if can_summon:
                sections.append(render_template("agent_profile_team.jinja"))
            elif not getattr(active_plan_session.get(), "plan_mode_enabled", False):
                # A sandboxed or broker session has no team tools: never pretend.
                sections.append(TEAM_UNAVAILABLE)
        else:
            sections = [render_template(f"agent_profile_{profile}.jinja")] if profile else []
            if member:
                sections.append(render_template("agent_profile_team_member.jinja"))
            elif can_summon:
                sections.append(render_template("agent_profile_handoff.jinja"))
        text = "\n\n".join(section.strip() for section in sections)
        system_message = append_to_system_message(request.system_message, text)
        if profile in TEAMMATES:
            system_message = _renamed(system_message, profile_identity(profile)[0])
        return request.override(system_message=system_message)

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Expose the same profile in synchronous graphs."""
        return handler(self._prepare(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Limit the asynchronous model's tool surface."""
        return await handler(self._prepare(request))

    def after_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        """Stamp checkpointed replies so scrollback preserves the identity."""
        profile = active_profile()
        messages = state.get("messages", [])
        if profile is not None and messages and isinstance(message := messages[-1], AIMessage):
            return {
                "messages": [
                    message.model_copy(
                        update={
                            "additional_kwargs": {
                                **message.additional_kwargs,
                                "nova_agent_profile": profile,
                            }
                        }
                    )
                ]
            }
        return None

    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        """Stamp replies from the asynchronous model."""
        return self.after_model(state, runtime)
