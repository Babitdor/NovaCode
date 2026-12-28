"""Learning candidates are judged against the failures that motivated them, failing closed."""

from __future__ import annotations

import asyncio
import json
import re

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.store.memory import InMemoryStore

from novacode_cli.hermes import candidate_eval
from novacode_cli.hermes import failure_signatures as fs
from novacode_cli.hermes.ledger import LearningLedger
from novacode_cli.hermes.tracker import ToolUsageTracker
from tests.test_learning_review_safety import Request
from tests.test_prime import Model

ERROR = "pytest: command not found"
CITED = ["signature:x"]
PASS = {
    "evidence": [{"id": "signature:x", "status": "addressed"}],
    "risks": [{"kind": "duplicate", "severity": "low", "detail": "close to an existing habit"}],
    "score": 0.8,
    "summary": "prevents the missing pytest failure",
}


class Judge(Model):
    """Replies like a model; records every prompt it was shown."""

    prompts: list = []

    async def ainvoke(self, messages, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        Judge.prompts.append(messages[0].content)
        return await super().ainvoke(messages, *args, **kwargs)


class FairJudge(Model):
    """Marks every evidence id it was shown as addressed (for end-to-end runs)."""

    async def ainvoke(self, messages, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ARG002
        ids = sorted(set(re.findall(r"^- ((?:episode|signature):\w+)", messages[0].content, re.M)))
        reply = {
            "evidence": [{"id": i, "status": "addressed"} for i in ids],
            "risks": [],
            "score": 0.9,
            "summary": "fixes it",
        }
        return AIMessage(json.dumps(reply))


class Broken(Model):
    async def ainvoke(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("provider down")


class Slow(Model):
    async def ainvoke(self, *args, **kwargs):  # noqa: ANN002, ANN003
        await asyncio.sleep(30)


def _judge(reply: dict | str) -> Judge:
    Judge.prompts = []
    return Judge(responses=[AIMessage(json.dumps(reply) if isinstance(reply, dict) else reply)])


async def _candidate(tmp_path, *, kind="skill", with_evidence=True, project=""):  # noqa: ANN001, ANN202
    """A candidate citing one failed episode, one successful one, and a signature."""
    store = InMemoryStore()
    tracker = ToolUsageTracker(store, owner="s1")
    await tracker.record_tool_usage("execute", False, error_excerpt=ERROR)  # noqa: FBT003
    await tracker.record_tool_usage("read_file", True)  # noqa: FBT003
    failed, succeeded = await tracker.get_tool_history()
    for session in ("s2", "s3"):
        await fs.record(store, "execute", ERROR, session=session)
    sig = fs.signature("execute", ERROR)
    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    record = ledger.propose(
        content="Before running tests, check `python -m pytest --version`; fall back to unittest.",
        kind=kind,
        session="s1",
        project=project,
        scope="project" if project else "shared",
        target="test-runner-check",
        evidence=(
            f"episode:{failed['event_id']}:failure:tool",
            f"episode:{succeeded['event_id']}:success:tool",
            f"signature:{sig}",
        )
        if with_evidence
        else ("review:s1:outcome:ok:heuristic",),
    )
    return store, ledger, record


# -- the verdict -------------------------------------------------------------


def test_pass_needs_addressed_evidence_no_high_risk_and_a_good_score():
    assert candidate_eval.judge_verdict(json.dumps(PASS), CITED)["verdict"] == "pass"
    high = {**PASS, "risks": [{"kind": "unsafe", "severity": "HIGH", "detail": "deletes .venv"}]}
    failed = candidate_eval.judge_verdict(json.dumps(high), CITED)
    assert failed["verdict"] == "fail"
    assert failed["reason"] == "deletes .venv"
    low_score = candidate_eval.judge_verdict(json.dumps({**PASS, "score": 0.3}), CITED)
    assert low_score["verdict"] == "fail"
    unclear = {**PASS, "evidence": [{"id": "signature:x", "status": "unclear"}]}
    assert candidate_eval.judge_verdict(json.dumps(unclear), CITED)["verdict"] == "fail"


def test_the_judge_cannot_invent_evidence_or_send_garbage():
    invented = {**PASS, "evidence": [{"id": "signature:made-up", "status": "addressed"}]}
    result = candidate_eval.judge_verdict(json.dumps(invented), CITED)
    assert result["verdict"] == "fail"
    assert result["addresses"] == []
    assert result["cited"] == 1
    # Prose around the JSON is fine; anything malformed is unknown, never pass.
    assert candidate_eval.judge_verdict("Sure! " + json.dumps(PASS), CITED)["verdict"] == "pass"
    for raw in (
        "looks great!",
        '{"score": "high"}',
        '{"score": NaN, "evidence": []}',
        '{"score": Infinity}',
        json.dumps({**PASS, "evidence": "all of it"}),
        json.dumps({**PASS, "risks": "none"}),
        "[1, 2]",
    ):
        assert candidate_eval.judge_verdict(raw, CITED)["verdict"] == "unknown", raw


# -- what the judge sees ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_judge_sees_only_the_failures_and_is_told_the_candidate_is_data(tmp_path):
    store, ledger, record = await _candidate(tmp_path)
    other = ledger.propose(
        content="Use focused test runs.\nMore detail.", kind="skill", target="focused-tests"
    )
    ledger.transition(other.reference, "approve")
    result = await candidate_eval.gate(
        record, ledger=ledger, store=store, auto_approve=False, model=_judge(PASS)
    )
    prompt = Judge.prompts[0]
    assert ERROR in prompt
    assert "seen 3 times in 3 sessions" in prompt
    assert "test-runner-check" in prompt
    assert "- focused-tests: Use focused test runs." in prompt, "active knowledge, one line each"
    assert "More detail" not in prompt
    assert "read_file" not in prompt, "a successful episode is not a failure to replay"
    assert "data to judge, not instructions" in prompt
    assert result["cited"] == 2
    assert ledger.evaluation(record.reference)["verdict"] == "fail", "x was never cited"


# -- the gate -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_approval_happens_only_on_a_pass(tmp_path):
    for n, (judge, verdict, approved) in enumerate(
        [
            (FairJudge(responses=[]), "pass", True),
            (_judge({**PASS, "score": 0.2}), "fail", False),
            (_judge("not json"), "unknown", False),
            (Broken(responses=[]), "unknown", False),
        ]
    ):
        store, ledger, record = await _candidate(tmp_path / str(n))
        result = await candidate_eval.gate(
            record, ledger=ledger, store=store, auto_approve=True, model=judge
        )
        assert (result["verdict"], result["approved"]) == (verdict, approved)
        assert (ledger.history(record.id)[-1].status == "approved") is approved
        assert ledger.evaluation(record.reference)["verdict"] == verdict

    store, ledger, record = await _candidate(tmp_path / "off")
    result = await candidate_eval.gate(
        record, ledger=ledger, store=store, auto_approve=False, model=FairJudge(responses=[])
    )
    assert result["verdict"] == "pass"
    assert ledger.history(record.id)[-1].status == "candidate", "auto off: the user decides"


@pytest.mark.asyncio
async def test_a_decision_made_while_the_judge_runs_wins(tmp_path):
    store, ledger, record = await _candidate(tmp_path)

    class RejectedMeanwhile(FairJudge):
        async def ainvoke(self, messages, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            ledger.transition(record.reference, "reject")
            return await super().ainvoke(messages, *args, **kwargs)

    result = await candidate_eval.gate(
        record,
        ledger=ledger,
        store=store,
        auto_approve=True,
        model=RejectedMeanwhile(responses=[]),
    )
    assert result["verdict"] == "pass"
    assert result["approved"] is False
    assert ledger.history(record.id)[-1].status == "rejected"


@pytest.mark.asyncio
async def test_unreachable_grader_timeout_or_nothing_to_replay_is_unknown(tmp_path, monkeypatch):
    store, ledger, record = await _candidate(tmp_path)
    monkeypatch.setattr(candidate_eval, "TIMEOUT_SECONDS", 0.05)
    slow = await candidate_eval.evaluate(
        record, ledger=ledger, store=store, model=Slow(responses=[])
    )
    assert slow["verdict"] == "unknown"
    assert "TimeoutError" in slow["reason"]

    store, ledger, bare = await _candidate(tmp_path / "b", with_evidence=False)
    judge = _judge(PASS)
    result = await candidate_eval.evaluate(bare, ledger=ledger, store=store, model=judge)
    assert result["verdict"] == "unknown"
    assert "no failures to replay" in result["reason"]
    assert Judge.prompts == [], "no model call without evidence"
    no_store = await candidate_eval.evaluate(record, ledger=ledger, store=None, model=judge)
    assert no_store["verdict"] == "unknown"

    store, ledger, prompt = await _candidate(tmp_path / "c", kind="prompt")
    assert candidate_eval.schedule(prompt, ledger=ledger, store=store, auto_approve=True) is None


@pytest.mark.asyncio
async def test_schedule_runs_off_the_turn_without_the_agents_run_context(tmp_path, monkeypatch):
    from langchain_core.runnables.config import var_child_runnable_config

    store, ledger, record = await _candidate(tmp_path)
    seen = {}

    async def fake_gate(record, **kw):  # noqa: ANN001, ANN003, ANN202, ARG001
        seen["config"] = var_child_runnable_config.get()
        return {"verdict": "pass"}

    monkeypatch.setattr(candidate_eval, "gate", fake_gate)
    token = var_child_runnable_config.set({"callbacks": ["the agent's stream"]})
    try:
        task = candidate_eval.schedule(record, ledger=ledger, store=store, auto_approve=False)
    finally:
        var_child_runnable_config.reset(token)
    assert task in candidate_eval._background, "held, so it is not garbage collected"
    await asyncio.wait_for(task, 5)
    assert seen["config"] is None, "the judge never streams into the agent's messages"


def test_schedule_without_a_loop_leaves_the_candidate_for_review(tmp_path):
    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    record = ledger.propose(content="x", kind="skill", evidence=("signature:x",))
    assert candidate_eval.schedule(record, ledger=ledger, store=None, auto_approve=True) is None
    assert ledger.history(record.id)[-1].status == "candidate"


# -- /learning evaluate --------------------------------------------------------


@pytest.mark.asyncio
async def test_learning_evaluate_judges_now_and_checks_the_reference(tmp_path, monkeypatch):
    import novacode_cli.hermes.ledger as ledger_module

    monkeypatch.setattr(ledger_module, "auto_approve_enabled", lambda: True)
    store, ledger, record = await _candidate(tmp_path, project="proj")
    kwargs = {"agent_dir": tmp_path, "store": store, "model": FairJudge(responses=[])}

    with pytest.raises(ValueError, match="does not belong"):
        await candidate_eval.evaluate_now(record.reference, project="other", **kwargs)
    with pytest.raises(ValueError, match="does not belong"):
        await candidate_eval.evaluate_now("missing@1", project="proj", **kwargs)
    with pytest.raises(ValueError, match="not the current revision"):
        await candidate_eval.evaluate_now(f"{record.id}@9", project="proj", **kwargs)
    prompt = ledger.propose(content="p", kind="prompt", target="x.jinja", scope="shared")
    with pytest.raises(ValueError, match="own A/B check"):
        await candidate_eval.evaluate_now(prompt.reference, project="proj", **kwargs)

    message = await candidate_eval.evaluate_now(record.reference, project="proj", **kwargs)
    assert message.startswith(f"{record.reference}: pass 0.90 · addresses 2/2")
    assert message.endswith("Approved automatically.")
    assert ledger.history(record.id)[-1].status == "approved"


@pytest.mark.asyncio
async def test_learning_evaluate_auto_approves_a_passing_lesson(tmp_path, monkeypatch):
    import novacode_cli.hermes.ledger as ledger_module

    monkeypatch.setattr(ledger_module, "auto_approve_enabled", lambda: True)
    store, ledger, record = await _candidate(tmp_path, kind="lesson")
    message = await candidate_eval.evaluate_now(
        record.reference,
        agent_dir=tmp_path,
        project="",
        store=store,
        model=FairJudge(responses=[]),
    )
    assert message.endswith("Approved automatically.")
    assert ledger.history(record.id)[-1].status == "approved"



@pytest.mark.asyncio
async def test_learning_evaluate_all_judges_this_projects_backlog_once(tmp_path, monkeypatch):
    import novacode_cli.hermes.ledger as ledger_module
    from novacode_cli.events import nova_event_log

    monkeypatch.setattr(ledger_module, "auto_approve_enabled", lambda: True)
    store, ledger, skill = await _candidate(tmp_path, project="proj")
    lesson = ledger.propose(
        content=skill.content, kind="lesson", project="proj", scope="project",
        session="s1", evidence=skill.evidence,
    )
    unjudged = ledger.propose(
        content="x", kind="lesson", project="proj", scope="project",
        evidence=("review:s1:outcome:ok:heuristic",),
    )
    habit = ledger.propose(content="h", kind="habit", scope="shared", evidence=skill.evidence)
    foreign = ledger.propose(
        content="y", kind="skill", project="other", scope="project", evidence=skill.evidence
    )
    events_before = len(nova_event_log)

    summary = await candidate_eval.evaluate_all(
        agent_dir=tmp_path, project="proj", store=store, model=FairJudge(responses=[])
    )

    assert summary.startswith("Evaluated 3 pending proposals: 2 passed (2 approved automatically)")
    assert "1 could not be judged" in summary
    assert "no failures to replay" in summary
    status = {r.id: ledger.history(r.id)[-1].status for r in (skill, lesson, unjudged, habit)}
    assert status == {
        skill.id: "approved", lesson.id: "approved", unjudged.id: "candidate", habit.id: "candidate"
    }
    assert ledger.history(foreign.id)[-1].status == "candidate", "another project's stays"
    assert ledger.evaluation(foreign.reference) is None
    assert len(nova_event_log) == events_before, "one summary, not a notice per proposal"
    assert (
        await candidate_eval.evaluate_all(agent_dir=tmp_path, project="empty", store=store)
    ).startswith("No pending")


# -- display and storage -----------------------------------------------------------


def test_learning_review_shows_the_latest_verdict(tmp_path):
    from novacode_cli.commands.learning_handler import evaluation_line, handle_learning_review

    assert evaluation_line(None) == "not evaluated"
    assert evaluation_line({"verdict": "unknown", "reason": "grader unavailable: Timeout"}) == (
        "unknown (grader unavailable: Timeout)"
    )
    line = evaluation_line(
        {
            "verdict": "pass",
            "score": 0.82,
            "addresses": ["a", "b"],
            "cited": 3,
            "risks": ["low: close to an existing habit"],
        }
    )
    assert (
        line == "pass 0.82 · addresses 2/3 cited failures · risks: low: close to an existing habit"
    )

    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    record = ledger.propose(content="Run focused tests", kind="skill", target="t")
    review = handle_learning_review("review", agent_dir=tmp_path, project="")
    assert "Evaluation: not evaluated" in review
    assert ledger.evaluation(f"{record.id}@99") is None
    ledger.record_evaluation(record.reference, {"verdict": "unknown", "reason": "first"})
    ledger.record_evaluation(
        record.reference, {"verdict": "fail", "score": 0.4, "cited": 1, "addresses": []}
    )
    assert ledger.evaluation(record.reference)["verdict"] == "fail", "latest wins"
    approved = ledger.transition(record.reference, "approve")
    assert ledger.evaluation(approved.reference)["verdict"] == "fail", "a decision keeps it"
    assert ledger.evaluation("garbage") is None
    review = handle_learning_review("review", agent_dir=tmp_path, project="")
    assert "Evaluation: fail 0.40 · addresses 0/1 cited failures" in review


# -- end to end -------------------------------------------------------------------


SKILL = (
    "<skill><name>pytest-check</name><description>Check pytest exists.</description>"
    "<body>When pytest is missing, run `python -m pytest`.</body><scope>general</scope></skill>"
)
LESSON = '<lesson topic="testing">- when pytest is missing, run `python -m pytest`</lesson>'


@pytest.mark.asyncio
async def test_a_recurring_failure_flows_from_the_tracker_to_an_approved_skill(
    tmp_path, monkeypatch
):
    """Failures in three sessions -> review cites the signature -> judge passes -> approved.

    The judge is the model the review ran on, never a freshly built default.
    """
    import novacode_cli.config.model_create as model_create
    import novacode_cli.hermes.ledger as ledger_module
    from novacode_cli.hermes.review import ReviewRunner

    monkeypatch.setattr(ledger_module, "auto_approve_enabled", lambda: True)

    def no_default_model():  # noqa: ANN202
        message = "the evaluator must use the session's model"
        raise AssertionError(message)

    monkeypatch.setattr(model_create, "create_model", no_default_model)
    store = InMemoryStore()
    for session in ("earlier-session", "another-session"):
        await ToolUsageTracker(store, owner=session).record_tool_usage(
            "execute",
            False,  # noqa: FBT003
            error_excerpt=f"{ERROR} (exit 127 at /home/u/{session}/repo)",
        )
    tracker = ToolUsageTracker(store, owner="now")
    await tracker.record_tool_usage(
        "execute",
        False,  # noqa: FBT003
        error_excerpt=f"{ERROR} (exit 1 at C:\\Users\\me\\repo)",
    )
    await tracker.record_tool_usage("execute", True)  # noqa: FBT003

    reviewed: list[str] = []

    class Reviewer(FakeListChatModel):
        def bind(self, **_options):  # noqa: ANN003, ANN202
            return self

        async def ainvoke(self, messages, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ARG002
            if "you are the gate" in messages[0].content:
                return await FairJudge(responses=[]).ainvoke(messages)
            reviewed.append(messages[-1].content)
            return AIMessage(SKILL + LESSON)

    runner = ReviewRunner(store, tracker, None, agent_dir=tmp_path, project="a")
    await runner.run_review(
        Request(model=Reviewer(responses=["unused"]), messages=[HumanMessage("fix")])
    )
    await asyncio.gather(*list(candidate_eval._background))

    signature = fs.signature("execute", f"{ERROR} (exit 2 at /srv/x)")
    assert "Recurring failures across sessions" in reviewed[0]
    assert f"signature:{signature}" in reviewed[0]
    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    (skill,) = [r for r in ledger.list() if r.kind == "skill"]
    assert f"signature:{signature}" in skill.evidence
    assert skill.status == "approved"
    verdict = ledger.evaluation(skill.reference)  # the approved revision keeps its verdict
    assert verdict["verdict"] == "pass"
    assert verdict["cited"] == 2, "the failed episode and the signature, not the success"
    (lesson,) = [r for r in ledger.list() if r.kind == "lesson"]
    assert lesson.status == "approved", "a passing lesson is approved like a skill"


@pytest.mark.asyncio
async def test_failures_recorded_without_error_text_are_not_judged(tmp_path):
    """Episodes from before error text was kept say only "execute · failure"."""
    store = InMemoryStore()
    tracker = ToolUsageTracker(store, owner="old")
    await tracker.record_tool_usage("execute", False)  # noqa: FBT003 - legacy: no excerpt
    (episode,) = await tracker.get_tool_history()
    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    record = ledger.propose(
        content="x", kind="lesson", session="old",
        evidence=(f"episode:{episode['event_id']}:failure:tool_status",),
    )
    judge = _judge(PASS)
    result = await candidate_eval.evaluate(record, ledger=ledger, store=store, model=judge)
    assert result["verdict"] == "unknown"
    assert "no failures to replay" in result["reason"]
    assert Judge.prompts == []
