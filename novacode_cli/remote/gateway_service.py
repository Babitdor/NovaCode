"""``nova gateway install|start|stop|status|logs|uninstall``: run the gateway at login.

Each platform's own service manager keeps ``nova --gateway`` running: a logon
Scheduled Task on Windows, a systemd user unit on Linux, a LaunchAgent on
macOS. The gateway records itself in ``~/.nova/gateway.json`` while it runs,
which is how ``status`` and ``stop`` find it and how a second gateway is
refused (two would compete for the same chat bots).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

NAME = "NovaGateway"
LABEL = "ai.nova.gateway"
#: Seconds a recorded start time may differ from the process's before the PID counts as reused.
_START_TOLERANCE = 2


def nova_home() -> Path:
    """Nova's per-user folder."""
    return Path.home() / ".nova"


def log_path() -> Path:
    """Where the service writes the gateway's output."""
    return nova_home() / "gateway.log"


def pid_path() -> Path:
    """The running gateway's record."""
    return nova_home() / "gateway.json"


def nova_command() -> list[str]:
    """How a service starts Nova: the installed ``nova`` script, else this interpreter."""
    exe = shutil.which("nova")
    return [exe, "--gateway"] if exe else [sys.executable, "-m", "novacode_cli", "--gateway"]


def _quote_win(arg: str) -> str:
    return f'"{arg}"' if " " in arg or not arg else arg


def service_files(system: str, cwd: Path, command: list[str], home: Path) -> dict[Path, str]:
    """The files that register the gateway with ``system``'s service manager."""
    log = home / ".nova" / "gateway.log"
    if system == "win32":
        folder = home / ".nova" / "gateway"
        start = folder / "start.cmd"
        line = " ".join(_quote_win(a) for a in command)
        return {
            start: f'@echo off\r\ncd /d "{cwd}"\r\n{line} >> "{log}" 2>&1\r\n',
            # wscript runs the script with no console window.
            folder / "start.vbs": f'CreateObject("WScript.Shell").Run """{start}""", 0, False\r\n',
        }
    if system == "darwin":
        args = "".join(f"\n    <string>{a}</string>" for a in command)
        return {
            home
            / "Library"
            / "LaunchAgents"
            / f"{LABEL}.plist": f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>{args}
  </array>
  <key>WorkingDirectory</key><string>{cwd}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""
        }
    exec_start = " ".join(shlex.quote(a) for a in command)
    return {
        home / ".config" / "systemd" / "user" / "nova-gateway.service": f"""[Unit]
Description=Nova gateway (chat bridges and cron)
After=network-online.target

[Service]
WorkingDirectory={cwd}
ExecStart={exec_start}
Restart=on-failure
RestartSec=10
StandardOutput=append:{log}
StandardError=append:{log}

[Install]
WantedBy=default.target
"""
    }


def service_commands(system: str, action: str, files: dict[Path, str]) -> list[list[str]]:
    """The service-manager commands for one action (``stop`` on Windows uses the PID)."""
    if system == "win32":
        vbs = next(p for p in files if p.suffix == ".vbs")
        return {
            "install": [
                [
                    "schtasks",
                    "/create",
                    "/sc",
                    "onlogon",
                    "/tn",
                    NAME,
                    "/tr",
                    f'wscript.exe "{vbs}"',
                    "/f",
                ],
                ["schtasks", "/run", "/tn", NAME],
            ],
            "start": [["schtasks", "/run", "/tn", NAME]],
            "uninstall": [["schtasks", "/delete", "/tn", NAME, "/f"]],
        }.get(action, [])
    if system == "darwin":
        plist = str(next(iter(files)))
        return {
            "install": [["launchctl", "load", "-w", plist]],
            "start": [["launchctl", "load", plist]],
            "stop": [["launchctl", "unload", plist]],
            "uninstall": [["launchctl", "unload", "-w", plist]],
        }.get(action, [])
    unit = "nova-gateway.service"
    return {
        "install": [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", unit],
        ],
        "start": [["systemctl", "--user", "start", unit]],
        "stop": [["systemctl", "--user", "stop", unit]],
        "uninstall": [
            ["systemctl", "--user", "disable", "--now", unit],
            ["systemctl", "--user", "daemon-reload"],
        ],
    }.get(action, [])


# -- the running gateway's record ------------------------------------------------


def running() -> dict[str, Any] | None:
    """The live gateway's record, or None (a stale record is ignored)."""
    import psutil

    try:
        info = json.loads(pid_path().read_text(encoding="utf-8"))
        pid = int(info["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if pid == os.getpid() or not psutil.pid_exists(pid):
        return None
    try:
        if (
            abs(psutil.Process(pid).create_time() - float(info.get("created", 0)))
            > _START_TOLERANCE
        ):
            return None  # the PID was reused by another program
    except (psutil.Error, ValueError):
        return None
    return info


def claim(cwd: Path) -> dict[str, Any] | None:
    """Record this process as the gateway; returns the other live gateway instead, if any."""
    import psutil

    other = running()
    if other is not None:
        return other
    pid_path().parent.mkdir(parents=True, exist_ok=True)
    pid_path().write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "created": psutil.Process().create_time(),
                "cwd": str(cwd),
                "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        ),
        encoding="utf-8",
    )
    return None


def release() -> None:
    """Forget this process's record (only if it is still ours)."""
    try:
        if json.loads(pid_path().read_text(encoding="utf-8")).get("pid") == os.getpid():
            pid_path().unlink()
    except (OSError, ValueError, AttributeError):
        pass


def _stop_process(info: dict[str, Any]) -> None:
    import psutil

    try:
        process = psutil.Process(int(info["pid"]))
        for child in process.children(recursive=True):
            child.terminate()
        process.terminate()
        process.wait(timeout=10)
    except psutil.TimeoutExpired:
        process.kill()
    except psutil.Error:
        pass


# -- the command -------------------------------------------------------------------


def main(action: str, *, extra: list[str] | None = None, cwd: Path | None = None, out=print) -> int:
    """Run one ``nova gateway`` action; returns the exit code."""
    if action == "pair":
        from novacode_cli.remote import pairing

        out(pairing.command(extra or []))
        return 0
    system = sys.platform if sys.platform in {"win32", "darwin"} else "linux"
    cwd = (cwd or Path.cwd()).resolve()
    files = service_files(system, cwd, nova_command(), Path.home())
    installed = all(path.exists() for path in files)

    if action == "status":
        info = running()
        out(f"Service: {'installed' if installed else 'not installed'}")
        if info:
            out(f"Gateway: running (pid {info['pid']}) in {info.get('cwd')}")
            out(f"Since: {info.get('started')}")
        else:
            out("Gateway: not running")
        out(f"Log: {log_path()}")
        return 0
    if action == "logs":
        try:
            lines = log_path().read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            out(f"No log yet at {log_path()}")
            return 0
        out("\n".join(lines[-60:]))
        return 0
    if action in {"start", "stop", "uninstall"} and not installed:
        if action == "stop" and (info := running()):
            _stop_process(info)
            out("Gateway stopped.")
            return 0
        out("The gateway service is not installed. Run: nova gateway install")
        return 1
    if action == "install":
        if running():
            out("A gateway is already running; stop it first: nova gateway stop")
            return 1
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        log_path().parent.mkdir(parents=True, exist_ok=True)

    if action in {"stop", "uninstall"} and system == "win32" and (info := running()):
        _stop_process(info)
    for command in service_commands(system, action, files):
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            out(f"{' '.join(command[:2])} failed: {detail}")
            return 1
    if action == "uninstall":
        for path in files:
            path.unlink(missing_ok=True)

    out(
        {
            "install": f"Installed: the gateway starts at login in {cwd}.\n"
            f"Log: {log_path()}  (nova gateway logs)",
            "start": "Gateway started.",
            "stop": "Gateway stopped.",
            "uninstall": "Uninstalled: the gateway no longer starts at login.",
        }[action]
    )
    return 0
