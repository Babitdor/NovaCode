"""Resolve file-tool destinations before the parent approves a teammate call."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from novacode_cli.security.policy import ApprovalPolicy


class RoutedBackend(Protocol):
    """Only the routing method needed to identify a mounted file destination."""

    def _get_backend_and_key(self, key: str) -> tuple[Any, str]: ...


WRITE_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "str_replace",
        "delete_file",
        "delete",
        "NotebookEditTool",
        "write_memory",
    }
)


#: File edits a worker in its own disposable worktree may make without asking.
#: Deletes and memory writes are left out: they are not simply redone by the lead.
WORKTREE_EDIT_TOOLS = frozenset({"write_file", "edit_file", "str_replace", "NotebookEditTool"})
ISOLATED_MODES = frozenset({"worktree", "remote"})


#: Tools that only look. Inside the worker's own worktree they never need a human,
#: as in an ordinary session; a path that leaves the worktree still goes to policy.
READ_ONLY_TOOLS = frozenset(
    {"ls", "read_file", "glob", "grep", "file_outline", "write_todos", "think", "search_tools"}
)


def reads_stay_inside(args: dict[str, Any], root: Path) -> bool:
    """Whether every path a read-only call names stays inside *root* (symlinks resolved).

    A leading-slash path is virtual, as in the file backend: it is read from *root*,
    except the routes that point elsewhere (``/memories/``, ``/skills/`` ...), which
    are never inside it.
    """
    from novacode_cli.security.paths import virtual_relative_path
    from novacode_cli.utils.backend_paths import VIRTUAL_ROUTES

    routed = tuple(route.rstrip("/") for route in (*VIRTUAL_ROUTES, "/project-skills-"))
    root = root.resolve()
    for key in ("file_path", "path", "directory", "pattern"):
        raw = args.get(key)
        if raw is None:
            continue
        if not isinstance(raw, str) or ".." in Path(raw).parts:
            return False
        if key == "pattern":
            continue
        candidate = Path(raw)
        if candidate.is_absolute() and candidate.drive:  # A real host path.
            target = candidate
        else:
            posix = raw.replace("\\", "/")
            if posix.startswith(routed):
                return False
            try:
                target = root / virtual_relative_path(raw)
            except ValueError:
                return False
        try:
            if not target.resolve().is_relative_to(root):
                return False
        except (OSError, ValueError):
            return False
    return True


def describe_call(name: str, args: dict[str, Any], destinations: list[Path], root: Path) -> str:
    """One readable line for an approval prompt: what, where, and whether it leaves the worktree."""
    if destinations:
        path = destinations[0]
        try:
            shown = path.relative_to(root.resolve()).as_posix()
        except ValueError:
            shown = f"{path} (OUTSIDE its worktree)"
        more = f" +{len(destinations) - 1} more" if len(destinations) > 1 else ""
        return f"{name} {shown}{more}"
    command = args.get("command")
    if isinstance(command, str) and command.strip():
        return f"{name}: {' '.join(command.split())[:240]}"
    return name


def resolve_write_paths(
    name: str,
    args: dict[str, Any],
    workspace: Path | None,
    backend: RoutedBackend | None = None,
) -> list[Path]:
    """Mirror virtual filesystem routes, resolving symlinks without writing.

    Leading slash paths are virtual unless they are real workspace absolute
    paths or an explicit host-drive route. Non-filesystem stores fail closed.
    """
    if name not in WRITE_TOOLS:
        return []
    if name == "write_memory":
        from novacode_cli.tools.memory_tools import _resolve_memory_path

        target, _ = _resolve_memory_path(args.get("memory_type", "user"), args.get("path"))
        return [target.resolve()]
    raw = args.get("file_path")
    if not isinstance(raw, str) or not raw.strip():
        message = "Missing file path for team write"
        raise ValueError(message)
    workspace = (workspace or Path.cwd()).resolve()
    path = Path(raw)
    if path.is_absolute() and path.is_relative_to(workspace):
        return [path.resolve()]
    if backend is not None:
        selected, key = backend._get_backend_and_key(raw)
        resolver = getattr(selected, "_resolve_path", None)
        if not callable(resolver):
            message = "Cannot resolve file path for team write"
            raise ValueError(message)
        return [Path(resolver(key)).resolve()]
    if path.is_absolute() and path.drive:
        return [path.resolve()]
    return [(workspace / raw.lstrip("/\\")).resolve()]


def write_boundary(
    name: str,
    args: dict[str, Any],
    worker_root: Path,
    supplied: object,
    policy: ApprovalPolicy,
) -> tuple[list[Path], bool]:
    """Evaluate canonical destinations on the parent, off its event loop."""
    from novacode_cli.security.policy import _glob_match

    root = worker_root.resolve()
    destinations = resolve_write_paths(name, args, root)
    if destinations and supplied is not None:
        if not isinstance(supplied, list) or len(supplied) != len(destinations):
            message = "Invalid resolved write paths"
            raise ValueError(message)
        if not all(isinstance(path, str) and Path(path).is_absolute() for path in supplied):
            message = "Resolved write paths must be absolute"
            raise ValueError(message)
        destinations = [Path(path).resolve() for path in supplied]
    outside = False
    for path in destinations:
        verdict = policy.evaluate(name, {**args, "file_path": str(path)})
        if verdict.tier == "deny":
            message = "Resolved path denied by parent approval policy"
            raise ValueError(message)
        explicitly_allowed = any(
            _glob_match(path.as_posix(), rule.replace("\\", "/")) for rule in policy.path_allow
        )
        if not path.is_relative_to(root) and not explicitly_allowed:
            outside = True
    return destinations, outside
