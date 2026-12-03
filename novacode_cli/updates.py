"""Installation-aware update checks and explicit updates, without agent imports."""

# Explicit CLI output, fixed HTTPS endpoints, and subprocess argument lists.
# ruff: noqa: T201, S603, S607, S310

from __future__ import annotations

import argparse
import base64
import importlib.metadata
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from novacode_cli.update_guard import UpdateBlockedError, check_update_blockers, installation_lock
from novacode_cli.update_ui import Progress, installed_version, run_command, show_success

if TYPE_CHECKING:
    from collections.abc import Callable

REPOSITORY = "Babitdor/NovaCode"
REPO_URL = f"https://github.com/{REPOSITORY}.git"
CHECK_INTERVAL = 3600
#: Exit code for Ctrl+C during an update; no restart.
EXIT_INTERRUPTED = 130
EXIT_UPDATE_BLOCKED = 75

_LOGGER = logging.getLogger(__name__)


def _fail(message: str) -> NoReturn:
    raise ValueError(message)


@dataclass(frozen=True)
class Installation:
    """The running installation, never the user's current working directory."""

    version: str
    kind: str
    revision: str = ""
    branch: str = "main"
    root: Path | None = None


@dataclass(frozen=True)
class UpdateStatus:
    """A check result suitable for both CLI and background notification."""

    available: bool
    current: str
    latest: str
    url: str = ""
    error: str = ""
    release_version: str = ""
    release_title: str = ""
    release_notes: str = ""
    changelog_url: str = ""


def release_details(status: UpdateStatus) -> UpdateStatus:
    """Enrich a notice from official changelogs; metadata failure keeps it usable.

    The revision remains authoritative for update detection and deduplication.
    Call off the UI loop and only when a new notice or manual check needs it.
    """
    if not status.available:
        return status
    fallback = f"https://github.com/{REPOSITORY}/tree/main/changelog"
    result = replace(status, changelog_url=fallback)
    version_pattern = r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?"
    try:
        if re.fullmatch(r"[0-9a-fA-F]{40}", status.latest):
            from packaging.version import Version

            directory = _get_json(
                f"https://api.github.com/repos/{REPOSITORY}/contents/changelog?ref={status.latest}"
            )
            if not isinstance(directory, list):
                return result
            names = [
                entry["name"] for entry in directory if isinstance(entry, dict)
                and re.fullmatch(rf"CHANGELOG-v({version_pattern})\.md", str(entry.get("name", "")))
            ]
            if not names:
                return result
            filename = max(names, key=lambda name: Version(name[11:-3]))
            version = filename[11:-3]
            ref = status.latest
        elif re.fullmatch(version_pattern, status.latest):
            version, ref = status.latest, "main"
            filename = f"CHANGELOG-v{version}.md"
        else:
            return result
        result = replace(
            result, release_version=version, release_title=f"NovaCode {version}",
            changelog_url=f"https://github.com/{REPOSITORY}/blob/{ref}/changelog/{filename}",
        )
        document = _get_json(
            f"https://api.github.com/repos/{REPOSITORY}/contents/changelog/{filename}?ref={ref}"
        )
        encoded = document.get("content", "")
        if document.get("encoding") != "base64" or not isinstance(encoded, str) or len(encoded) > 90000:
            return result
        notes = base64.b64decode("".join(encoded.split()), validate=True).decode("utf-8")
        if len(notes) > 65536:
            return result
        heading = next((line.lstrip("# ") for line in notes.splitlines() if line.startswith("# ")), "")
        title = "".join(char for char in heading if char.isprintable())[:160] or result.release_title
        return replace(result, release_title=title, release_notes=notes)
    except Exception:  # noqa: BLE001 — a release notice must survive offline metadata
        return result


def _git(root: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *arguments],
        text=True,
        stderr=subprocess.PIPE,
        timeout=15,
    ).strip()


def _official_remote(url: str) -> bool:
    return url.lower().removesuffix(".git").rstrip("/") in {
        f"https://github.com/{REPOSITORY}".lower(),
        f"git@github.com:{REPOSITORY}".lower(),
        f"ssh://git@github.com/{REPOSITORY}".lower(),
    }


def detect_installation() -> Installation:
    """Use distribution provenance, falling back to an actual source checkout."""
    dist = importlib.metadata.distribution("novacode-cli")
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    root = Path(__file__).resolve().parent.parent
    if direct.get("dir_info", {}).get("editable"):
        parsed = urlparse(direct.get("url", ""))
        local = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", local):
            local = local[1:]
        root = Path(local)
    if (root / "pyproject.toml").is_file() and (root / ".git").exists():
        remote = _git(root, "remote", "get-url", "origin")
        if not _official_remote(remote):
            _fail("This checkout uses a different origin; update it with Git.")
        branch = _git(root, "symbolic-ref", "--short", "HEAD")
        return Installation(dist.version, "source", _git(root, "rev-parse", "HEAD"), branch, root)
    vcs = direct.get("vcs_info", {})
    if vcs:
        if not _official_remote(direct.get("url", "")):
            _fail("This installation uses a different repository; use its installer.")
        ref = vcs.get("requested_revision", "main")
        if ref != "main":
            _fail("This installation is pinned to a Git ref; use its installer to change it.")
        kind = "uv-tool" if (Path(sys.prefix) / "uv-receipt.toml").is_file() else "git"
        return Installation(dist.version, kind, vcs.get("commit_id", ""))
    if direct:
        _fail("This local/archive installation must be updated from its original source.")
    kind = "uv-tool" if (Path(sys.prefix) / "uv-receipt.toml").is_file() else "package"
    return Installation(dist.version, kind)


def _direct_url() -> dict:
    """The distribution's installation provenance, empty when it has none."""
    try:
        recorded = importlib.metadata.distribution("novacode-cli").read_text("direct_url.json")
    except (OSError, ValueError):
        return {}
    # An unreadable or unexpected file means "no provenance", never a crash.
    if not isinstance(recorded, (str, bytes, bytearray)):
        return {}
    try:
        loaded = json.loads(recorded or "{}")
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _installed_state() -> tuple[str, str]:
    """The version and Git revision written on disk, not the copy this process imported."""
    vcs = _direct_url().get("vcs_info", {})
    revision = str(vcs.get("commit_id", "")) if isinstance(vcs, dict) else ""
    return installed_version(sys.executable), revision


def _vcs_requirement() -> str:
    """The official Git requirement this tool installation came from, if any.

    ``uv tool upgrade`` cannot move a Git requirement: it resolves to the commit
    it already has and reports "Nothing to upgrade", so the recorded requirement
    is reinstalled instead.
    """
    direct = _direct_url()
    vcs, url = direct.get("vcs_info"), str(direct.get("url", ""))
    if not isinstance(vcs, dict) or not url or not _official_remote(url):
        return ""
    revision = str(vcs.get("requested_revision") or "main")
    if revision != "main":
        return ""  # pinned refs are refused by detect_installation; never invent one
    suffix = "@" + revision
    return f"novacode-cli @ git+{url.removesuffix(suffix)}{suffix}"


def _update_advanced(installation: Installation) -> bool:
    """Whether uv changed what is installed, despite a launcher it could not replace."""
    if installation.revision:
        revision = detect_installation().revision
        return bool(revision and revision != installation.revision)
    from packaging.version import InvalidVersion, Version

    try:
        return Version(installed_version(sys.executable)) > Version(installation.version)
    except InvalidVersion:
        return False


def _get_json(url: str) -> dict:
    request = Request(
        url, headers={"User-Agent": "NovaCode-update-check", "Accept": "application/json"}
    )
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def _cache_path() -> Path:
    return Path.home() / ".nova" / "cache" / "update-check.json"


def check_for_update(*, force: bool = False) -> UpdateStatus:
    """Check at most hourly. Network/cache failures never interrupt a session."""
    try:
        installation = detect_installation()
        current = installation.revision or installation.version
        key = f"{installation.kind}:{installation.branch}:{current}"
        cache_path = _cache_path()
        if not force:
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                age = time.time() - cached["checked_at"]
                if cached["key"] == key and 0 <= age < CHECK_INTERVAL:
                    return UpdateStatus(**cached["status"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if installation.revision:
            from urllib.parse import quote

            latest = _get_json(
                f"https://api.github.com/repos/{REPOSITORY}/commits/"
                f"{quote(installation.branch, safe='')}"
            )["sha"]
            comparison = _get_json(
                f"https://api.github.com/repos/{REPOSITORY}/compare/"
                f"{installation.revision}...{latest}"
            )
            status = UpdateStatus(
                comparison["status"] in {"ahead", "diverged"},
                current,
                latest,
                comparison.get("html_url", f"https://github.com/{REPOSITORY}"),
            )
        else:
            from packaging.version import Version

            latest = _get_json("https://pypi.org/pypi/novacode-cli/json")["info"]["version"]
            status = UpdateStatus(
                Version(latest) > Version(current),
                current,
                latest,
                "https://pypi.org/project/novacode-cli/",
            )
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_name(f"update-check-{os.getpid()}.tmp")
            temporary.write_text(
                json.dumps({"key": key, "checked_at": time.time(), "status": asdict(status)}),
                encoding="utf-8",
            )
            temporary.replace(cache_path)
        except OSError:
            pass
        return status  # noqa: TRY300
    except Exception as error:  # noqa: BLE001 - checks never prevent startup
        return UpdateStatus(available=False, current="", latest="", error=str(error))


def _run(arguments: list[str], *, cwd: Path | None = None, progress: Progress | None = None) -> str:
    """Run one step; its output drives the progress line and is returned."""
    return run_command(arguments, progress or Progress(), cwd=cwd)


def _move_launchers_aside(uv: str) -> list[tuple[Path, Path]]:
    """Windows cannot overwrite a running ``nova.exe`` but can rename it.

    Moving Nova's launchers aside lets uv write new ones while this process
    waits, so the update runs in the foreground and the shell gets its prompt
    back when it is done. Launchers set aside by an earlier update go first.
    """
    names = [
        entry.name
        for entry in importlib.metadata.distribution("novacode-cli").entry_points
        if entry.group == "console_scripts"
    ] or ["nova"]
    folders = [Path(sys.prefix) / "Scripts"]
    with suppress(OSError, subprocess.SubprocessError):
        output = subprocess.check_output(
            [uv, "tool", "dir", "--bin"], text=True, stderr=subprocess.DEVNULL, timeout=15
        )
        folders.append(Path(output.strip()))
    moved = []
    for folder in folders:
        for name in names:
            for stale in folder.glob(f"{name}.exe.old-*"):
                with suppress(OSError):
                    stale.unlink()
            launcher = folder / f"{name}.exe"
            aside = launcher.with_name(f"{launcher.name}.old-{os.getpid()}")
            with suppress(OSError):
                launcher.rename(aside)
                moved.append((launcher, aside))
    return moved


def _restore_launchers(moved: list[tuple[Path, Path]]) -> None:
    """Put back each launcher uv did not rewrite (nothing changed, or it failed)."""
    for launcher, aside in moved:
        with suppress(OSError):
            if launcher.exists():
                aside.unlink()  # still running until Nova exits: the next update removes it
            else:
                aside.rename(launcher)


def _uv_entrypoint_is_locked(error: subprocess.CalledProcessError) -> bool:
    """Identify uv failing only when it copies an entrypoint in use on Windows."""
    output = str(error.output or "").casefold()
    return sys.platform == "win32" and "failed to install entrypoint" in output and (
        "being used by another process" in output or "os error 32" in output
    )


def install_update(progress: Progress | None = None) -> bool:
    """Update with the original manager; return whether anything changed."""
    with installation_lock(exclusive=True):
        check_update_blockers()
        return _install_update(progress)


def _install_update(progress: Progress | None = None) -> bool:
    """Mutate packages only while this installer owns the environment."""
    progress = progress or Progress()
    installation = detect_installation()
    if installation.kind == "source":
        root = installation.root
        if root is None:
            _fail("Cannot locate Nova's source checkout.")
        # Untracked files cannot block a fast-forward, but edits to tracked files can.
        if _git(root, "status", "--porcelain", "--untracked-files=no"):
            _fail("Checkout has local changes. Commit or stash them before updating.")
        upstream = _git(root, "rev-parse", "--abbrev-ref", "@{upstream}")
        if upstream != f"origin/{installation.branch}":
            _fail("Branch must track the matching origin branch before updating.")
        if _git(root, "rev-list", "--count", f"{upstream}..HEAD").strip() != "0":
            _fail(
                f"This checkout has commits that are not on {upstream}. "
                "Rebase or merge them, then update."
            )
        uv = shutil.which("uv")
        use_uv = (
            uv is not None
            and (root / "uv.lock").is_file()
            and Path(sys.prefix).resolve() == (root / ".venv").resolve()
        )
        if not use_uv and not importlib.util.find_spec("pip") and uv is None:
            _fail("Install uv or pip in this environment before updating.")
        progress.stage("Fetching the latest code")
        _run(["git", "-C", str(root), "fetch", "origin", installation.branch], progress=progress)
        progress.stage("Applying it")
        _run(["git", "-C", str(root), "merge", "--ff-only", upstream], progress=progress)
        progress.stage("Syncing dependencies")
        if use_uv:
            assert uv is not None
            _run([uv, "sync", "--inexact"], cwd=root, progress=progress)
        else:
            _run([*_pip_command(), "--upgrade", "-e", str(root)], progress=progress)
        changed = True
    elif installation.kind == "uv-tool":
        uv = shutil.which("uv")
        if uv is None:
            _fail("This installation is managed by uv; install uv to update it.")
        requirement = _vcs_requirement()
        if requirement:
            # A Git requirement only ever resolves to the commit already installed,
            # so reinstalling it is the one way uv reaches a new commit.
            arguments = [
                uv, "tool", "install", "--force", "--reinstall", "--compile-bytecode",
                requirement,
            ]
        else:
            # Precompiled, so the first launch after an update does not compile every module.
            arguments = [uv, "tool", "upgrade", "novacode-cli", "--compile-bytecode"]
            if sys.platform == "win32":
                # Reinstall just Nova so uv repairs a launcher even when an earlier
                # failed update already advanced the installed package's version.
                arguments.extend(["--reinstall-package", "novacode-cli"])
        before = _installed_state()
        moved: list[tuple[Path, Path]] = []
        if sys.platform == "win32":
            moved = _move_launchers_aside(uv)
        progress.stage("Downloading and installing")
        advanced = False
        try:
            try:
                _run(arguments, progress=progress)
            except subprocess.CalledProcessError as error:
                if not _uv_entrypoint_is_locked(error):
                    raise
                advanced = _update_advanced(installation)
                if not advanced:
                    raise
                progress.done("uv installed the package; the running nova.exe is still in use")
        finally:
            _restore_launchers(moved)
        # uv's wording is not a contract: compare what is installed instead.
        changed = advanced or _installed_state() != before
    else:
        target = "novacode-cli"
        arguments = ["--upgrade"]
        if installation.kind == "git":
            target += f" @ git+{REPO_URL}@main"
            arguments.append("--force-reinstall")
        progress.stage("Downloading and installing")
        _run([*_pip_command(), *arguments, target], progress=progress)
        changed = True
    progress.done()
    with suppress(OSError):
        _cache_path().unlink(missing_ok=True)
    return changed


def _receipt_requirement(version: str) -> tuple[str, str | None]:
    """``novacode-cli[extras]==version`` as this uv tool was installed, and its Python."""
    import tomllib

    extras: list[str] = []
    python = None
    with suppress(OSError, ValueError):
        tool = tomllib.loads((Path(sys.prefix) / "uv-receipt.toml").read_text("utf-8"))["tool"]
        python = tool.get("python")
        for requirement in tool.get("requirements", []):
            if requirement.get("name") == "novacode-cli":
                extras = [str(e) for e in requirement.get("extras", [])]
    named = "novacode-cli" + (f"[{','.join(extras)}]" if extras else "")
    return f"{named}=={version}", python


_UV_SIZE = re.compile(r"^Downloading (\S+) \(([\d.]+)\s*([KMG]?i?B)\)")
_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}


def download_progress(lines: list[str]) -> tuple[float, str]:
    """How far ``uv tool install`` is, from its output: a fraction and a label.

    uv names each large package with its size as it starts ("Downloading torch
    (100MiB)") and again when it ends; those dominate the wait, so the bar
    follows their bytes. Small packages are not announced and ride along.
    """
    sizes: dict[str, float] = {}
    finished: set[str] = set()
    stage = "resolving"
    for line in lines:
        if line.startswith("Resolved "):
            stage = "downloading"
        elif match := _UV_SIZE.match(line):
            sizes[match[1]] = float(match[2]) * _UNITS.get(match[3], 1)
        elif line.startswith(" Download"):  # " Downloaded x" (" Downloading x" before uv 0.9)
            finished.add(line.split()[-1])
        elif line.startswith("Prepared "):
            stage = "prepared"
        elif line.startswith("Installed "):
            stage = "installed"
    if stage == "resolving":
        return 0.02, "Resolving packages"
    if stage == "prepared":
        return 0.95, "Checking the download"
    if stage == "installed":
        return 1.0, "Downloaded"
    total = sum(sizes.values())
    if not total:
        return 0.1, "Downloading"
    done = sum(size for name, size in sizes.items() if name in finished)
    mb = 1024**2
    return 0.1 + 0.85 * done / total, f"Downloading {done / mb:.1f} of {total / mb:.1f} MB"


class _Meter:
    """Stands in for update_ui's Progress: every uv line updates the caller's bar."""

    def __init__(self, report: Callable[[float, str], None] | None) -> None:
        self.lines: list[str] = []
        self._report = report

    def line(self, text: str) -> None:
        self.lines.append(text.rstrip("\n"))
        if self._report is not None:
            self._report(*download_progress(self.lines))


def prefetch_update(
    status: UpdateStatus,
    *,
    timeout: float = 1800,
    on_progress: Callable[[float, str], None] | None = None,
) -> bool:
    """Download a release ahead of the restart, while Nova keeps running.

    It is installed into a throwaway uv tool folder, which fills uv's shared
    cache with every package the real install needs; the restart's
    ``uv tool upgrade`` then installs from that cache in seconds instead of
    downloading with Nova closed. Nothing of the running installation changes.
    ``on_progress(fraction, label)`` follows uv's output from its thread.

    Returns whether anything was downloaded ahead: False for installations
    that update another way (a checkout, pip, a Git requirement), whose restart
    still downloads.

    Raises:
        OSError: The download failed; the message ends with uv's last lines.
    """
    from packaging.version import InvalidVersion, Version

    from novacode_cli.update_ui import CommandFailed

    version = status.release_version or status.latest
    try:
        Version(version)
    except InvalidVersion:
        return False
    uv = shutil.which("uv")
    if uv is None or detect_installation().kind != "uv-tool" or _vcs_requirement():
        return False
    requirement, python = _receipt_requirement(version)
    import tempfile

    meter = _Meter(on_progress)
    with tempfile.TemporaryDirectory(prefix="nova-update-") as scratch:
        env = {
            **os.environ,
            "UV_TOOL_DIR": str(Path(scratch, "tools")),
            "UV_TOOL_BIN_DIR": str(Path(scratch, "bin")),
            "NO_COLOR": "1",
        }
        command = [uv, "tool", "install", requirement, *(["--python", python] if python else [])]
        try:
            run_command(command, meter, timeout=timeout, env=env)  # type: ignore[arg-type]
        except CommandFailed as error:
            output = str(error.output or "")
            if output.rstrip().endswith(f"Timed out after {timeout:.0f}s"):
                message = f"Downloading NovaCode {version} took longer than {timeout:.0f}s."
            else:
                tail = "\n".join(output.strip().splitlines()[-8:])
                message = f"Downloading NovaCode {version} failed:\n{tail}"
            raise OSError(message) from error
    return True


def _pip_command() -> list[str]:
    if importlib.util.find_spec("pip") is not None:
        return [sys.executable, "-m", "pip", "install"]
    uv = shutil.which("uv")
    if uv:
        return [uv, "pip", "install", "--python", sys.executable]
    _fail("Install pip in this environment or install uv to update Nova.")


#: Set by the TUI's "Update now": once Nova has exited, update in this terminal
#: and start Nova again in this session (``restart_after_update``).
restart_request: dict | None = None
#: Tells the restarted TUI to continue the turn the update interrupted.
CONTINUE_ENV = "NOVA_CONTINUE_AFTER_UPDATE"
#: Marks the fresh interpreter that updates after Nova exits on Windows.
CLEAN_UPDATE_ENV = "NOVA_UPDATE_AFTER_EXIT"
#: The session that fresh interpreter reopens afterwards.
RESTART_SESSION_ENV = "NOVA_UPDATE_SESSION"
#: A process that must exit before the updater may replace mapped files.
HANDOFF_PID_ENV = "NOVA_UPDATE_HANDOFF_PID"


def _configure_update_output() -> None:
    """Keep terminal encoding while escaping unsupported update output characters."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")


def update_main(arguments: list[str]) -> int:
    """Handle nova update independently of onboarding and model credentials."""
    _configure_update_output()
    if os.environ.pop(CLEAN_UPDATE_ENV, "") == "1":
        return _update_after_exit()
    parser = argparse.ArgumentParser(
        prog="nova update", description="Update the running Nova installation"
    )
    parser.add_argument("--check", action="store_true", help="Check without installing")
    args = parser.parse_args(arguments)
    if not args.check:
        return _update_with_progress()
    status = check_for_update(force=True)
    if status.error:
        print(f"Could not check for updates: {status.error}", file=sys.stderr)
        return 1
    print(
        f"Update available: {status.current[:12]} → {status.latest[:12]}. Run nova update."
        if status.available
        else "NovaCode is up to date."
    )
    return 0


def _update_with_progress(*, restarting: bool = False) -> int:
    """Check, install and show the result in the terminal; return an exit code."""
    _configure_update_output()
    hint = "Restarting Nova…" if restarting else "Run nova to start the new version."
    try:
        installation = detect_installation()
        old = installation.version
        with Progress() as progress:
            progress.stage("Checking for updates")
            status = check_for_update(force=True)
            if not status.error and not status.available:
                progress.done("already on the latest")
                print("\n  NovaCode is up to date.\n")
                return 0
            progress.done(
                "could not check, updating anyway" if status.error
                else f"{status.current[:12]} → {status.latest[:12]}"
            )
            changed = install_update(progress)
        verify_target = status.available and not status.error and not installation.revision
        new = installed_version(sys.executable) if changed or verify_target else old
        if verify_target:
            from packaging.version import InvalidVersion, Version

            try:
                reached_target = Version(new) >= Version(status.latest)
            except InvalidVersion:
                reached_target = False
            if not reached_target:
                _fail(f"Expected NovaCode {status.latest} or newer, but found {new}.")
        if changed:
            from novacode_cli.brand import wordmark

            show_success(
                old, new, wordmark(),
                note=status.release_title, hint=hint,
            )
        else:
            print("\n  NovaCode is up to date.\n")
        return 0  # noqa: TRY300
    except UpdateBlockedError as error:
        print(f"\n{error}", file=sys.stderr)
        return EXIT_UPDATE_BLOCKED
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        log = getattr(error, "output", None)
        if isinstance(log, str) and log.strip():
            print("\n".join(log.strip().splitlines()[-30:]), file=sys.stderr)
        print(f"\nUpdate failed: {error}", file=sys.stderr)
        if sys.platform == "win32":
            print("If a file was in use, close other Nova windows and run nova update again.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED


def restart_after_update() -> int:
    """After the TUI's "Update now": update, then start Nova in the same session.

    On Windows uv cannot remove a native extension this process has mapped, so
    the update is handed to a fresh interpreter that waits for this one to exit.
    That interpreter also restarts Nova; if the update fails it leaves the shell
    instead of starting an environment that may no longer import.

    Elsewhere the update runs here (as before): a failed update restarts the
    current version so the user is never left at a bare prompt.
    """
    _flush_pending_terminal_input()
    request = restart_request or {}
    if sys.platform == "win32":
        return 0 if _hand_off_update(request) else 1
    code = _update_with_progress(restarting=True)
    if code == EXIT_INTERRUPTED:
        return code
    if code:
        print("\nRestarting the current version…", file=sys.stderr)
    return _relaunch(request.get("session"), continue_turn=bool(request.get("continue")))


def _hand_off_update(request: dict) -> bool:
    """Start the updater in a fresh interpreter that waits for this one to exit.

    The running Nova maps extension modules uv has to replace (``xxhash`` and
    others); on Windows a mapped ``.pyd`` cannot be removed. The new interpreter
    imports only the update path, so it holds none of them.
    """
    env = dict(os.environ)
    env[CLEAN_UPDATE_ENV] = "1"
    env[HANDOFF_PID_ENV] = str(os.getpid())
    env.pop(CONTINUE_ENV, None)
    if request.get("session"):
        env[RESTART_SESSION_ENV] = str(request["session"])
    if request.get("continue"):
        env[CONTINUE_ENV] = "1"
    print("Updating Nova in this terminal…", flush=True)
    process = None
    try:
        # ``-P`` keeps the working directory off sys.path, so a checkout named
        # novacode_cli cannot shadow the installation being updated.
        process = subprocess.Popen([sys.executable, "-P", "-m", "novacode_cli", "update"], env=env)
        from novacode_cli.windows_launcher import publish_handoff

        publish_handoff(process.pid)
    except OSError as error:
        if process is not None:
            # A failed owner-file publication must not leave an untracked
            # updater waiting to install after this runtime exits.
            with suppress(OSError, subprocess.SubprocessError):
                process.terminate()
                process.wait(timeout=3)
        print(f"Could not start the updater: {error}", file=sys.stderr)
        print("Run `nova update` after Nova exits.", file=sys.stderr)
        return False
    return True


def _update_after_exit() -> int:
    """The fresh interpreter from ``_hand_off_update``: wait, update, restart."""
    session = os.environ.pop(RESTART_SESSION_ENV, "") or None
    continue_turn = os.environ.pop(CONTINUE_ENV, "") == "1"
    try:
        _wait_for_handoff()
    except (OSError, ValueError) as error:
        print(f"Update did not start: {error}", file=sys.stderr)
        print(
            f"Resume this session with: nova --continue {session}"
            if session
            else "Run nova to start it again.",
            file=sys.stderr,
        )
        return EXIT_UPDATE_BLOCKED
    code = _update_with_progress(restarting=True)
    if code == EXIT_INTERRUPTED:
        return code
    if code == EXIT_UPDATE_BLOCKED:
        print("\nThe installation is unchanged. Resuming this session…", file=sys.stderr)
        return _relaunch(session, continue_turn=continue_turn)
    if code:
        print("\nNova was not restarted: the update did not finish.", file=sys.stderr)
        print("Run `nova update` to retry.", file=sys.stderr)
        return code
    return _relaunch(session, continue_turn=continue_turn)


def _wait_for_handoff(timeout_ms: int = 60_000) -> None:
    """Wait until the Nova that started this updater has exited.

    Windows keeps a loaded ``.pyd`` locked until its process terminates, which
    is what made uv fail with "Access is denied" mid-install.
    """
    try:
        pid = int(os.environ.pop(HANDOFF_PID_ENV, ""))
    except ValueError:
        return
    if sys.platform != "win32" or pid <= 0 or pid == os.getpid():
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x00100000, wintypes.BOOL(False), pid)  # SYNCHRONIZE
        if not handle:
            return
        try:
            result = kernel32.WaitForSingleObject(handle, timeout_ms)
            if result != 0:
                message = "The previous Nova process has not exited. No update was started."
                raise UpdateBlockedError(message)
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError):
        return


def _relaunch(session_id: str | None, *, continue_turn: bool) -> int:
    """Start Nova again: ``python -m novacode_cli --continue <session>``.

    The same interpreter, so the same environment and its freshly installed
    code, with no launcher path to find. POSIX replaces this process; Windows
    cannot without returning the console to the shell (exec there is spawn and
    exit), so this process waits for the new one and passes on its exit code.
    """
    command = [sys.executable, "-P", "-m", "novacode_cli"]
    # ``-P`` keeps the working directory off sys.path so a checkout cannot
    # shadow the code the update just installed.
    if session_id:
        command += ["--continue", session_id]
    env = dict(os.environ)
    # ``execve`` keeps the PID on POSIX, while on Windows this process remains
    # alive waiting for the child. Team ownership can therefore still point at
    # this updater after a failed-but-safe coordinator shutdown.
    env[HANDOFF_PID_ENV] = str(os.getpid())
    from novacode_cli.windows_launcher import CHILD_ENV, OWNER_FILE_ENV

    if env.get(OWNER_FILE_ENV):
        env[CHILD_ENV] = "1"
    if continue_turn:
        env[CONTINUE_ENV] = "1"
    _flush_pending_terminal_input()
    for stream in (sys.stdout, sys.stderr):
        with suppress(OSError, ValueError):
            stream.flush()
    if os.name != "nt":
        os.execve(sys.executable, command, env)
    process = subprocess.Popen(command, env=env)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:  # Ctrl+C reaches both; the new Nova handles it
            continue


def _flush_pending_terminal_input() -> None:
    """Discard input buffered during the update before the resumed TUI starts."""
    try:
        if not sys.stdin.isatty():
            return
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
            kernel32.GetStdHandle.restype = wintypes.HANDLE
            kernel32.FlushConsoleInputBuffer.argtypes = [wintypes.HANDLE]
            kernel32.FlushConsoleInputBuffer.restype = wintypes.BOOL
            handle = kernel32.GetStdHandle(0xFFFFFFF6)  # STD_INPUT_HANDLE (-10)
            if not handle or handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel32.FlushConsoleInputBuffer(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            import termios

            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except (AttributeError, OSError, ValueError) as error:
        _LOGGER.warning("Could not clear pending terminal input before restart: %s", error)
