"""NovaConnect: the phone lists, reads, stops and restarts background tasks, and sees per-session approvals."""

from __future__ import annotations

import asyncio
import json

import pytest

from novacode_cli.remote import mobile_bridge
from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.mobile_bridge import MobileBridge
from novacode_cli.shell.jobs import JobRegistry


def _call(bridge: MobileBridge, name: str, args: dict | None = None) -> tuple[object, bool]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}
    result = asyncio.run(bridge.call(body))["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> JobRegistry:
    jobs = JobRegistry()
    monkeypatch.setattr(mobile_bridge, "_jobs", lambda: jobs)
    return jobs


@pytest.fixture
def bridge() -> MobileBridge:
    return MobileBridge(BridgeConfig(RemotePlatform.MOBILE, "t" * 43, "1"), asyncio.Queue(), port=1)


def test_jobs_are_listed_running_first_with_their_logs(registry: JobRegistry, bridge: MobileBridge) -> None:
    done = registry.add("npm test", "execute")
    registry.complete(done.id, 1)
    server = registry.add("npm run dev", "execute")
    registry.append_log(server.id, "\x1b[32mready\x1b[0m on :3000\n")

    listing, error = _call(bridge, "list_jobs")
    assert not error
    assert [(j["id"], j["status"]) for j in listing["jobs"]] == [(server.task_id, "running"), (done.task_id, "failed")]
    assert listing["jobs"][1]["exitCode"] == 1
    assert _call(bridge, "list_tasks")[0]["jobs"] == 1

    logs, _ = _call(bridge, "job_logs", {"id": server.task_id})
    assert logs["output"] == "ready on :3000\n", "colour codes are stripped"


def test_stop_and_restart(registry: JobRegistry, bridge: MobileBridge) -> None:
    job = registry.add("python -m http.server", "execute")
    launched: list[str] = []
    registry.set_launcher(lambda command, _prog: launched.append(command) or registry.add(command, "execute"))

    stopped, _ = _call(bridge, "stop_job", {"id": job.task_id})
    assert stopped == {"stopped": True} and job.kill.is_set()

    restarted, error = _call(bridge, "restart_job", {"id": job.task_id})
    assert not error and launched == ["python -m http.server"] and restarted["id"] != job.task_id

    message, error = _call(bridge, "job_logs", {"id": "task_9999"})
    assert error and "gone" in message


def test_sessions_count_their_waiting_approvals(registry: JobRegistry, bridge: MobileBridge) -> None:
    del registry
    bridge._approvals["n1"] = ("cli", "Run rm?", "Approval needed", "approval")
    tasks = _call(bridge, "list_tasks")[0]["tasks"]
    assert tasks[0]["approvals"] == 1
