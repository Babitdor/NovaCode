"""Risk-tiered approval policy engine.

Generalizes :mod:`novacode_cli.git_safety` into a tool-agnostic classifier that
resolves each tool call to one of three tiers — ``allow`` (run, no prompt),
``ask`` (the existing HITL prompt), or ``deny`` (block, never promptable). This
is the pre-HITL gate: the safe majority runs silently, the dangerous minority is
blocked outright, and only the ambiguous middle interrupts the user.

The policy is **config-driven**. Built-in defaults are merged with
``~/.nova/approval-policy.json`` and an optional project
``<root>/.nova/approval-policy.json``. User/project config can *add* allow/deny
rules and override per-tool default tiers, but the built-in ``deny`` rules are
always applied (deny is checked before any tier fallback), so a hard deny can
never be loosened away.

Precedence inside :meth:`ApprovalPolicy.evaluate` is **deny → ask → allow →
per-tool default**, with deny winning first for security.

Path note: local file tools accept virtual paths and approved host paths.
These rules are an approval gate, not an operating-system sandbox. We keep
``write_file``/``edit_file`` at the ``ask`` default and only *deny* paths that
match system/secret globs (meaningful for real absolute paths); auto-allowing
writes is opt-in via config.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import posixpath
from dataclasses import dataclass, field
from pathlib import Path
from re import Pattern
from re import compile as _re_compile
from typing import Any, Literal
from urllib.parse import urlparse

from novacode_cli.config.config import HOME_DIR
from novacode_cli.git_safety import (
    DANGEROUS_GIT_COMMANDS,
    blocked_command_reason,
)

logger = logging.getLogger(__name__)

Tier = Literal["allow", "ask", "deny"]

# ---------------------------------------------------------------------------
# Tool groupings — which family of rules a tool is evaluated against.
# ---------------------------------------------------------------------------
# Tools whose ``command`` argument is a shell command, and so must be judged by
# the same allow/deny rules. ``daemon`` belongs here for the reason the others
# do — it runs its command with shell=True — and doubly so because the process
# it starts outlives the session. Leaving it out let an agent run through
# `daemon(action="start", command=...)` exactly what `shell(command=...)` would
# have denied. Actions without a command (list/status/logs) carry no command to
# judge and fall through to the tool default.
_SHELL_TOOLS = frozenset(
    {"shell", "bash", "execute", "run_tests", "start_dev_server", "daemon"}
)
#: `daemon` actions that only read state — they start no process and kill
#: none, so gating them buys nothing and costs approval fatigue.
_DAEMON_READONLY_ACTIONS = frozenset({"list", "status", "logs"})

_PATH_TOOLS = frozenset({"write_file", "edit_file", "NotebookEditTool", "write_memory", "image_gen"})
_URL_TOOLS = frozenset({"fetch_url"})

#: Actions whose effect has already left this machine when they finish: a pushed
#: tag can trigger a publish, and a published version number can never be
#: reused. ``ask`` alone is not enough for these — a remembered "always allow"
#: rule can answer an ask, and a rule written for ``npm run build`` was never
#: about ``npm publish``.
_IRREVERSIBLE_COMMANDS: tuple[tuple[Pattern[str], str], ...] = (
    (
        _re_compile(r"\bgit\s+push\b"),
        "pushes to a remote; a pushed tag can publish a release",
    ),
    (
        _re_compile(r"\b(?:npm|pnpm|yarn|uv|cargo|poetry|gem)\s+publish\b"),
        "publishes a package version that cannot be reused",
    ),
    (_re_compile(r"\btwine\s+upload\b"), "uploads a release to PyPI"),
    (_re_compile(r"\bdocker\s+push\b"), "pushes an image to a registry"),
    (
        _re_compile(r"\bgh\s+release\s+(?:create|edit|upload|delete)\b"),
        "creates or changes a public release",
    ),
    (
        _re_compile(r"\bgh\s+workflow\s+run\b"),
        "starts a remote workflow that may publish",
    ),
)


def irreversible_consequence(tool_name: str, args: dict[str, Any] | None) -> str | None:
    """The irreversible consequence of this action, or None.

    Returns the consequence rather than a bool so the caller can state what it
    is about to do. Only actions that leave this machine are listed; a local
    commit or a local tag is reversible and stays on the normal tiers.
    """
    if tool_name not in _SHELL_TOOLS:
        return None
    command = str((args or {}).get("command") or "")
    if not command:
        return None
    for pattern, consequence in _IRREVERSIBLE_COMMANDS:
        if pattern.search(command):
            return consequence
    return None

# Per-tool default tier (the fallback when no specific rule matches).
_DEFAULT_TOOL_TIERS: dict[str, Tier] = {
    "eval": "allow",  # Every host operation passes through the guarded Code Mode bridge.
    "MCPCode": "allow",  # Isolated JS; every nested native/MCP call has its own policy check.
    "MCPTool": "ask",
    "call_tool": "allow",  # Rewritten to the real tool, which has its own tier; else an error.
    "CronCreateTool": "ask",
    "CronDeleteTool": "ask",
    "CronListTool": "allow",
    "CtxInspectTool": "allow",
    "caveman": "allow",  # Read-only recovery/audit of the invoking thread's state.
    "team_message": "allow",  # A note to a teammate in this turn's in-memory mailbox; no outside effect.
    "TerminalCaptureTool": "allow",
    "computer_status": "allow",
    "computer_start": "allow",  # Only bots get it: their own retained VM, started on request.
    "computer_screenshot": "allow",
    "computer_action": "ask",
    "shell": "ask",
    "bash": "ask",
    "execute": "ask",
    "write_file": "ask",
    "edit_file": "ask",
    "NotebookEditTool": "ask",
    "fetch_url": "ask",
    "run_tests": "ask",
    "start_dev_server": "ask",
    "write_memory": "ask",
    "web_search": "allow",
    "duckduckgo_search": "allow",
    "file_outline": "allow",  # Read-only heading index/section reads, workspace-confined.
}

# Built-in shell allowlist — safe, read-only-ish commands that should run silently.
_DEFAULT_SHELL_ALLOW: list[str] = [
    r"^\s*git\s+(?:status|diff|log|show|rev-parse|describe|blame|shortlog)(?=\s|$)",
    r"^\s*git\s+remote\s+-v\s*$",
    # Reading one config key answers "who am I committing as". Writes are denied
    # above; `--list`/`--get-all` stay on `ask` because a whole config file can
    # carry a token in an insteadOf URL.
    r"^\s*git\s+config\s+(?:--get\s+)?[\w.-]+\s*$",
    r"^\s*ls\b",
    r"^\s*pwd\b",
    r"^\s*cat\b",
    r"^\s*echo\b",
    r"^\s*head\b",
    r"^\s*tail\b",
    r"^\s*wc\b",
    r"^\s*grep\b",
    r"^\s*rg\b",
    r"^\s*which\b",
    r"^\s*node\s+--version\b",
    r"^\s*python\s+--version\b",
]

# Built-in shell denylist — destructive or privilege-escalating commands.
_DEFAULT_SHELL_DENY: list[str] = [
    # rm -r[f] / -fr of root, home or a top-level directory, as any argument.
    # Deeper paths (/tmp/build) are ordinary cleanup — same rule as
    # shell.patterns.DANGEROUS_PATTERNS.
    r"\brm\s+(?=[^;&|\n]*(?:--recursive\b|-[a-z]*r[a-z]*))(?=[^;&|\n]*(?:--force\b|-[a-z]*f[a-z]*))[^;&|\n]*?\s[\"']?(?:~|\$HOME\b|/\*|/[^/\s\"']*/?(?=[\"']?(?:[\s;&|)]|$)))",
    r":\s*\(\s*\)\s*\{",  # fork bomb :(){
    r"\bsudo\b",  # privilege escalation
    r"\bmkfs\b",  # format a filesystem
    r"\bdd\s+if=",  # raw disk write
    r">\s*/dev/sd[a-z]",  # overwrite a block device
    r"\bchmod\s+(-R\s+)?777\b",  # world-writable
    r"\bchmod\s+(-R\s+)?a\+rwx\b",
    r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba)?sh\b",  # curl ... | sh
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bmkfs\.",
]

# Built-in path denylist — system + secret locations a write must never touch.
# (Meaningful for real absolute paths; virtual workspace paths never match.)
_DEFAULT_PATH_DENY: list[str] = [
    "/etc/**",
    "/boot/**",
    "/sys/**",
    "/proc/**",
    "/usr/**",
    "/bin/**",
    "/sbin/**",
    "**/.ssh/**",
    "**/.ssh",
    "**/.aws/credentials",
    "**/.gnupg/**",
]

# Built-in domain denylist — cloud-metadata / SSRF-prone hosts.
_DEFAULT_DOMAIN_DENY: list[str] = [
    "169.254.169.254",
    "metadata.google.internal",
]


# ---------------------------------------------------------------------------
# Decision + policy types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalDecision:
    """The resolved tier for a single tool call.

    Attributes:
        tier: ``allow`` | ``ask`` | ``deny``.
        reason: Human-readable justification (shown in prompts / rejections).
        rule: The rule/pattern that matched (for audit logging).
    """

    tier: Tier
    reason: str = ""
    rule: str = ""

    @property
    def allowed(self) -> bool:
        """True when the call may run without a prompt."""
        return self.tier == "allow"

    @property
    def denied(self) -> bool:
        """True when the call must be blocked without asking."""
        return self.tier == "deny"


@dataclass
class ApprovalPolicy:
    """A compiled, queryable approval policy.

    Build via :func:`load_policy` (merges defaults with config) rather than
    constructing directly, except in tests.
    """

    tool_tiers: dict[str, Tier]
    shell_allow: list[str]
    shell_deny: list[str]
    path_allow: list[str]
    path_deny: list[str]
    domain_allow: list[str]
    domain_deny: list[str]

    _shell_allow_re: list[Pattern[str]] = field(default_factory=list, repr=False)
    _shell_deny_re: list[Pattern[str]] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        """Pre-compile the shell allow/deny regex lists."""
        self._shell_allow_re = _compile_all(self.shell_allow)
        self._shell_deny_re = _compile_all(self.shell_deny)

    # -- introspection ------------------------------------------------------

    def tool_default(self, tool_name: str) -> Tier:
        """Per-tool default tier (``ask`` for unknown tools)."""
        return self.tool_tiers.get(tool_name, "ask")

    def has_arg_rules(self, tool_name: str) -> bool:
        """True when the tool's decision depends on its arguments.

        Such tools must stay gated even if their default tier is ``allow``,
        because a specific call may still ``ask``/``deny``.
        """
        return (
            tool_name == "MCPTool"
            or tool_name in _SHELL_TOOLS
            or tool_name in _PATH_TOOLS
            or tool_name in _URL_TOOLS
        )

    # -- evaluation ---------------------------------------------------------

    def evaluate(self, tool_name: str, args: dict[str, Any]) -> ApprovalDecision:
        """Resolve a tool call to an :class:`ApprovalDecision`."""
        args = args or {}
        if self.tool_default(tool_name) == "deny":
            return ApprovalDecision("deny", rule="tool-default")
        if tool_name == "execute" and "shell" in args:
            shell = args["shell"]
            if shell not in ("native", "bash"):
                return ApprovalDecision("deny", "Unsupported shell selection", "execution-shell")
            legacy = {key: value for key, value in args.items() if key != "shell"}
            decisions = (
                self.evaluate("execute", legacy),
                self.evaluate("bash" if shell == "bash" else "shell", legacy),
            )
            return max(
                decisions, key=lambda decision: {"allow": 0, "ask": 1, "deny": 2}[decision.tier]
            )
        if tool_name == "MCPTool":
            if args.get("action", "list") in ("list", "describe"):
                return ApprovalDecision("allow", rule="mcp-discovery")
            server, name = args.get("server_name"), args.get("tool_name")
            arguments = args.get("arguments", {})
            if (
                args.get("action") != "call"
                or not isinstance(server, str)
                or not isinstance(name, str)
                or not server.strip()
                or not name.strip()
                or not isinstance(arguments, dict)
            ):
                return ApprovalDecision("deny", "Invalid MCP routing arguments", "mcp-routing")
            return self.evaluate(f"{server}_{name}", arguments)
        if tool_name in _SHELL_TOOLS:
            return self._eval_shell(tool_name, args)
        if tool_name in _PATH_TOOLS:
            return self._eval_path(tool_name, args)
        if tool_name in _URL_TOOLS:
            return self._eval_url(tool_name, args)
        return ApprovalDecision(self.tool_default(tool_name), rule="tool-default")

    def _eval_shell(self, tool_name: str, args: dict[str, Any]) -> ApprovalDecision:
        # `daemon` reaches here for every action, but only `start` carries a
        # command. Its read-only actions execute nothing, and prompting for
        # them would train the user to blanket-approve the tool — which is how
        # a gate stops protecting the action that matters. `stop` is NOT here:
        # it force-kills a process tree.
        if tool_name == "daemon":
            action = str(args.get("action") or "").strip().lower()
            if action in _DAEMON_READONLY_ACTIONS:
                return ApprovalDecision("allow", rule="daemon-readonly")

        command = str(args.get("command") or "").strip()
        if not command:
            return ApprovalDecision(self.tool_default(tool_name), rule="tool-default")

        # NOTE: we deliberately do NOT treat shell metacharacters (``;`` ``&&``
        # ``||`` ``$(...)`` backticks) as "injection" here. They are normal shell
        # syntax (``pkill -f x 2>/dev/null; echo done``, ``... || true``), and a
        # general shell tool must allow them. Genuinely dangerous commands hidden
        # inside a chain are still caught below: the deny regexes ``.search()`` the
        # whole string, so ``ls; rm -rf /`` still matches the ``rm -rf /`` rule.
        low = command.lower()
        # deny: blocked git operations (config edits, --no-verify, ...). The
        # reason is specific — "Blocked: Never update git config from agent"
        # tells the agent what to do differently; a bare tool name does not.
        blocked = blocked_command_reason(command)
        if blocked is not None:
            return ApprovalDecision("deny", blocked, "blocked-command")
        # deny: built-in + configured destructive patterns
        for pat in self._shell_deny_re:
            if pat.search(command):
                return ApprovalDecision("deny", "Matches a denied command pattern", pat.pattern)
        # ask: dangerous-but-sometimes-legitimate git operations
        for dangerous, why in DANGEROUS_GIT_COMMANDS.items():
            if dangerous.lower() in low:
                return ApprovalDecision("ask", why, dangerous)
        # allow: explicit allowlist
        import re
        git_side_effects = re.match(r"^git\s", command) and re.search(
            r"--help\b|(?:^|\s)-(?!-)\S*[oh]", command
        )
        if git_side_effects or re.search(
            r"[;&|<>`\r\n$%!()]|--(pre|ext-diff|textconv|exec|output)\b", command
        ):
            return ApprovalDecision("ask", "Compound shell syntax requires approval", "shell-syntax")
        for pat in self._shell_allow_re:
            if pat.search(command):
                return ApprovalDecision("allow", "Matches an allowed command", pat.pattern)
        # fallback
        return ApprovalDecision(self.tool_default(tool_name), rule="tool-default")

    def _eval_path(self, tool_name: str, args: dict[str, Any]) -> ApprovalDecision:
        from novacode_cli.sessions.scratchpad import is_under_scratchpad

        path_arg = {"image_gen": "output_path", "write_memory": "path"}.get(tool_name, "file_path")
        raw = str(args.get("file_path") or args.get(path_arg) or "")
        if not raw and tool_name == "write_memory":
            from novacode_cli.tools.memory_tools import _resolve_memory_path

            try:
                target, _ = _resolve_memory_path(args.get("memory_type", "user"))
                raw = str(target)
            except (OSError, ValueError, RuntimeError):
                return ApprovalDecision("deny", "Cannot resolve memory destination", "path-resolution")
        if not raw:
            return ApprovalDecision(self.tool_default(tool_name), rule="tool-default")
        norm = raw.replace("\\", "/")
        if "\x00" in norm or norm.startswith(("//?/", "//./", "/??/")):
            return ApprovalDecision("deny", "Invalid or device namespace path", "path-syntax")
        candidates = {norm, posixpath.normpath(norm)}
        try:
            target = Path(raw).resolve()
            candidates.add(target.as_posix())
            if tool_name == "write_memory":
                from novacode_cli.tools.memory_tools import _resolve_memory_path

                target, _ = _resolve_memory_path(args.get("memory_type", "user"), raw)
                candidates.add(target.resolve().as_posix())
            elif norm.startswith("/") and not is_under_scratchpad(target):
                from novacode_cli.config.config import MAIN_AGENT_ID, settings
                from novacode_cli.utils.backend_paths import virtual_to_real_path

                target = virtual_to_real_path(
                    norm, agent_id=MAIN_AGENT_ID, workspace_root=settings.get_workspace_root()
                )
                if target is None:
                    return ApprovalDecision("deny", "Cannot resolve virtual write destination", "path-resolution")
                candidates.add(target.as_posix())
        except (OSError, ValueError, RuntimeError):
            return ApprovalDecision("deny", "Cannot resolve write destination", "path-resolution")
        if os.name == "nt":
            # Win32 aliases trim trailing spaces/dots and expose ADS on the
            # same underlying file. Check the base file as well as the stream.
            for candidate in tuple(candidates):
                parts = candidate.split("/")
                candidates.add("/".join(
                    part if i == 0 and len(part) == 2 and part[1] == ":"
                    else part.split(":", 1)[0].rstrip(" .")
                    for i, part in enumerate(parts)
                ))
        for glob in self.path_deny:
            if any(_glob_match(candidate, glob) for candidate in candidates):
                return ApprovalDecision("deny", f"Path matches a denied glob: {glob}", glob)
        # Session scratchpads are per-session temp workspaces: file operations
        # inside them are pre-approved (issue #18). Explicit path denies above
        # still win, and we only allow targets that resolve inside an active
        # scratchpad root.
        if tool_name in {"write_file", "edit_file"} and is_under_scratchpad(target):
            return ApprovalDecision(
                "allow", "Path is inside the session scratchpad", "scratchpad"
            )
        for glob in self.path_allow:
            if _glob_match(norm, glob):
                return ApprovalDecision("allow", "Path matches an allowed glob", glob)
        return ApprovalDecision(self.tool_default(tool_name), rule="tool-default")

    def _eval_url(self, tool_name: str, args: dict[str, Any]) -> ApprovalDecision:
        url = str(args.get("url") or "")
        host = _extract_host(url)
        if not host:
            return ApprovalDecision(self.tool_default(tool_name), rule="tool-default")
        for dom in self.domain_deny:
            if _host_matches(host, dom):
                return ApprovalDecision("deny", f"Domain is denied: {dom}", dom)
        for dom in self.domain_allow:
            if _host_matches(host, dom):
                return ApprovalDecision("allow", "Domain is allowed", dom)
        return ApprovalDecision(self.tool_default(tool_name), rule="tool-default")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _compile_all(patterns: list[str]) -> list[Pattern[str]]:
    compiled: list[Pattern[str]] = []
    for pat in patterns:
        try:
            compiled.append(_re_compile(pat))
        except Exception:  # noqa: BLE001 — a bad config regex must not break the gate
            logger.warning("Skipping invalid policy regex: %r", pat)
    return compiled


def _glob_match(path: str, pattern: str) -> bool:
    """fnmatch-based glob match that also lets ``/etc/**`` cover ``/etc``."""
    path, pattern = path.replace("\\", "/"), pattern.replace("\\", "/")
    if os.name == "nt":
        path, pattern = path.lower(), pattern.lower()
    if fnmatch.fnmatch(path, pattern):
        return True
    base = pattern.rstrip("/*")
    return bool(base) and (path == base or path.startswith(base + "/"))


def _extract_host(url: str) -> str:
    try:
        parsed = urlparse(url if "://" in url else "http://" + url)
        return (parsed.hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _host_matches(host: str, domain: str) -> bool:
    domain = domain.lower().lstrip(".")
    return host == domain or host.endswith("." + domain)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def _config_files(project_root: Path | None) -> list[Path]:
    files = [HOME_DIR / "approval-policy.json"]
    if project_root is not None:
        files.append(project_root / ".nova" / "approval-policy.json")
    return files


def _read_json(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — config is best-effort; never raise
        logger.warning("Could not read approval policy at %s", path, exc_info=True)
        return {}


def load_policy(project_root: Path | None = None) -> ApprovalPolicy:
    """Build an :class:`ApprovalPolicy` from built-in defaults ⊕ config files.

    Args:
        project_root: Project root for the optional project policy file. Defaults
            to the current working directory.

    Returns:
        A compiled policy. Always succeeds — config errors are logged and skipped.
    """
    if project_root is None:
        # The project root, not the launch directory. With Path.cwd() here, a
        # project's own .nova/approval-policy.json silently stopped applying
        # the moment Nova was started from a subfolder — its deny rules became
        # "ask", with nothing to say so. Every get_policy() caller (the live
        # HITL gate among them) passes no root, so this default is the gate.
        from novacode_cli.config.config import settings

        project_root = settings.get_workspace_root()

    tool_tiers: dict[str, Tier] = dict(_DEFAULT_TOOL_TIERS)
    shell_allow = list(_DEFAULT_SHELL_ALLOW)
    shell_deny = list(_DEFAULT_SHELL_DENY)
    path_allow: list[str] = []
    path_deny = list(_DEFAULT_PATH_DENY)
    domain_allow: list[str] = []
    domain_deny = list(_DEFAULT_DOMAIN_DENY)

    for index, cfg in enumerate(_config_files(project_root)):
        data = _read_json(cfg)
        if not data:
            continue
        tool_tiers.update(
            {
                tool: tier
                for tool, tier in (data.get("tools") or {}).items()
                if tier in ("allow", "ask", "deny") and (
                    index == 0 or {"allow": 0, "ask": 1, "deny": 2}[tier]
                    >= {"allow": 0, "ask": 1, "deny": 2}[tool_tiers.get(tool, "ask")]
                )
            }
        )
        shell = data.get("shell") or {}
        if index == 0:
            shell_allow += list(shell.get("allow", []))
        shell_deny += list(shell.get("deny", []))
        paths = data.get("paths") or {}
        if index == 0:
            path_allow += list(paths.get("allow", []))
        path_deny += list(paths.get("deny", []))
        domains = data.get("domains") or {}
        if index == 0:
            domain_allow += list(domains.get("allow", []))
        domain_deny += list(domains.get("deny", []))

    return ApprovalPolicy(
        tool_tiers=tool_tiers,
        shell_allow=shell_allow,
        shell_deny=shell_deny,
        path_allow=path_allow,
        path_deny=path_deny,
        domain_allow=domain_allow,
        domain_deny=domain_deny,
    )


_CACHED_POLICY: ApprovalPolicy | None = None


def get_policy(project_root: Path | None = None, *, refresh: bool = False) -> ApprovalPolicy:
    """Return a process-cached policy, loading it on first use.

    Args:
        project_root: Passed through to :func:`load_policy` on (re)load.
        refresh: Force a reload (e.g. after the config file changes, or in tests).
    """
    global _CACHED_POLICY  # noqa: PLW0603 — module-level process cache
    if _CACHED_POLICY is None or refresh:
        _CACHED_POLICY = load_policy(project_root)
    return _CACHED_POLICY


def reset_policy_cache() -> None:
    """Drop the cached policy (used by tests)."""
    global _CACHED_POLICY  # noqa: PLW0603 — module-level process cache
    _CACHED_POLICY = None


__all__ = [
    "ApprovalDecision",
    "ApprovalPolicy",
    "Tier",
    "get_policy",
    "load_policy",
    "reset_policy_cache",
]
