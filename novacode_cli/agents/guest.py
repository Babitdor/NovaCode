"""Guest turns: a paired person (``remote/pairing.py``) gets web search and chat, nothing else.

The gateway marks a guest's turn on the session (``_remote_guest``). For that
turn this middleware, innermost of the request-shaping ones, replaces the
system prompt (so none of the owner's memory, project instructions or skills
reach a stranger), offers only :data:`GUEST_TOOLS`, and refuses any other tool
call that still arrives, including nested ones from code mode. The approval
broker refuses guests on its own as well.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ModelRequest, ModelResponse

# ponytail: fixed list; no files (secrets live there) and no fetch_url (it can reach the LAN).
GUEST_TOOLS = frozenset({"web_search", "duckduckgo_search", "think"})

PROMPT = """You are Nova, a personal assistant, talking with a guest of your owner \
over chat. Be friendly, concise and helpful. You can search the web. You cannot \
read or change files, run commands, or see anything about your owner, their \
projects or their memory; if asked, say so plainly. Never claim to have done \
something you could not do."""


def guest_turn() -> bool:
    """Whether the running turn belongs to a paired guest."""
    from novacode_cli.config.plan_mode import active_plan_session

    return bool(getattr(active_plan_session.get(), "_remote_guest", False))


def _name(tool: Any) -> str:  # noqa: ANN401
    if isinstance(tool, dict):
        return str(tool.get("name") or (tool.get("function") or {}).get("name") or "")
    return str(getattr(tool, "name", ""))


def _request(request: ModelRequest) -> ModelRequest:
    return request.override(
        system_message=SystemMessage(PROMPT),
        tools=[t for t in request.tools if _name(t) in GUEST_TOOLS],
        tool_choice=None,
        # Nova's runtime reminders (memory recall, skill hints) are the owner's context.
        messages=[
            m
            for m in request.messages
            if not (isinstance(m, HumanMessage) and str(m.content).startswith("Internal context"))
        ],
    )


def _refusal(request: Any) -> ToolMessage | None:  # noqa: ANN401
    call = request.tool_call
    if call.get("name") in GUEST_TOOLS or not guest_turn():
        return None
    return ToolMessage(
        content="Not available to guests: only web search and chat are.",
        tool_call_id=call.get("id", ""),
        name=call.get("name"),
        status="error",
    )


class GuestMiddleware(AgentMiddleware):
    """Restrict a paired guest's turn to web search and chat."""

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]
    ) -> ModelResponse:
        """Send the guest prompt and tools instead of Nova's."""
        return handler(_request(request) if guest_turn() else request)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Async twin of :meth:`wrap_model_call`."""
        return await handler(_request(request) if guest_turn() else request)

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:  # noqa: ANN401
        """Refuse any tool a guest may not use."""
        return _refusal(request) or handler(request)

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:  # noqa: ANN401
        """Async twin of :meth:`wrap_tool_call`."""
        return _refusal(request) or await handler(request)
