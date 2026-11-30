"""Two failure classes from a live trace: pending resources and undefined args."""

from __future__ import annotations

import json

import pytest

from novacode_cli.agents.code_mode import _recovery_hint
from novacode_cli.agents.code_runtime import _Registry, run_script


def _failed_outcome(tool: str = "execute") -> list[dict]:
    return [{"step": 1, "status": "failed", "dispatched": True, "tool_name": tool}]


def test_pending_ci_run_gets_a_wait_hint_not_side_effect_boilerplate():
    """The trace's first failure: fetching logs for a run that is still going."""
    exc = ValueError(
        "run 46199606907 is still in progress; logs will be available when it is complete"
    )
    hint = _recovery_hint(exc, _failed_outcome(), omitted=False)
    assert "does not exist YET" in hint
    assert "in progress" in hint
    assert "wait" in hint.lower() or "watch" in hint.lower() or "poll" in hint
    assert "Completed side effects remain in place" not in hint


@pytest.mark.parametrize(
    "message",
    [
        "run 123 is still in progress",
        "deployment is still running",
        "job has not completed",
        "no logs available yet",
        "the build is pending",
    ],
)
def test_pending_resource_phrasings_are_recognized(message: str):
    assert "does not exist YET" in _recovery_hint(
        ValueError(message), _failed_outcome(), omitted=False
    )


def test_ordinary_failure_keeps_the_side_effect_hint():
    hint = _recovery_hint(
        ValueError("Command failed with exit code 1"), _failed_outcome(), omitted=False
    )
    assert "Completed side effects remain in place" in hint


def _refused_edit() -> list[dict]:
    return [
        {
            "step": 1,
            "status": "failed",
            "dispatched": True,
            "tool_name": "edit_file",
            "error": {
                "kind": "tool_error",
                "type": "ValueError",
                "message": "Error: String not found in file: 'foo'",
            },
        }
    ]


def test_a_refused_edit_does_not_claim_side_effects():
    """The edit never matched, so the file is byte-identical.

    The live trace showed the generic "completed side effects remain in place"
    for exactly this: the model was told to verify state it had never changed.
    """
    hint = _recovery_hint(
        ValueError("Error: String not found in file: 'foo'"), _refused_edit(), omitted=False
    )
    assert "Completed side effects remain in place" not in hint
    assert "refused before changing anything" in hint


def test_a_write_that_may_have_landed_keeps_the_side_effect_hint():
    """A write that failed for another reason may have written before failing."""
    outcomes = [
        {
            "step": 1,
            "status": "failed",
            "dispatched": True,
            "tool_name": "write_file",
            "error": {"kind": "tool_error", "message": "Permission denied"},
        }
    ]
    hint = _recovery_hint(ValueError("Permission denied"), outcomes, omitted=False)
    assert "Completed side effects remain in place" in hint


def test_undefined_argument_gets_a_stale_variable_hint():
    """The trace's second failure: a TypeError deep inside a tool call."""
    exc = ValueError("TypeError: cannot read property 'trim' of undefined")
    hint = _recovery_hint(exc, _failed_outcome(), omitted=False)
    assert "undefined" in hint
    assert "previous eval" in hint
    assert "do not retry the identical call" in hint


async def test_undefined_arguments_are_rejected_at_the_call_site():
    """JSON.stringify drops undefined values, so the host used to receive an
    empty object and the tool crashed far from the mistake. The bridge now
    refuses the call and names the offending argument.
    """
    dispatched: list[dict] = []

    async def dispatch(raw: str) -> str:
        dispatched.append(json.loads(raw))
        return json.dumps({"ok": True})

    registry = _Registry(
        memory_limit=8 * 1024 * 1024,
        timeout=5,
        capture_console=True,
        max_stdout_chars=12000,
        subagents_enabled=False,
    )
    _, error = await run_script(
        """
const missing = undefined;
await tools.call('read_file', {file_path: missing, offset: 0});
""",
        dispatch,
        cpu_timeout=5,
        wall_timeout=10,
        memory_limit=8 * 1024 * 1024,
        registry=registry,
        thread="t-undefined",
        expression=True,
    )
    assert error is not None, "the call must not reach the host"
    assert "file_path" in error, "the message names the offending argument"
    assert "undefined" in error
    assert not dispatched, "no dispatch should have happened"


async def test_defined_arguments_still_dispatch():
    dispatched: list[dict] = []

    async def dispatch(raw: str) -> str:
        dispatched.append(json.loads(raw))
        return json.dumps({"ok": True})

    registry = _Registry(
        memory_limit=8 * 1024 * 1024,
        timeout=5,
        capture_console=True,
        max_stdout_chars=12000,
        subagents_enabled=False,
    )
    _, error = await run_script(
        "await tools.call('read_file', {file_path: '/x.md', offset: 0});",
        dispatch,
        cpu_timeout=5,
        wall_timeout=10,
        memory_limit=8 * 1024 * 1024,
        registry=registry,
        thread="t-defined",
        expression=True,
    )
    assert error is None
    assert dispatched
    assert dispatched[0]["arguments"]["file_path"] == "/x.md"


@pytest.mark.parametrize("tool", ["execute", "bash", "shell", "MCPTool"])
def test_a_shell_failure_mentioning_appears_keeps_the_side_effect_hint(tool: str):
    """Words that mark a refused edit prove nothing in a command's own output.

    ``git push`` can fail with "remote appears to be unreachable" after it has
    already done part of its work; telling the model "no state changed, retry"
    invites a replay of a command that may have run.
    """
    outcomes = [
        {
            "step": 1,
            "status": "failed",
            "dispatched": True,
            "tool_name": tool,
            "error": {"kind": "tool_error", "message": "remote appears to be unreachable"},
        }
    ]
    hint = _recovery_hint(ValueError("remote appears to be unreachable"), outcomes, omitted=False)
    assert "Completed side effects remain in place" in hint
    assert "no state changed" not in hint


@pytest.mark.parametrize(
    "message",
    [
        "Error: String 'x' appears multiple times. Use replace_all=True to replace all occurrences.",
        "Error: String 'x' appears 3 times in file. Use replace_all=True to replace all occurrences.",
    ],
)
def test_an_ambiguous_edit_is_still_known_to_have_changed_nothing(message: str):
    outcomes = [
        {
            "step": 1,
            "status": "failed",
            "dispatched": True,
            "tool_name": "edit_file",
            "error": {"kind": "tool_error", "message": message},
        }
    ]
    hint = _recovery_hint(ValueError(message), outcomes, omitted=False)
    assert "refused before changing anything" in hint


async def _dispatch_counts(code: str) -> tuple[int, str | None]:
    """Run ``code`` as an eval snippet; return how many host calls it made, and its error."""
    calls: list[str] = []

    async def dispatch(raw: str) -> str:
        calls.append(raw)
        return json.dumps("ok")

    _result, error = await run_script(
        code,
        dispatch,
        cpu_timeout=2,
        wall_timeout=20,
        memory_limit=64 * 1024 * 1024,
        thread="retry-guard",
        expression=True,
    )
    return len(calls), error


async def test_a_syntax_error_after_a_host_call_is_not_replayed():
    """A runtime SyntaxError can read exactly like a parse error ("Unexpected token").

    The wrapped retry assumes the snippet never ran. After a host call has gone
    out that is false, and re-running it repeats the write.
    """
    code = "await tools.call('write_file', {file_path:'/a', content:'x'}); new Function('}')()"
    count, error = await _dispatch_counts(code)
    assert error is not None and "SyntaxError" in error
    assert count == 1, f"the snippet's host call was replayed ({count} calls)"


async def test_a_real_parse_error_with_no_host_calls_is_still_retried():
    """A top-level `return` never runs, so the wrapped retry is safe and succeeds."""
    count, error = await _dispatch_counts("await tools.call('read_file', {file_path:'/a'}); return 5")
    assert error is None
    assert count == 1
