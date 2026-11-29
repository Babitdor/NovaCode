"""Human-in-the-loop interrupt configurations.

This module defines interrupt configurations for tools that require user approval
before execution. Each configuration includes:
- allowed_decisions: What actions the user can take (typically approve/reject)
- description: A function that formats the tool call for the approval prompt

Tool Categories:
- Destructive operations: shell, execute, write_file, edit_file
- Outside-workspace reads: read_file, ls, glob, grep (only untrusted paths)
- External operations: web_search, fetch_url, browser_automate
- Code execution: run_tests, start_dev_server
- Memory operations: write_memory, read_memory
- User interaction: ask_question

The 11 formatter functions and 11 config blocks are consolidated into a
single generic formatter driven by the ``INTERRUPT_SPECS`` data dict.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

from langchain.agents.middleware import InterruptOnConfig
from langchain.agents.middleware.types import AgentState, ToolCallRequest
from langchain.messages import ToolCall
from langgraph.runtime import Runtime

# ---------------------------------------------------------------------------
# Schema types
# ---------------------------------------------------------------------------


@dataclass
class FieldSpec:
    """How to format a single tool-call argument in the interrupt prompt.

    Attributes:
        label: Display label (e.g. "Command", "File").
        truncate: If set, truncate string values to this many chars + "...".
        transform: Optional callable to transform the value before display.
        default_display: Fallback string when the arg is missing/None.
    """

    label: str
    truncate: int | None = None
    transform: Callable[[Any], str] | None = None
    default_display: str = "N/A"


@dataclass
class InterruptSpec:
    """Schema-driven spec for a single tool's interrupt configuration.

    Attributes:
        fields: Ordered list of ``(arg_key, FieldSpec)`` tuples.
        static_lines: Lines appended verbatim after the field block.
        warnings: Notice lines prefixed with ⚠️.
        when: Optional predicate deciding whether a call interrupts at all.
            Read tools use it so only outside-workspace access pauses the graph.
    """

    fields: list[tuple[str, FieldSpec]] = field(default_factory=list)
    static_lines: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    when: Callable[[ToolCallRequest], bool] | None = None


# ---------------------------------------------------------------------------
# Schema data — every gated tool spec (the only thing that varies)
# ---------------------------------------------------------------------------


def _outside_approved_path(request: ToolCallRequest) -> bool:
    """Interrupt only when a file tool would reach outside the approved paths.

    Read tools run silently inside the workspace and saved trusted folders;
    prompting for every read would train the user to approve blindly.
    """
    try:
        from novacode_cli.path_approval import requires_path_approval

        call = request.tool_call
        return requires_path_approval(call.get("name", ""), call.get("args") or {})
    except Exception:  # noqa: BLE001 — an unreadable check must ask, not allow
        return True


INTERRUPT_SPECS: dict[str, InterruptSpec] = {
    "read_file": InterruptSpec(
        fields=[
            ("file_path", FieldSpec("File")),
            ("offset", FieldSpec("Offset", default_display="0")),
            ("limit", FieldSpec("Limit", default_display="default")),
        ],
        when=_outside_approved_path,
    ),
    "ls": InterruptSpec(
        fields=[("path", FieldSpec("Directory", default_display="/"))],
        when=_outside_approved_path,
    ),
    "glob": InterruptSpec(
        fields=[
            ("pattern", FieldSpec("Pattern")),
            ("path", FieldSpec("Base directory", default_display="/")),
        ],
        when=_outside_approved_path,
    ),
    "grep": InterruptSpec(
        fields=[
            ("pattern", FieldSpec("Pattern")),
            ("path", FieldSpec("Directory", default_display="/")),
            ("glob", FieldSpec("File filter", default_display="any")),
        ],
        when=_outside_approved_path,
    ),
    "computer_action": InterruptSpec(fields=[
        ("action", FieldSpec("VM input")), ("text", FieldSpec("Text", truncate=500)),
        ("keys", FieldSpec("Keys")), ("x", FieldSpec("X")), ("y", FieldSpec("Y")),
    ]),
    "MCPTool": InterruptSpec(fields=[
        ("action", FieldSpec("Action")), ("server_name", FieldSpec("MCP server")),
        ("tool_name", FieldSpec("MCP tool")), ("arguments", FieldSpec("Arguments")),
    ]),
    "CronCreateTool": InterruptSpec(fields=[
        ("cron_expr", FieldSpec("Schedule (local time)")), ("task", FieldSpec("Recurring task")),
    ]),
    "CronDeleteTool": InterruptSpec(fields=[("job_id", FieldSpec("Job ID"))]),
    "EnterWorktreeTool": InterruptSpec(fields=[("name", FieldSpec("Worktree name"))]),
    "ExitWorktreeTool": InterruptSpec(
        static_lines=["Restore original workspace; keep worktree and branch."]
    ),
    "shell": InterruptSpec(
        fields=[
            ("command", FieldSpec("Shell Command")),
        ],
        static_lines=[f"Working Directory: {Path.cwd()}"],
    ),
    "execute": InterruptSpec(
        fields=[
            ("command", FieldSpec("Execute Command")),
            ("shell", FieldSpec("Shell", default_display="platform default (legacy)")),
            ("timeout", FieldSpec("Timeout", default_display="configured default")),
            ("background", FieldSpec("Background", default_display="False")),
            ("interactive", FieldSpec("Interactive", default_display="False")),
        ],
        static_lines=["Location: Configured workspace/backend"],
    ),
    "write_file": InterruptSpec(
        fields=[
            ("file_path", FieldSpec("File")),
            ("content", FieldSpec("Content Preview", truncate=200)),
        ],
    ),
    "NotebookEditTool": InterruptSpec(
        fields=[
            ("file_path", FieldSpec("Notebook")),
            ("edit_mode", FieldSpec("Cell action")),
            ("cell_index", FieldSpec("Cell index (zero-based)")),
            ("cell_id", FieldSpec("Cell ID")),
            ("cell_type", FieldSpec("Cell type")),
            ("new_source", FieldSpec("Source preview", truncate=200)),
        ],
    ),
    "edit_file": InterruptSpec(
        fields=[
            ("file_path", FieldSpec("File")),
            ("old_string", FieldSpec("Replace", truncate=100)),
            ("new_string", FieldSpec("With", truncate=100)),
        ],
    ),
    "web_search": InterruptSpec(
        fields=[
            ("query", FieldSpec("Query")),
            ("max_results", FieldSpec("Max results")),
        ],
        warnings=["This will use Tavily API credits"],
    ),
    "fetch_url": InterruptSpec(
        fields=[
            ("url", FieldSpec("URL")),
            ("timeout", FieldSpec("Timeout", transform=lambda v: f"{v}s")),
        ],
        warnings=["Will fetch and convert web content to markdown"],
    ),
    "run_tests": InterruptSpec(
        fields=[
            (
                "command",
                FieldSpec("Test Command", default_display="(auto-detect framework)"),
            ),
            ("working_dir", FieldSpec("Working Directory")),
            ("timeout", FieldSpec("Timeout", transform=lambda v: f"{v}s")),
        ],
        warnings=["Will execute tests and stream output in real-time"],
    ),
    # Gated for the same reason `shell` is: it runs an arbitrary command with
    # shell=True. Without an entry here the tool was never considered by
    # interrupt_on at all, so `daemon(action="start", command=...)` executed
    # unprompted what `shell(command=...)` would have stopped to ask about —
    # and left a process running after the session ended. Absence from this
    # dict fails OPEN, which is the opposite of the policy elsewhere in this
    # module, so a command-executing tool must always be listed.
    "daemon": InterruptSpec(
        fields=[
            ("action", FieldSpec("Action")),
            ("name", FieldSpec("Daemon Name")),
            ("command", FieldSpec("Command", default_display="(none)")),
            ("cwd", FieldSpec("Working Directory", default_display=str(Path.cwd()))),
        ],
        warnings=["Runs detached — it keeps running after Nova exits."],
    ),
    "python_kernel": InterruptSpec(
        fields=[
            ("code", FieldSpec("Python Code", truncate=2000)),
        ],
        static_lines=["Runs in the persistent kernel (namespace survives calls)."],
    ),
    "start_dev_server": InterruptSpec(
        fields=[
            ("command", FieldSpec("Server Command")),
            ("name", FieldSpec("Name")),
            (
                "port",
                FieldSpec("Port", transform=lambda v: str(v) if v else "auto-detect"),
            ),
            ("working_dir", FieldSpec("Working Directory")),
            (
                "auto_open_browser",
                FieldSpec("Auto-open browser", transform=lambda v: "Yes" if v else "No"),
            ),
        ],
        warnings=["Will start a background process (killed on CLI exit)"],
    ),
    "write_memory": InterruptSpec(
        fields=[
            ("memory_type", FieldSpec("Memory Type")),
            ("path", FieldSpec("Path")),
            (
                "append",
                FieldSpec("Mode", transform=lambda v: "Append" if v else "Replace"),
            ),
            ("content", FieldSpec("Content Preview", truncate=100)),
        ],
        warnings=["Will write to memory file"],
    ),
    "read_memory": InterruptSpec(
        fields=[
            ("memory_type", FieldSpec("Memory Type")),
            ("path", FieldSpec("Path")),
        ],
        when=_outside_approved_path,
    ),
    "duckduckgo_search": InterruptSpec(
        fields=[
            ("query", FieldSpec("Query")),
            ("max_results", FieldSpec("Max results")),
            ("topic", FieldSpec("Topic")),
        ],
        warnings=["Will make web search requests"],
    ),
}

# The single args_schema for each tool — still unique per tool.
# Kept separate from InterruptSpec because schemas are JSON blobs, not formatting rules.
_INTERRUPT_ARG_SCHEMAS: dict[str, dict[str, Any]] = {
    "read_file": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Absolute path to read"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1},
        },
        "required": ["file_path"],
    },
    "ls": {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "Directory to list"}},
        "required": ["path"],
    },
    "glob": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern"},
            "path": {"type": "string", "description": "Base directory"},
        },
        "required": ["pattern"],
    },
    "grep": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Literal text to find"},
            "path": {"type": "string", "description": "Directory to search"},
            "glob": {"type": "string", "description": "File filter"},
            "output_mode": {
                "type": "string",
                "enum": ["files_with_matches", "content", "count"],
            },
        },
        "required": ["pattern"],
    },
    "NotebookEditTool": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string"},
            "new_source": {"type": ["string", "null"]},
            "edit_mode": {"type": "string", "enum": ["replace", "insert", "delete"]},
            "cell_index": {"type": ["integer", "null"], "minimum": 0},
            "cell_id": {"type": ["string", "null"]},
            "cell_type": {"type": ["string", "null"], "enum": ["code", "markdown", "raw", None]},
        },
        "required": ["file_path"],
    },
    "MCPTool": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "describe", "call"]},
            "server_name": {"type": "string"},
            "tool_name": {"type": "string"},
            "arguments": {"type": "object"},
        },
    },
    "CronCreateTool": {
        "type": "object",
        "properties": {"cron_expr": {"type": "string"}, "task": {"type": "string"}},
        "required": ["cron_expr", "task"],
    },
    "CronDeleteTool": {
        "type": "object", "properties": {"job_id": {"type": "string"}},
        "required": ["job_id"],
    },
    "shell": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Shell command to run"},
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds",
                "default": 120,
            },
        },
        "required": ["command"],
    },
    "execute": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Command to execute in the configured workspace/backend",
            },
            "shell": {"type": "string", "enum": ["native", "bash"]},
            "interactive": {"type": "boolean", "default": False},
            "background": {"type": "boolean", "default": False},
            "timeout": {
                "type": ["integer", "null"],
                "description": "Timeout in seconds",
                "default": None,
                "minimum": 0,
                "maximum": 3600,
            },
        },
        "required": ["command"],
    },
    "write_file": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Absolute path to write"},
            "content": {"type": "string", "description": "File content"},
        },
        "required": ["file_path", "content"],
    },
    "edit_file": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Absolute path to edit"},
            "old_string": {"type": "string", "description": "Text to replace"},
            "new_string": {"type": "string", "description": "Replacement text"},
        },
        "required": ["file_path", "old_string", "new_string"],
    },
    "web_search": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "max_results": {
                "type": "integer",
                "description": "Max results",
                "default": 5,
            },
        },
        "required": ["query"],
    },
    "fetch_url": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL to fetch"},
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds",
                "default": 30,
            },
        },
        "required": ["url"],
    },
    "run_tests": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Test command"},
            "working_dir": {"type": "string", "description": "Working directory"},
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds",
                "default": 300,
            },
        },
        "required": [],
    },
    "start_dev_server": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Server start command"},
            "name": {"type": "string", "description": "Server name"},
            "port": {"type": "integer", "description": "Port number"},
            "working_dir": {"type": "string", "description": "Working directory"},
        },
        "required": ["command"],
    },
    "write_memory": {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "Memory content to write"},
            "memory_type": {
                "type": "string",
                "description": "Type of memory",
                "enum": ["user", "project"],
            },
            "path": {"type": "string", "description": "Virtual path to write to"},
            "append": {
                "type": "boolean",
                "description": "Append to existing",
                "default": False,
            },
        },
        "required": ["content"],
    },
    "read_memory": {
        "type": "object",
        "properties": {
            "memory_type": {
                "type": "string",
                "description": "Type of memory",
                "enum": ["user", "project"],
            },
            "path": {"type": "string", "description": "Path to read"},
        },
        "required": [],
    },
    "duckduckgo_search": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "max_results": {
                "type": "integer",
                "description": "Max results",
                "default": 5,
            },
        },
        "required": ["query"],
    },
}


# ---------------------------------------------------------------------------
# Generic formatter
# ---------------------------------------------------------------------------


def _format_interrupt_description(
    tool_call: ToolCall,
    _state: AgentState,
    _runtime: Runtime,
) -> str:
    """Single generic formatter for all tool interrupt descriptions.

    Args:
        tool_call: The tool call being interrupted.
        _state: Unused agent state.
        _runtime: Unused runtime.

    Returns:
        A human-readable description for the approval prompt.
    """
    tool_name = tool_call.get("name", "")
    args = tool_call.get("args", {})
    spec = INTERRUPT_SPECS.get(tool_name)
    if spec is None:
        # Fallback for tools not in our spec
        return f"Tool: {tool_name}\nArgs: {args}"

    parts: list[str] = []

    # Render each field: "Label: value"
    for arg_key, field_spec in spec.fields:
        value = args.get(arg_key)
        # Treat None and empty-string as "not provided" for default_display
        if value is None or (isinstance(value, str) and value == ""):
            value = field_spec.default_display
        elif field_spec.transform:
            value = field_spec.transform(value)
        elif (
            field_spec.truncate is not None
            and isinstance(value, str)
            and len(value) > field_spec.truncate
        ):
            value = value[: field_spec.truncate] + "..."
        parts.append(f"{field_spec.label}: {value}")

    # Static lines
    parts.extend(spec.static_lines)

    # Warnings
    for warning in spec.warnings:
        parts.append(f"\n⚠️  {warning}")

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Interrupt Configuration Factory
# ---------------------------------------------------------------------------


def get_interrupt_configs(*, extra_tools: Iterable[Any] = ()) -> dict[str, InterruptOnConfig]:
    """Get all human-in-the-loop interrupt configurations.

    Returns:
        Dictionary mapping tool names to their interrupt configurations.

    Interrupt Categories:
        - Destructive operations: shell, execute, write_file, edit_file
        - External operations: web_search, fetch_url, browser_automate
        - Code execution: run_tests, start_dev_server
        - Memory operations: write_memory
        - Search operations: duckduckgo_search, web_search
        - User interaction: ask_question

    Each config includes ``"edit"`` in ``allowed_decisions`` so the user
    can modify tool arguments before approval (the input form is built from
    the ``args_schema``).
    """
    # Consult the approval policy: tools it unconditionally allows (e.g. read-only
    # searches) don't need to pause the graph at all, so drop them from the gate.
    # Arg-dependent tools (shell/write/edit/fetch/…) stay gated and are decided
    # per-call by the policy inside the agent loop.
    try:
        from novacode_cli.security.policy import get_policy

        policy = get_policy()
    except Exception:  # noqa: BLE001 — fail closed: gate everything if policy load fails
        policy = None

    names = dict.fromkeys(INTERRUPT_SPECS)
    # Keep custom/plugin approval points installed so a live preference change
    # cannot bypass review. The shared loop resolves legacy auto mode silently.
    # Plan/question controls already own their native approval or question UI.
    names.update(
        (tool.name, None)
        for tool in extra_tools
        if getattr(tool, "name", None)
        and tool.name not in {"ask_user_question", "enter_plan_mode", "exit_plan_mode"}
    )
    configs: dict[str, InterruptOnConfig] = {}
    for tool_name in names:
        spec = INTERRUPT_SPECS.get(tool_name)
        if (
            spec is not None
            and spec.when is None
            and policy is not None
            and policy.tool_default(tool_name) == "allow"
            and not policy.has_arg_rules(tool_name)
        ):
            continue
        configs[tool_name] = {
            "allowed_decisions": ["approve", "edit", "reject"],
            "description": _format_interrupt_description,  # type: ignore[typeddict-item]
            "args_schema": _INTERRUPT_ARG_SCHEMAS.get(tool_name, {}),
        }
        if spec is not None and spec.when is not None:
            configs[tool_name]["when"] = spec.when  # type: ignore[typeddict-item]
        if tool_name == "computer_action":
            from novacode_cli.tools.computer_tools import ComputerActionInput

            configs[tool_name]["args_schema"] = ComputerActionInput.model_json_schema()
    return configs


__all__ = [
    "get_interrupt_configs",
]
