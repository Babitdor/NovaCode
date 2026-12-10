"""`/computer` for hosts that drive Nova through the shared registry (pipe mode).

The TUI and port server keep their own presentation; this one prints a single
JSON object so a host such as NovaDesk can read the phase and preview URL.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from novacode_cli.commands import CommandContext, CommandRegistry

USAGE = "Usage: /computer start|status|preview|pause|resume|stop|takeover|return|delete"
OPERATIONS = {
    "status": "status",
    "pause": "pause",
    "resume": "resume",
    "stop": "stop",
    "takeover": "takeover",
    "return": "return_control",
    "delete": "delete",
}


def concurrent_command(text: str) -> bool:
    """Whether a command frame may run beside a turn.

    Only `/computer`: its takeover and pause exist to interrupt the agent's own
    use of the VM.
    """
    return text.strip().split(maxsplit=1)[:1] == ["/computer"]


# A start can take minutes (first boot downloads the image); keep the task alive.
_starting: set[asyncio.Task] = set()


async def computer_command(args: str, session_id: str | None) -> dict:
    """Run one `/computer` action and report the computer's status."""
    from novacode_cli.computer.runtime import ComputerError, get_computer

    action = (args or "status").strip().lower()
    if action not in {*OPERATIONS, "start", "preview"}:
        return {"error": USAGE}
    try:
        computer = get_computer(session_id or "")
        if action == "start":
            task = asyncio.create_task(computer.call("start"))
            _starting.add(task)
            task.add_done_callback(_starting.discard)
            await asyncio.sleep(0)  # let the start flip the phase before we report it
            if task.done() and not task.cancelled() and task.exception():
                return {"error": str(task.exception())}
            status = await computer.call("status")
        else:
            status = await computer.call(OPERATIONS.get(action, "status"))
        if action in {"start", "preview"}:
            status = {**status, "preview_url": computer.preview_url()}
    except ComputerError as exc:
        return {"error": str(exc)}
    return status


def register_commands(registry: CommandRegistry) -> None:
    """Expose `/computer` to pipe and remote command frames."""
    from novacode_cli.config.config import console

    async def handler(ctx: CommandContext) -> bool:
        if ctx.sandbox_id:
            result = {"error": "Computer controls require a local Nova session."}
        else:
            state = ctx.session_state
            session_id = getattr(state, "session_id", None) or getattr(state, "thread_id", None)
            result = await computer_command(ctx.cmd_args or "", session_id)
        console.print(json.dumps(result), markup=False, soft_wrap=True)
        return True

    registry.register("computer", handler)
