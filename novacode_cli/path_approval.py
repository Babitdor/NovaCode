"""Path approval system for controlling access to directories."""

import asyncio
import json
import os
import sys
import warnings
from pathlib import Path

from rich.panel import Panel
from rich.text import Text

from .config import config as _config
from .config.config import MAIN_AGENT_ID, console


class PathApprovalManager:
    """Manages approved paths for Nova access."""

    def __init__(self):
        """Initialize the path approval manager."""
        self.config_dir = Path.home() / ".nova"
        self.config_file = self.config_dir / "approved_paths.json"
        self._approved_paths = self._load_approved_paths()
        # Build prefix set for O(1) parent lookup
        self._rebuild_prefix_index()

    def _rebuild_prefix_index(self) -> None:
        """Rebuild the prefix index for fast parent path lookups.
        
        This creates a set of all path prefixes that have recursive approval,
        enabling O(1) lookup instead of O(n) iteration.
        """
        self._recursive_prefixes: set[str] = set()
        self._exact_paths: set[str] = set()
        validated = {}
        for path_str, config in self._approved_paths.items():
            if not isinstance(config, dict) or type(config.get("recursive", False)) is not bool:
                continue
            try:
                path = Path(path_str)
                if not path.is_absolute():
                    continue
                normalized = os.path.normcase(str(path.resolve()))
            except (OSError, ValueError, RuntimeError):
                continue
            validated[normalized] = config
            self._exact_paths.add(normalized)
            if config.get("recursive") is True:
                # Store normalized path with trailing separator for prefix matching
                self._recursive_prefixes.add(normalized)
        self._approved_paths = validated

    def _check_file_permissions(self) -> bool:
        """Check if config file has secure permissions.

        Returns:
            True if permissions are secure, False otherwise
        """
        if not self.config_file.exists():
            return True

        # Windows does not use Unix permission bits — skip the check entirely.
        if os.name == "nt":
            return True

        try:
            mode = os.stat(self.config_file).st_mode
            # Check if group or others have any permissions
            if mode & 0o077:
                return False
        except OSError:
            pass
        return True

    def _load_approved_paths(self) -> dict:
        """Load approved paths from config file."""
        if not self.config_file.exists():
            return {}

        # Check file permissions
        if not self._check_file_permissions():
            warnings.warn(
                f"{self.config_file} has insecure permissions (group/other readable). "
                "Run 'chmod 600' to fix.",
                UserWarning,
            )

        try:
            with open(self.config_file) as f:
                data = json.load(f)
                # Validate loaded paths
                validated = {}
                for path_str, config in data.items():
                    try:
                        path = Path(path_str)
                        if path.exists():
                            validated[path_str] = config
                    except Exception:
                        # Skip invalid paths
                        continue
                return validated
        except Exception:
            return {}

    def _save_approved_paths(self) -> None:
        """Save approved paths to config file with secure permissions."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        from novacode_cli.security.secret_files import write_secret_json

        write_secret_json(self.config_file, self._approved_paths)

    def is_path_approved(self, path: Path) -> bool:
        """Check if a path is approved for access.

        Uses optimized prefix matching for O(1) lookup instead of O(n) iteration.

        Args:
            path: The path to check

        Returns:
            True if the path or any parent is approved, False otherwise
        """
        path = path.resolve()
        path_str = os.path.normcase(str(path))

        # O(1) exact match check
        if path_str in self._exact_paths:
            return True

        # O(d) parent check where d = path depth (typically < 10)
        # Walk up the directory tree and check each parent
        current = path
        while True:
            current_str = os.path.normcase(str(current))
            if current_str in self._recursive_prefixes:
                return True
            if current == current.parent:
                break
            current = current.parent

        return False

    def approve_path(self, path: Path, recursive: bool = True) -> None:
        """Approve a path for access.

        Args:
            path: The path to approve
            recursive: If True, also approve all subdirectories
        """
        path = path.resolve()
        path_str = os.path.normcase(str(path))

        self._approved_paths[path_str] = {
            "recursive": recursive,
            "approved_at": Path.cwd().as_posix(),
        }
        self._save_approved_paths()
        self._rebuild_prefix_index()  # Update prefix index

    def revoke_path(self, path: Path) -> bool:
        """Revoke approval for a path.

        Args:
            path: The path to revoke

        Returns:
            True if path was revoked, False if it wasn't approved
        """
        path = path.resolve()
        path_str = os.path.normcase(str(path))

        if path_str in self._approved_paths:
            del self._approved_paths[path_str]
            self._save_approved_paths()
            self._rebuild_prefix_index()  # Update prefix index
            return True
        return False

    def list_approved_paths(self) -> dict:
        """Get all approved paths.

        Returns:
            Dictionary of approved paths and their configurations
        """
        return self._approved_paths.copy()

    async def prompt_for_approval(self, path: Path) -> bool:
        """Use the native startup screen when attached to an interactive terminal."""
        if sys.stdin.isatty() and sys.stdout.isatty():
            from novacode_cli.tui.workspace_approval import WorkspaceApprovalApp

            choice = await WorkspaceApprovalApp(path).run_async()
            if choice not in {"recursive", "only"}:
                return False
            await asyncio.to_thread(self.approve_path, path, recursive=choice == "recursive")
            return True
        return await self._prompt_for_approval_text(path)

    async def _prompt_for_approval_text(self, path: Path) -> bool:
        """Prompt user to approve a path.

        Args:
            path: The path requesting approval

        Returns:
            True if user approved, False otherwise
        """
        console.print()

        # Create header
        header = Text()
        header.append("🔒 ", style="yellow")
        header.append("Path Access Request", style="bold yellow")

        # Create message
        message_lines = [
            "Nova is requesting access to:",
            "",
            f"  📁 {path}",
            "",
            "This allows Nova to:",
            "  • Read files in this directory",
            "  • Write and modify files",
            "  • Execute commands in this context",
            "",
            "Do you want to grant access?",
        ]

        panel = Panel(
            "\n".join(message_lines),
            title=header,
            border_style="yellow",
            padding=(1, 2),
        )
        console.print(panel)
        console.print()

        # Prompt for approval
        console.print("[bold]Options:[/bold]")
        console.print("  [green]y[/green] - Yes, approve this directory and subdirectories")
        console.print("  [green]o[/green] - Yes, approve only this directory (not subdirectories)")
        console.print("  [red]n[/red] - No, deny access")
        console.print()

        loop = asyncio.get_event_loop()
        while True:
            try:
                choice = await loop.run_in_executor(None, lambda: input("Your choice (y/o/n): "))
                choice = choice.strip().lower()

                if choice in ["y", "yes"]:
                    self.approve_path(path, recursive=True)
                    console.print()
                    console.print("✅ ", style="green", end="")
                    console.print("[green]Access granted (including subdirectories)[/green]")
                    console.print()
                    return True
                if choice in ["o", "only"]:
                    self.approve_path(path, recursive=False)
                    console.print()
                    console.print("✅ ", style="green", end="")
                    console.print("[green]Access granted (this directory only)[/green]")
                    console.print()
                    return True
                if choice in ["n", "no"]:
                    console.print()
                    console.print("❌ ", style="red", end="")
                    console.print("[red]Access denied[/red]")
                    console.print()
                    return False
                console.print("[yellow]Invalid choice. Please enter y, o, or n.[/yellow]")
            except (EOFError, KeyboardInterrupt):
                console.print()
                console.print("❌ ", style="red", end="")
                console.print("[red]Access denied[/red]")
                console.print()
                return False


async def check_path_approval(path: Path | None = None) -> bool:
    """Check if the current path is approved, prompting if needed.

    Args:
        path: The path to check (defaults to current directory)

    Returns:
        True if approved, False otherwise
    """
    if path is None:
        path = Path.cwd()

    manager = PathApprovalManager()

    if manager.is_path_approved(path):
        return True

    return await manager.prompt_for_approval(path)


# ---------------------------------------------------------------------------
# Per-call access checks for file tools
# ---------------------------------------------------------------------------

#: File tools whose arguments name a host path, mapped to the argument that
#: carries it. ``execute``/``shell`` run arbitrary commands and are judged by the
#: shell policy; ``image_gen`` and ``file_outline`` already confine their target
#: to the workspace in their own code.
FILE_ACCESS_TOOLS: dict[str, tuple[str, ...]] = {
    "read_file": ("file_path",),
    "ls": ("path",),
    # `glob` accepts an absolute host target as the pattern too, so both the
    # base directory and the pattern are checked.
    "glob": ("path", "pattern"),
    "grep": ("path",),
    "write_file": ("file_path",),
    "edit_file": ("file_path",),
    "NotebookEditTool": ("file_path",),
    "read_memory": ("path",),
    "write_memory": ("path",),
}

#: Workspaces agents were explicitly built for (Cowork grants, team workers,
#: server roots). They are approved exactly like the launch workspace.
_SERVED_WORKSPACES: set[Path] = set()


def register_workspace_root(root: str | Path | None) -> None:
    """Record a workspace an agent was built for, so its files need no prompt."""
    if not root:
        return
    try:
        _SERVED_WORKSPACES.add(Path(root).expanduser().resolve())
    except (OSError, RuntimeError, TypeError, ValueError):
        return


def _workspace_root(workspace_root: str | Path | None = None) -> Path:
    if workspace_root:
        try:
            return Path(workspace_root).expanduser().resolve()
        except (OSError, RuntimeError, TypeError, ValueError):
            pass
    try:
        return _config.settings.get_workspace_root().resolve()
    except Exception:  # noqa: BLE001 — an unreadable setting must not widen trust
        return Path.cwd().resolve()


def _nearest_existing(path: Path) -> Path | None:
    """The first existing ancestor of *path*, or None at the filesystem root."""
    current = path
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _is_host_path(path: Path) -> bool:
    """True when an absolute path names a real location, not a virtual route.

    Drive and UNC paths are unambiguous on Windows. On POSIX every ``/…`` path
    shares the root, so a path only counts as real when it exists or a directory
    below the root does; ``/new-file.txt`` is the virtual workspace form.
    """
    if not path.is_absolute():
        return False
    if os.name == "nt":
        return True
    anchor = Path(path.anchor)
    if path == anchor:
        # "/" is the virtual workspace root, not a host location to ask about.
        return False
    try:
        if path.exists():
            return True
    except OSError:
        return False
    parent = _nearest_existing(path.parent)
    return parent is not None and parent != anchor


def _resolve_target(raw: str, workspace: Path) -> Path | None:
    """The real host path a file-tool argument names, or None if unresolvable.

    Mirrors how the backend routes paths: a real host path is used as-is; a
    ``/``-rooted path that is not real is virtual and resolves through the
    workspace routes; a relative path is rooted at the workspace.
    """
    norm = str(raw).replace("\\", "/").strip()
    if not norm:
        return None
    path = Path(norm)
    try:
        if _is_host_path(path):
            return path.resolve()
        if norm.startswith("/"):
            from novacode_cli.utils.backend_paths import virtual_to_real_path

            return virtual_to_real_path(norm, agent_id=MAIN_AGENT_ID, workspace_root=workspace)
        return (workspace / norm).resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _tool_targets(
    tool_name: str, args: dict, workspace_root: str | Path | None = None
) -> list[Path]:
    """Real paths a file-tool call would touch; empty when there is none."""
    if tool_name not in FILE_ACCESS_TOOLS:
        return []
    workspace = _workspace_root(workspace_root)
    if tool_name in {"read_memory", "write_memory"}:
        from novacode_cli.tools.memory_tools import _resolve_memory_path

        try:
            target, _ = _resolve_memory_path(
                args.get("memory_type", "user"), args.get("path")
            )
        except (OSError, ValueError, RuntimeError):
            return []
        return [target.resolve()]

    targets: list[Path] = []
    for key in FILE_ACCESS_TOOLS.get(tool_name, ()):
        raw = args.get(key)
        if isinstance(raw, str) and raw.strip():
            target = _resolve_target(raw, workspace)
            if target is not None:
                targets.append(target)
    return targets


def _is_access_approved(
    target: Path, workspace_root: str | Path | None = None
) -> bool:
    """True inside a served workspace, saved trust, a skills dir, or Nova's data."""
    from novacode_cli.sessions.scratchpad import is_under_any_scratchpad

    try:
        target = target.resolve()
    except (OSError, RuntimeError):
        return False
    if is_under_any_scratchpad(target):
        return True
    roots = [
        *sorted(_SERVED_WORKSPACES),
        _workspace_root(workspace_root),
        # The launch/project workspace stays trusted even when a session names a
        # narrower root (a Cowork grant or a worktree); its own broker narrows
        # access further.
        _workspace_root(),
        _config.HOME_DIR,
        _config.settings.get_shared_skills_dir(),
        _config.settings.get_global_claude_skills_dir(),
    ]
    # The background agent server names its session workspace in the environment
    # (see agents/async_workspace.py) instead of building through core_agent.
    served_env = os.environ.get("NOVA_WORKSPACE_ROOT", "").strip()
    if served_env:
        roots.append(Path(served_env))
    for root in roots:
        try:
            if target.is_relative_to(Path(root).resolve()):
                return True
        except (OSError, ValueError):
            continue
    return PathApprovalManager().is_path_approved(target)


def requires_path_approval(
    tool_name: str, args: dict | None, workspace_root: str | Path | None = None
) -> bool:
    """True when a file tool would touch a path outside the approved set.

    Per-call by design: approving one call never widens the set. Only the
    workspace-trust screen and ``nova paths approve`` add a directory.
    """
    return any(
        not _is_access_approved(t, workspace_root)
        for t in _tool_targets(tool_name, args or {}, workspace_root)
    )


__all__ = [
    "FILE_ACCESS_TOOLS",
    "PathApprovalManager",
    "check_path_approval",
    "register_workspace_root",
    "requires_path_approval",
]

