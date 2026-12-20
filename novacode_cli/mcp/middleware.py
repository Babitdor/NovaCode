"""Middleware for integrating MCP servers with the agent.

This middleware loads MCP server configurations, discovers their tools,
and makes them available to the agent as callable functions.

Uses langchain-mcp-adapters for robust MCP client management with
persistent connections for stateful MCP servers.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    ModelResponse,
)
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from mcp import StdioServerParameters
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client
from mcp.types import Tool as MCPTool

from novacode_cli.mcp.client import MultiServerMCPClient
from novacode_cli.mcp.config import MCPConfig
from novacode_cli.mcp.presets import MCP_PRESETS, STARTUP_MCP_SERVERS
from novacode_cli.prompts import render_template

logger = logging.getLogger(__name__)
_DISCOVERY_TIMEOUT = 90.0

_MCP_LOG_DIR = Path.home() / ".nova" / "logs" / "mcp"


def _server_stderr_log(server: str):
    """An append-mode file for one MCP server's stderr.

    The MCP SDK defaults a stdio server's stderr to ``sys.stderr``, so any
    drifted entry (a version pin, custom env, extra flags) writes its logs
    straight over the TUI. They belong in a file: still readable after the
    fact, never on screen.
    """
    _MCP_LOG_DIR.mkdir(parents=True, exist_ok=True)
    return open(_MCP_LOG_DIR / f"{server}.log", "a", encoding="utf-8")


def _expand_connection_env(env: dict[str, str] | None) -> dict[str, str] | None:
    """Expand ``${VAR}`` references the way langchain-mcp-adapters does."""
    if env is None:
        return None
    try:
        from langchain_mcp_adapters.sessions import _expand_env_vars

        return {key: _expand_env_vars(value) for key, value in env.items()}
    except ImportError:  # pragma: no cover - older adapters
        return dict(env)


class _PersistentSessionPool:
    """One long-lived MCP session per stdio server, shared by every tool call.

    Without this, tools are built with ``session=None`` and
    ``langchain_mcp_adapters`` opens a *fresh* session per call — for a stdio
    server that means spawning the server process again and throwing away
    everything the last call did. Stateful servers are then broken in a way
    that looks intermittent: one-shot calls work, sequences never do.
    Measured against Playwright MCP: ``browser_navigate`` reached
    example.com, and the very next ``browser_snapshot`` reported
    ``about:blank`` because it was talking to a different browser.

    A session is owned by its own background task rather than by whichever
    tool call happened to open it. The stdio transport is an anyio task group
    holding the child's pipes: if it were entered inside a tool call, those
    pipes would close the moment that call returned, which is the very bug
    this exists to fix.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, ClientSession] = {}
        self._owners: dict[str, asyncio.Task] = {}
        self._closers: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def _lock_for(self, server: str) -> asyncio.Lock:
        lock = self._locks.get(server)
        if lock is None:
            lock = self._locks[server] = asyncio.Lock()
        return lock

    async def _own(
        self,
        server: str,
        connection: dict[str, Any],
        ready: asyncio.Future,
        closing: asyncio.Event,
    ) -> None:
        """Hold one session open until asked to close. Runs as its own task."""
        from langchain_mcp_adapters.sessions import create_session

        try:
            async with contextlib.AsyncExitStack() as stack:
                preset = MCP_PRESETS[server]["config"] if server in STARTUP_MCP_SERVERS else {}
                if (
                    preset
                    and not connection.get("env")
                    and all(connection.get(key) == preset[key] for key in ("command", "args", "transport"))
                ):
                    # Child stderr must not draw over either TUI during background startup.
                    errlog = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
                    params = StdioServerParameters(
                        command=connection["command"], args=connection["args"]
                    )
                    streams = await stack.enter_async_context(stdio_client(params, errlog=errlog))
                    session = await stack.enter_async_context(ClientSession(*streams))
                elif connection.get("transport", "stdio") == "stdio" and connection.get("command"):
                    # Any other stdio server leaks its stderr to the terminal: the
                    # SDK's default errlog is sys.stderr, so a drifted entry (a
                    # version pin, custom env, extra flags) prints Serena's INFO
                    # logs and friends straight over the TUI. Capture it per
                    # server instead — still readable, never on screen.
                    errlog = stack.enter_context(_server_stderr_log(server))
                    params = StdioServerParameters(
                        command=connection["command"],
                        args=connection.get("args") or [],
                        env=_expand_connection_env(connection.get("env")),
                        cwd=connection.get("cwd"),
                        encoding=connection.get("encoding", "utf-8"),
                        encoding_error_handler=connection.get(
                            "encoding_error_handler", "strict"
                        ),
                    )
                    streams = await stack.enter_async_context(stdio_client(params, errlog=errlog))
                    session = await stack.enter_async_context(ClientSession(*streams))
                else:
                    session = await stack.enter_async_context(create_session(connection))
                await session.initialize()
                if not ready.done():
                    ready.set_result(session)
                await closing.wait()
        # BaseException, not Exception: a failing stdio spawn surfaces as an
        # anyio BaseExceptionGroup, and the waiter must hear about it rather
        # than block until timeout. Always re-raised.
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(
                    exc if isinstance(exc, Exception) else RuntimeError(str(exc))
                )
            raise
        finally:
            self._sessions.pop(server, None)

    async def get(self, server: str, connection: dict[str, Any]) -> ClientSession:
        """Return the live session for *server*, starting one if needed."""
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            # A different event loop (a fresh TUI run, a test). Sessions are
            # bound to the loop that created them, so start over.
            await self.aclose(_from_dead_loop=True)
        self._loop = loop

        async with self._lock_for(server):
            session = self._sessions.get(server)
            owner = self._owners.get(server)
            if session is not None and owner is not None and not owner.done():
                return session
            # Dead or missing — drop the remains and start a fresh one.
            await self._stop(server)

            ready: asyncio.Future = loop.create_future()
            closing = asyncio.Event()
            task = loop.create_task(self._own(server, connection, ready, closing))
            self._owners[server] = task
            self._closers[server] = closing
            try:
                session = await ready
            except BaseException:
                await self._stop(server)
                raise
            self._sessions[server] = session
            return session

    def interrupt(self, server: str, session: ClientSession) -> None:
        """Retire this transport so its owner can stop the server's process tree."""
        if self._sessions.get(server) is session:
            self._sessions.pop(server)
            self._closers[server].set()

    async def _stop(self, server: str) -> None:
        """Wait for transport cleanup before a replacement session can start."""
        task = self._owners.get(server)
        if task is None:
            return
        closing = self._closers[server]
        if self._sessions.pop(server, None) is not None:
            closing.set()
        elif not closing.is_set() and not task.done():
            task.cancel()  # Initialization has not reached the shutdown signal.
        # Cancelling the owner during stdio shutdown skips the SDK's process-tree cleanup.
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        self._owners.pop(server)
        self._closers.pop(server)

    async def drop(self, server: str, *, session: ClientSession | None = None) -> None:
        """Discard a session so the next call reconnects.

        Called when a tool errors: the failure may have been the transport
        dying, and a cached dead session would fail every later call too.
        """
        async with self._lock_for(server):
            if session is None or self._sessions.get(server) is session:
                await self._stop(server)

    async def aclose(self, *, _from_dead_loop: bool = False) -> None:
        """Close every session (process shutdown, or a new event loop)."""
        for server in list(self._owners):
            if _from_dead_loop:
                # The owning loop is gone; awaiting its tasks would hang.
                self._sessions.pop(server, None)
                self._closers.pop(server, None)
                self._owners.pop(server, None)
            else:
                await self.drop(server)
        self._locks.clear()


class _SessionProxy:
    """What the adapter is handed instead of ``None``.

    ``convert_mcp_tool_to_langchain_tool`` only ever calls ``call_tool`` on the
    session it is given, so resolving the real one here defers connection to
    the first actual use — on the loop that will use it — rather than at
    discovery time.
    """

    def __init__(
        self, pool: _PersistentSessionPool, server: str, connection: dict[str, Any]
    ) -> None:
        self._pool = pool
        self._server = server
        self._connection = connection

    async def call_tool(self, name: str, arguments: Any, **kwargs: Any) -> Any:
        session = await self._pool.get(self._server, self._connection)
        try:
            return await session.call_tool(name, arguments, **kwargs)
        except asyncio.CancelledError:
            self._pool.interrupt(self._server, session)
            raise
        except BaseException:
            # The transport may have died with it; force a reconnect next time
            # rather than pinning every later call to a corpse.
            await self._pool.drop(self._server, session=session)
            raise


#: Cap on the structured-result text folded into a tool result.
_STRUCTURED_MAX_CHARS = 12_000


def _compact(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _render_structured(structured: Any, text: str) -> str:
    """``structuredContent`` as compact text, minus what ``text`` already says.

    MCP servers may put their machine-readable result ONLY in
    ``structuredContent``, which langchain-mcp-adapters files as an artifact the
    model never sees. cua-driver does exactly that with the element tokens and
    ``snapshot_id`` its ``click`` requires: the model saw an indexed tree,
    could not click by element ("bare element_index is not accepted"), and fell
    back to guessing pixel coordinates from a screenshot caption.
    """
    if not isinstance(structured, dict):
        return _compact(structured)[:_STRUCTURED_MAX_CHARS]
    lines: list[str] = []
    for key, value in structured.items():
        if key.startswith("_") or value in (None, "", [], {}):
            continue  # private / deprecated fields, empties
        if isinstance(value, str) and value.strip() and value.strip() in text:
            continue  # already in the text part (e.g. tree_markdown)
        if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            lines.append(f"{key}:")
            lines += [
                "- " + " ".join(f"{k}={_compact(v)}" for k, v in item.items()) for item in value
            ]
        else:
            lines.append(f"{key}: {_compact(value)}")
    out = "\n".join(lines)
    if len(out) > _STRUCTURED_MAX_CHARS:
        out = out[:_STRUCTURED_MAX_CHARS] + "\n… (structured result truncated)"
    return out


def _with_structured(result: Any) -> Any:
    """Append an MCP result's structured part to the content the model sees."""
    if not (isinstance(result, tuple) and len(result) == 2):
        return result
    content, artifact = result
    structured = (artifact or {}).get("structured_content") if isinstance(artifact, dict) else None
    if structured is None:
        return result
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in content
        )
    else:
        return result
    extra = _render_structured(structured, text)
    if not extra:
        return result
    block = f"structured result:\n{extra}"
    if isinstance(content, str):
        return (f"{content}\n\n{block}" if content.strip() else block), artifact
    return [*content, {"type": "text", "text": block}], artifact



def _wrap_tool_error_handling(tool: BaseTool) -> BaseTool:
    """Make an MCP tool failure non-fatal to the agent run.

    MCP servers run over anyio task groups, so a tool-side failure (a
    server-side ``ERR_CONNECTION_REFUSED`` from playwright, a crashed server,
    a timeout) can surface as an exception — sometimes a
    ``BaseExceptionGroup`` — that escapes LangGraph's ToolNode error handling
    (which only catches ``Exception``) and aborts the entire turn.

    Wrapping the tool's coroutine/func to catch ``BaseException`` and return a
    readable error string means the model just sees the failure as the tool's
    result and can recover (retry, start the server, or report) instead of the
    run dying. Cancellation and process exits propagate to the caller.
    """

    # MCP tools are loaded with response_format="content_and_artifact", so they
    # must return a (content, artifact) two-tuple — returning a bare string for
    # those raises "a two-tuple ... is expected". Match the tool's declared
    # format so the error result is well-formed either way.
    response_format = getattr(tool, "response_format", "content")

    def _error_result(exc: BaseException) -> Any:
        # Plain ASCII (no emoji) so the result can't trip a cp1252 console.
        msg = f"[MCP error] tool '{tool.name}' failed: {exc}"
        if response_format == "content_and_artifact":
            return (msg, None)
        return msg

    orig_coroutine = getattr(tool, "coroutine", None)
    if orig_coroutine is not None:

        async def _safe_coroutine(*args: Any, **kwargs: Any) -> Any:
            try:
                return _with_structured(await orig_coroutine(*args, **kwargs))
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:  # noqa: BLE001
                logger.warning("MCP tool '%s' failed: %s", tool.name, exc)
                return _error_result(exc)

        try:
            tool.coroutine = _safe_coroutine
        except Exception:  # noqa: BLE001
            pass

    orig_func = getattr(tool, "func", None)
    if orig_func is not None:

        def _safe_func(*args: Any, **kwargs: Any) -> Any:
            try:
                return _with_structured(orig_func(*args, **kwargs))
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:  # noqa: BLE001
                logger.warning("MCP tool '%s' failed: %s", tool.name, exc)
                return _error_result(exc)

        try:
            tool.func = _safe_func
        except Exception:  # noqa: BLE001
            pass

    return tool


# ── MCP tool-schema disk cache ───────────────────────────────────────────────
# Discovering tools live means cold-spawning every stdio server (npx/uvx) just
# to list its tools — ~5-11s of agent-build time on every boot. Tool schemas
# almost never change, and the converted tools open a FRESH session per call
# anyway (stateless pattern), so a tool rebuilt from a cached schema behaves
# identically at call time. Boot therefore serves schemas from this cache and
# refreshes it in a background thread, so drift is at most one boot stale.
# Entries are keyed by server name and invalidated by a connection-config hash.
_SCHEMA_CACHE_PATH = Path.home() / ".nova" / "mcp_tools_cache.json"

# Only refresh entries older than this. Refreshing on every boot would spawn
# every cached stdio server in the background each session — wasted CPU/RAM
# and their startup logs would spew mid-session. Daily is plenty for schemas.
_SCHEMA_REFRESH_TTL_SECONDS = 24 * 3600.0


def _connection_fingerprint(connection: dict[str, Any]) -> str:
    """Hash of a server's connection config — cache invalidation key."""
    return hashlib.sha256(
        json.dumps(connection, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _load_schema_cache() -> dict[str, Any]:
    try:
        return json.loads(_SCHEMA_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing/corrupt cache just means live discovery
        return {}


def _save_schema_cache(entries: dict[str, Any]) -> None:
    try:
        _SCHEMA_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SCHEMA_CACHE_PATH.write_text(json.dumps(entries), encoding="utf-8")
    except Exception:  # noqa: BLE001 - cache write failure must never break discovery
        logger.debug("Could not write MCP schema cache", exc_info=True)


async def _fetch_raw_tools(connection: dict[str, Any]) -> list[MCPTool]:
    """Connect to one server and list its raw MCP tool schemas."""
    from langchain_mcp_adapters.sessions import create_session
    from langchain_mcp_adapters.tools import _list_all_tools

    async with create_session(connection) as session:  # type: ignore[arg-type]
        await session.initialize()
        return await _list_all_tools(session)


async def list_server_tools(name: str, config: Any) -> list[tuple[str, str, int]]:  # noqa: ANN401
    """Every tool a server offers as ``(name, description, schema chars)``.

    From the schema cache, which keeps the full unfiltered list, so the ``/mcp``
    tool picker opens without connecting; a server never discovered is asked
    live. ``config`` is the server's :class:`MCPServerConfig`.
    """
    entry = _load_schema_cache().get(name)
    raw = entry.get("tools") if isinstance(entry, dict) else None
    if not raw:
        from novacode_cli.mcp.client import build_mcp_server_config

        fetched = await _fetch_raw_tools(dict(build_mcp_server_config(config)))
        raw = [t.model_dump(mode="json") for t in fetched]
    return [(t["name"], t.get("description") or "", len(json.dumps(t))) for t in raw]


class MCPState(AgentState):
    """State for the MCP middleware."""

    mcp_tools: NotRequired[list[dict[str, Any]]]  # type: ignore[misc]
    """List of MCP tools metadata (name, description, server)."""


class MCPStateUpdate(TypedDict):
    """State update for the MCP middleware."""

    mcp_tools: list[dict[str, Any]]
    """List of MCP tools metadata."""


# MCP system prompt loaded from: NovaCode_cli/prompts/mcp.jinja


class MCPMiddleware(AgentMiddleware):
    """Middleware for integrating MCP servers with the agent.

    This middleware:
    - Loads MCP server configurations from ~/.nova/mcp.json
    - Discovers tools from configured MCP servers using langchain-mcp-adapters
    - Maintains persistent sessions for stateful MCP servers
    - Registers MCP tools with the agent

    Args:
        config_path: Optional path to mcp.json config file
    """

    state_schema = MCPState

    def _generic_error(self, request, exc):
        """Keep routing/selection failures attached to the original tool call."""
        from langchain_core.messages import ToolMessage

        return ToolMessage(
            content=f"MCPTool failed: {exc}", name="MCPTool",
            tool_call_id=request.tool_call["id"], status="error",
        )

    def _resolve(self, request):
        """``(request, refusal)`` for a call by name, asking first for a late tool.

        Approvals are configured per name when the graph is built, so a tool whose
        server connected later has none. ToolNode does not know it either (``tool``
        is None), which is how it is recognised; Code Mode sets ``tool`` itself
        after its own approval.
        """
        call = request.tool_call
        target = next((t for t in self.tools if t.name == call["name"]), None)
        if target is None:
            return request, None
        if request.tool is None:
            from langchain_core.messages import ToolMessage
            from langgraph.types import interrupt

            from novacode_cli.hitl.interrupts import _format_interrupt_description

            action = {
                "name": call["name"],
                "args": call["args"],
                "description": _format_interrupt_description(call, request.state, request.runtime),
            }
            review = {"action_name": call["name"], "allowed_decisions": ["approve", "reject"]}
            answer = interrupt({"action_requests": [action], "review_configs": [review]})
            decision = answer["decisions"][0]
            if decision["type"] != "approve":
                reason = decision.get("message") or (
                    f"User rejected the tool call for `{call['name']}`. The tool was not "
                    "executed. Do not retry it unless the user explicitly requests it."
                )
                return request, ToolMessage(
                    content=reason, name=call["name"], tool_call_id=call["id"], status="error"
                )
        return request.override(tool=target), None

    def wrap_tool_call(self, request, handler):
        """Route generic execution through downstream middleware, synchronously."""
        if request.tool_call["name"] == "MCPTool" and not self._tools_discovered:
            self._discover_tools_sync()
        if (
            request.tool_call["name"] != "MCPTool"
            or (request.tool_call.get("args") or {}).get("action") != "call"
        ):
            request, refusal = self._resolve(request)
            return refusal or handler(request)
        from novacode_cli.mcp.generic import bounded_result, routed_request

        try:
            routed, params = routed_request(self, request)
        except (ValueError, TypeError) as exc:
            return self._generic_error(request, exc)
        result = handler(routed)
        try:
            return bounded_result(result, params)
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            return self._generic_error(request, f"Result selection failed: {exc}")

    async def awrap_tool_call(self, request, handler):
        """Route generic execution through downstream middleware, asynchronously."""
        if request.tool_call["name"] == "MCPTool":
            await asyncio.shield(self.start_background_discovery())
        if (
            request.tool_call["name"] != "MCPTool"
            or (request.tool_call.get("args") or {}).get("action") != "call"
        ):
            request, refusal = self._resolve(request)
            return refusal or await handler(request)
        from novacode_cli.mcp.generic import bounded_result, routed_request

        try:
            routed, params = routed_request(self, request)
        except (ValueError, TypeError) as exc:
            return self._generic_error(request, exc)
        result = await handler(routed)
        try:
            return bounded_result(result, params)
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            return self._generic_error(request, f"Result selection failed: {exc}")

    def __init__(self, config_path: Path | None = None) -> None:
        """Initialize the MCP middleware.

        Uses lazy discovery - tools are discovered on first use instead of at init time.
        This significantly speeds up agent startup by deferring MCP server connections.

        Args:
            config_path: Optional path to mcp.json config file.
                       Defaults to ~/.nova/mcp.json
        """
        self.mcp_config = MCPConfig(config_path)
        self._client: MultiServerMCPClient | None = None
        self._tools_cache: list[dict[str, Any]] = []
        self.tools: list[BaseTool] = []
        # One reused session per stdio server. Stateful servers (a browser, an
        # indexed project) are unusable without this — see
        # _PersistentSessionPool.
        self._session_pool = _PersistentSessionPool()

        # Lazy discovery - tools are discovered on first use
        self._tools_discovered = False
        self._discovery_lock = asyncio.Lock()
        self._discovery_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self.server_status: dict[str, str] = {}
        self.connection_errors: dict[str, str] = {}
        self._retry_locks: dict[str, asyncio.Lock] = {}
        # Cache for rendered MCP section to avoid re-rendering on every request
        self._mcp_section_cache: str | None = None
        self._mcp_section_cache_time: float = 0
        self._mcp_section_code_mode: bool | None = None
        self._mcp_section_cache_ttl: float = 30.0  # 30 seconds TTL

    def prepare_cached_tools(self) -> None:
        """Load matching schemas without starting processes or making requests."""
        if self._tools_discovered or self.server_status:
            return
        from novacode_cli.mcp.client import build_mcp_config_dict

        cache = _load_schema_cache()
        if not isinstance(cache, dict):
            cache = {}
        try:
            connections = build_mcp_config_dict(self.mcp_config)
        except Exception as exc:
            self.connection_errors["setup"] = type(exc).__name__
            return
        for name, conn in connections.items():
            self.server_status[name] = "pending"
            entry = cache.get(name, {})
            if not isinstance(entry, dict):
                continue
            if entry.get("fingerprint") == _connection_fingerprint(conn):
                try:
                    raw = [MCPTool.model_validate(t) for t in entry["tools"]]
                    self.tools.extend(self._convert_raw_tools(name, conn, raw))
                    self.server_status[name] = "cached"
                except Exception:  # Malformed cached schemas must not prevent launch.
                    pass

    def start_background_discovery(self) -> asyncio.Task:
        """Share one discovery task across startup, the agent and /mcp."""
        if self._discovery_task is None:
            self._discovery_task = asyncio.create_task(self._ensure_tools_discovered())
        return self._discovery_task

    async def _discover_server(
        self, name: str, connection: dict[str, Any], *, keep_session: bool
    ) -> list[MCPTool]:
        if not keep_session or name not in STARTUP_MCP_SERVERS or connection.get("transport") != "stdio":
            return await _fetch_raw_tools(connection)
        from langchain_mcp_adapters.tools import _list_all_tools

        session = await self._session_pool.get(name, connection)
        try:
            return await _list_all_tools(session)
        except BaseException:
            await self._session_pool.drop(name)
            raise

    async def retry_server(self, name: str) -> bool:
        """Reconnect one server, bypassing cached schemas; keep peers untouched."""
        from novacode_cli.mcp.client import build_mcp_config_dict

        await asyncio.shield(self.start_background_discovery())
        async with self._retry_locks.setdefault(name, asyncio.Lock()):
            connection = build_mcp_config_dict(self.mcp_config).get(name)
            if connection is None:
                return False
            self.server_status[name] = "connecting"
            try:
                await self._session_pool.drop(name)
                async with asyncio.timeout(_DISCOVERY_TIMEOUT):
                    raw = await self._discover_server(name, connection, keep_session=True)
                self._tools_cache[:] = [t for t in self._tools_cache if t["server"] != name]
                tools = self._convert_raw_tools(name, connection, raw)
                self.tools[:] = [t for t in self.tools if (t.metadata or {}).get("nova_mcp_server") != name]
                self.tools.extend(tools)
                cache = _load_schema_cache()
                cache[name] = {"fingerprint": _connection_fingerprint(connection),
                               "tools": [t.model_dump(mode="json") for t in raw], "ts": time.time()}
                _save_schema_cache(cache)
                self.connection_errors.pop(name, None)
                self.server_status[name] = "ready"
                self._mcp_section_cache = None
                return True
            except Exception as exc:
                self.connection_errors[name] = type(exc).__name__
                self.server_status[name] = "failed"
                return False

    async def aclose(self) -> None:
        """Cancel discovery before closing persistent server sessions."""
        for task in (self._discovery_task, self._refresh_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self._session_pool.aclose()

    async def _ensure_tools_discovered(self) -> None:
        """Ensure tools are discovered before first use.

        This lazy discovery pattern defers MCP server connections until
        the first tool call, significantly speeding up agent startup.
        """
        if self._tools_discovered:
            return

        async with self._discovery_lock:
            if self._tools_discovered:
                return
            try:
                await self._discover_tools_async(keep_startup_sessions=True)
            except Exception as exc:
                self.connection_errors["setup"] = type(exc).__name__
            self._tools_discovered = True

    def _discover_tools_sync(self) -> None:
        """Discover tools synchronously by running async discovery in a dedicated thread.

        Uses ``concurrent.futures.ThreadPoolExecutor`` to run ``asyncio.run()`` in a
        *separate* thread with its own event loop, avoiding the need for
        ``nest_asyncio`` and preventing blocking the main event loop.

        This is safe to call from:
        - A sync CLI command handler (no running loop)
        - A Textual worker thread (``@work(thread=True)``)
        - Any context where a loop *is* running (the dedicated thread handles it)
        """
        servers = self.mcp_config.list_servers()

        if not servers:
            return

        import concurrent.futures

        async def discover() -> None:
            async with asyncio.timeout(_DISCOVERY_TIMEOUT):
                await self._discover_tools_async()

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(asyncio.run, discover())
            future.result(timeout=_DISCOVERY_TIMEOUT)
        finally:
            # The async deadline cancels discovery; never wait here for slow cleanup.
            pool.shutdown(wait=False, cancel_futures=True)

    def _convert_raw_tools(
        self,
        server_name: str,
        connection: dict[str, Any],
        raw_tools: list[MCPTool],
    ) -> list[BaseTool]:
        """Convert raw MCP tool schemas to wrapped LangChain tools + metadata.

        No connection is made here — the converted tools open a fresh session
        per invocation from ``connection`` (stateless pattern). Tool names are
        prefixed with the server name (e.g. ``serena_read_file``) so MCP tools
        never collide with the agent's built-in tools.
        """
        from fnmatch import fnmatchcase

        from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool

        # The server's `tools` allowlist, applied here so cached and live
        # discovery agree and a filtered tool is never registered at all.
        server_config = self.mcp_config.get_server(server_name)
        allowed = server_config.tools if server_config is not None else None
        builtin_browser_use = (
            server_name == "browser-use"
            and server_config is not None
            and not server_config.disabled
            and all(
                getattr(server_config, key) == value
                for key, value in MCP_PRESETS["browser-use"]["config"].items()
            )
            and not server_config.env
        )
        if allowed is not None:
            raw_tools = [t for t in raw_tools if any(fnmatchcase(t.name, p) for p in allowed)]

        # stdio servers get ONE session reused across calls. They are the ones
        # that hold state (a browser, an indexed project) and the ones where a
        # per-call session also means respawning the whole server process.
        # Remote transports reconnect cheaply and are left on the original
        # stateless path, so this change cannot regress them.
        session: Any = None
        if str(connection.get("transport", "stdio")) == "stdio":
            session = _SessionProxy(self._session_pool, server_name, connection)

        server_tools = [
            # Make tool failures non-fatal: an MCP/anyio error (e.g. a
            # playwright ERR_CONNECTION_REFUSED) can surface as a
            # BaseExceptionGroup that escapes LangGraph's ToolNode error
            # handling and aborts the whole turn. Wrapping each tool so it
            # returns the error as a string lets the model recover instead.
            _wrap_tool_error_handling(
                convert_mcp_tool_to_langchain_tool(
                    session,
                    raw,
                    connection=connection,  # type: ignore[arg-type]
                    server_name=server_name,
                    tool_name_prefix=True,
                )
            )
            for raw in raw_tools
        ]

        # /context and the request snapshot count MCP schemas by this tag.
        for tool, raw in zip(server_tools, raw_tools, strict=True):
            tool.metadata = {
                **(tool.metadata or {}), "nova_mcp_server": server_name,
                "nova_mcp_tool": raw.name,
                "nova_mcp_output_schema": raw.outputSchema,
                "nova_builtin_browser_use": builtin_browser_use,
            }

        # Build metadata cache with correct server attribution
        for tool, raw_tool in zip(server_tools, raw_tools, strict=True):
            input_schema = {}
            if hasattr(tool, "args_schema") and tool.args_schema:
                try:
                    schema: Any = tool.args_schema
                    if hasattr(schema, "model_json_schema"):
                        schema = schema.model_json_schema()
                    if isinstance(schema, dict):
                        input_schema = schema.get("properties", {})
                except Exception:
                    pass

            self._tools_cache.append(
                {
                    "name": tool.name,
                    "description": tool.description or "",
                    "server": server_name,
                    "skill_alias": raw_tool.name,
                    "input_schema": input_schema,
                }
            )

        return server_tools

    async def _discover_tools_async(self, *, keep_startup_sessions: bool = False) -> None:
        """Async implementation of tool discovery.

        Servers whose tool schemas are in the disk cache (and whose connection
        config hasn't changed) are rebuilt without connecting. The startup
        servers and cache misses connect immediately in parallel. Stale
        cache entries refresh in the background.
        """
        from novacode_cli.mcp.client import build_mcp_config_dict

        # Config validation scans plugins and PATH; keep filesystem work off the UI loop.
        config_dict = await asyncio.to_thread(build_mcp_config_dict, self.mcp_config)

        if not config_dict:
            self._tools_discovered = True
            return

        # Create the combined client
        self._client = MultiServerMCPClient(config_dict)

        # Reset the metadata cache so a re-run cannot accumulate duplicates.
        self._tools_cache.clear()

        # Split servers into schema-cache hits (rebuilt instantly, no network)
        # and misses (live discovery).
        schema_cache = _load_schema_cache()
        if not isinstance(schema_cache, dict):
            schema_cache = {}
        cached_raw: dict[str, list[MCPTool]] = {}
        to_discover: dict[str, dict[str, Any]] = {}
        for name, conn in config_dict.items():
            entry = schema_cache.get(name)
            if (
                name not in STARTUP_MCP_SERVERS
                and isinstance(entry, dict)
                and entry.get("fingerprint") == _connection_fingerprint(conn)
            ):
                try:
                    cached_raw[name] = [MCPTool.model_validate(t) for t in entry["tools"]]
                    continue
                except Exception:  # noqa: BLE001 - malformed entry → live discovery
                    pass
            to_discover[name] = conn

        self.tools.clear()
        for name, raw in cached_raw.items():
            self.tools.extend(self._convert_raw_tools(name, config_dict[name], raw))
            self.server_status[name] = "cached"

        if to_discover:
            # Cap concurrent discovery to avoid overwhelming the host
            _discovery_semaphore = asyncio.Semaphore(3)

            async def _discover_one(
                server_name: str, connection: dict[str, Any]
            ) -> tuple[str, list[MCPTool] | None]:
                """Fetch raw tool schemas for a single MCP server."""
                async with _discovery_semaphore:
                    self.server_status[server_name] = "connecting"
                    try:
                        async with asyncio.timeout(_DISCOVERY_TIMEOUT):
                            raw = await self._discover_server(
                                server_name, connection, keep_session=keep_startup_sessions
                            )
                        self.tools.extend(self._convert_raw_tools(server_name, connection, raw))
                        self.server_status[server_name] = "ready"
                        self.connection_errors.pop(server_name, None)
                        return server_name, raw
                    except Exception as e:
                        # Never print from background discovery over the TUI.
                        # Exception text may contain credentials from URLs/env.
                        self.connection_errors[server_name] = type(e).__name__
                        self.server_status[server_name] = "failed"
                        return server_name, None

            results = await asyncio.gather(
                *(_discover_one(name, conn) for name, conn in to_discover.items()),
                return_exceptions=True,
            )

            for r in results:
                if isinstance(r, BaseException):
                    continue
                server_name, raw = r
                if raw is None:
                    continue
                schema_cache[server_name] = {
                    "fingerprint": _connection_fingerprint(to_discover[server_name]),
                    "tools": [t.model_dump(mode="json") for t in raw],
                    "ts": time.time(),
                }
            _save_schema_cache(schema_cache)

        # Store all tools for the agent
        self._mcp_section_cache = None

        # Mark discovery as complete to avoid re-discovering on every message
        self._tools_discovered = True

        # Refresh stale cached schemas in the background (disk cache only —
        # the tools registered above stay as built for this session). TTL-
        # gated so most boots spawn nothing.
        stale = {
            name: config_dict[name]
            for name in cached_raw
            if time.time() - schema_cache.get(name, {}).get("ts", 0)
            > _SCHEMA_REFRESH_TTL_SECONDS
        }
        if stale:
            # Stamp ts NOW (optimistically), before the refresh runs. The
            # refresh is asynchronous — a short-lived process can exit before
            # it finishes, the stamp never lands, and every subsequent process
            # re-triggers the refresh (re-spawning stdio servers, incl. slow
            # uvx git builds) in a stampede. Worst case of stamping first:
            # a failed refresh leaves schemas stale for one more TTL. Fine.
            for name in stale:
                if name in schema_cache:
                    schema_cache[name]["ts"] = time.time()
            _save_schema_cache(schema_cache)
            self._refresh_task = asyncio.create_task(self._refresh_schema_cache(stale))

    async def _refresh_schema_cache(self, servers: dict[str, dict[str, Any]]) -> None:
        """Re-discover the given servers and rewrite their cache entries.

        Runs on the owning loop so shutdown can cancel its connections. Failed
        refreshes keep existing schemas and surface through connection_errors.
        """

        async def _refresh() -> dict[str, Any]:
            sem = asyncio.Semaphore(3)

            async def _one(name: str, conn: dict[str, Any]) -> tuple[str, Any]:
                async with sem:
                    try:
                        async with asyncio.timeout(_DISCOVERY_TIMEOUT):
                            raw = await _fetch_raw_tools(conn)
                    except Exception as exc:  # noqa: BLE001
                        self.connection_errors[name] = type(exc).__name__
                        self.server_status[name] = "failed"
                        logger.debug("MCP schema refresh failed for %s", name, exc_info=True)
                        return name, None
                    self.connection_errors.pop(name, None)
                    self.server_status[name] = "ready"
                    return name, {
                        "fingerprint": _connection_fingerprint(conn),
                        "tools": [t.model_dump(mode="json") for t in raw],
                        "ts": time.time(),
                    }

            results = await asyncio.gather(*(_one(n, c) for n, c in servers.items()))
            return {name: entry for name, entry in results if entry is not None}

        try:
            fresh_entries = await _refresh()
            if fresh_entries:
                # Single read-modify-write at the end to avoid clobbering
                # entries written by the boot path.
                cache = _load_schema_cache()
                cache.update(fresh_entries)
                _save_schema_cache(cache)
        except Exception:  # noqa: BLE001 - background refresh must never crash anything
            logger.debug("MCP schema refresh crashed", exc_info=True)

    async def abefore_agent(
        self,
        state: MCPState,
        runtime: Runtime,
    ) -> MCPStateUpdate | None:
        """Store MCP tools metadata in state before the agent run starts.

        ``abefore_agent`` is a valid ``AgentMiddleware`` hook — the previous
        ``on_session_start`` name was NOT a recognised hook, so it never fired,
        which left ``mcp_tools`` state empty and the MCP doc section missing.

        Start discovery without delaying ordinary turns. Explicit MCP calls
        await it and resolve live tools through the generic routing hook.

        Args:
            state: Current agent state.
            runtime: The LangGraph runtime instance.

        Returns:
            State update with MCP tools metadata, or None if no tools.
        """
        self.start_background_discovery()

        # Deliberately NOT written to state. The prompt section reads
        # `state.get("mcp_tools") or self._tools_cache`, so the instance copy is
        # enough — and state is serialized into every checkpoint, where this
        # list was ~158 KB on every agent step. Blank what an older thread
        # still carries so its later checkpoints shrink too.
        if state.get("mcp_tools"):
            return {"mcp_tools": []}
        return None

    def _format_servers_list(
        self,
        servers: dict[str, Any],
        tools_metadata: list[dict[str, Any]],
    ) -> str:
        """Format MCP servers and their tools for display in system prompt.

        Uses O(n) algorithm by pre-grouping tools by server name.

        Args:
            servers: Dictionary of server configurations
            tools_metadata: List of tool metadata

        Returns:
            Formatted string for system prompt
        """
        lines = []

        # O(n) - Group tools by server name using dict
        tools_by_server: dict[str, list[dict[str, Any]]] = {}
        for tool in tools_metadata:
            server_name = tool.get("server", "")
            if server_name not in tools_by_server:
                tools_by_server[server_name] = []
            tools_by_server[server_name].append(tool)

        for name, config in servers.items():
            lines.append(f"\n**{name}** ({config.transport})")

            if config.description:
                lines.append(f"  {config.description}")

            # O(1) - Get tools for this server from pre-grouped dict
            server_tools = tools_by_server.get(name, [])

            if server_tools:
                # Names only. Each bound tool already carries its own description
                # and parameter schema, so repeating them here cost ~25k chars a
                # turn for zero extra signal. What the schema does NOT say, and
                # what this list is for, is which server a tool came from.
                names = ", ".join(t["name"] for t in server_tools)
                lines.append(f"  Tools ({len(server_tools)}): {names}")
                # ponytail: names also appear under "More tools" when deferred; ~1.5k dup chars
            else:
                lines.append("  (No tools available)")

            lines.append("")

        return "\n".join(lines)

    def _inject_mcp_section(
        self, request: ModelRequest
    ) -> ModelRequest:
        """Inject MCP documentation into the system prompt (shared by sync/async paths).

        Uses a TTL-backed cache (``_mcp_section_cache``) to avoid re-rendering the
        Jinja template on every model turn. The cache has a sliding window — each
        hit extends its lifetime — so active sessions keep the section hot without
        re-rendering, while idle sessions let the cache expire naturally.

        Args:
            request: The model request to modify.

        Returns:
            The request with MCP section injected into ``system_prompt``, or the
            original request unchanged if no MCP tools are configured.
        """
        # Prefer tools recorded in agent state, but fall back to the discovery
        # cache. State is only populated by the (now-removed) session-start hook;
        # the cache is filled by eager discovery at agent-build time, so this
        # fallback keeps the MCP doc section working regardless.
        mcp_tools = request.state.get("mcp_tools") or self._tools_cache
        if not mcp_tools:
            return request

        import time

        from novacode_cli.config.nova_config import live_code_mode_enabled

        code_mode_enabled = live_code_mode_enabled()
        current_time = time.time()

        # Sliding-window cache: refresh on access to keep hot during active use
        if (
            self._mcp_section_cache is not None
            and self._mcp_section_code_mode == code_mode_enabled
            and current_time - self._mcp_section_cache_time < self._mcp_section_cache_ttl
        ):
            self._mcp_section_cache_time = current_time
            mcp_section = self._mcp_section_cache
        else:
            servers = self.mcp_config.list_servers()
            servers_list = self._format_servers_list(servers, mcp_tools)
            # Only teach the browser workflow when those tools are actually
            # loaded — a section describing tools the model does not have is
            # worse than none (it invents calls that fail). Keyed on the tool
            # NAMES, not the server name, so it works whatever the user called
            # the server in mcp.json.
            has_playwright = any(
                str(t.get("name", "")).endswith("browser_navigate") for t in mcp_tools
            )
            # Same keying for the cua-driver computer-use guidance: the prefix is
            # whatever the user named the server ("cua-driver_" by default).
            cua_prefix = next(
                (
                    str(t["name"])[: -len("get_window_state")]
                    for t in mcp_tools
                    if str(t.get("name", "")).endswith("get_window_state")
                ),
                "",
            )
            mcp_section = render_template(
                "mcp.jinja",
                servers_list=servers_list,
                has_playwright=has_playwright,
                cua_prefix=cua_prefix,
                code_mode_enabled=code_mode_enabled,
            )

            self._mcp_section_cache = mcp_section
            self._mcp_section_code_mode = code_mode_enabled
            self._mcp_section_cache_time = current_time

        # Track context usage (best-effort)
        try:
            from novacode_cli.context import ContextManager

            budget = ContextManager().budget()
            tokens_added = budget.track_middleware("MCPMiddleware", mcp_section)
            logger.debug(
                f"MCPMiddleware added {tokens_added} tokens to context "
                f"(total: {budget.total_tokens}/{budget.max_tokens})"
            )
        except ImportError:
            pass

        system_prompt = (
            request.system_prompt + "\n\n" + mcp_section
            if request.system_prompt
            else mcp_section
        )
        return request.override(system_prompt=system_prompt)  # type: ignore

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Inject MCP tool information into the model request system prompt.

        MCP tools are registered statically via ``self.tools`` at init time, so
        they are already present in ``request.tools``. This method only injects
        the MCP documentation section into the system prompt.

        Delegates to the shared ``_inject_mcp_section()`` so that the sync and
        async paths stay in lockstep (same caching, same injection logic).
        """
        return handler(self._inject_mcp_section(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """(async) Inject MCP tool information into the model request system prompt.

        Delegates to the shared ``_inject_mcp_section()`` so that the sync and
        async paths stay in lockstep (same caching, same injection logic).
        """
        return await handler(self._inject_mcp_section(request))


__all__ = ["MCPMiddleware"]
