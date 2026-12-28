"""Evaluate a learning candidate against the failures that motivated it.

Candidates (skills, lessons) used to reach ``/learning review``, or be approved
at once when ``/learning auto`` is on, with nothing testing them. This module is
the gate: before a candidate can be auto-approved, a judge replays the evidence
it cites (the failing episodes and recurring failure signatures) and checks the
candidate against the active knowledge of the same kind:

* does it address the cited failures?
* does it contradict or duplicate something active, overreach, or invent APIs?

The original user request is not stored with an episode, so the task itself
cannot be re-run; the replay is of the *evidence*, judged by a model, at
proposal time (before the episode window evicts it).

**Fails closed**: a model, parse or timeout error is ``unknown``, and only
``pass`` may auto-approve. (The inline verifier fails open; a gate must not.)
Prompt candidates are skipped: ``prompt_evolution.py`` already A/B tests them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    from langgraph.store.base import BaseStore

    from novacode_cli.hermes.ledger import LearningLedger, LearningRecord

logger = logging.getLogger("nova.hermes.candidate_eval")

PASS_SCORE = 0.6
TIMEOUT_SECONDS = 120.0
EVALUATED_KINDS = frozenset({"skill", "lesson", "memory"})
#: Kinds a passing verdict may approve when /learning auto is on.
AUTO_APPROVED_KINDS = frozenset({"skill", "lesson"})
#: The judge sees at most this many episodes and signatures; a review window
#: can cite dozens, and the failures are what matter.
_MAX_EVIDENCE = 10
#: Judges running at once for /learning evaluate all: a backlog of hundreds
#: must neither flood the provider nor queue behind one slow call.
_BATCH_CONCURRENCY = 4
_background: set[asyncio.Task] = set()


def _unknown(reason: str) -> dict[str, Any]:
    return {
        "verdict": "unknown",
        "score": 0.0,
        "addresses": [],
        "cited": 0,
        "risks": [],
        "reason": reason,
        "at": time.time(),
    }


def judge_verdict(raw: str, cited: list[str]) -> dict[str, Any]:
    """Turn the judge's reply into a verdict; anything malformed is ``unknown``.

    ``cited`` are the evidence ids the judge was shown: an id it invents is not
    counted as addressed.
    """
    match = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not match:
        return _unknown("the judge returned no JSON")
    try:
        data = json.loads(match.group(0))
        evidence = data.get("evidence") or []
        risks = data.get("risks") or []
        score = float(data.get("score"))
        if not math.isfinite(score) or not isinstance(evidence, list):
            raise ValueError
        if not isinstance(risks, list):
            raise TypeError
    except (ValueError, TypeError, AttributeError):
        return _unknown("the judge returned malformed JSON")
    shown = set(cited)
    addressed = sorted(
        {
            str(item.get("id"))
            for item in evidence
            if isinstance(item, dict)
            and item.get("status") == "addressed"
            and str(item.get("id")) in shown
        }
    )
    risks = [r for r in risks if isinstance(r, dict)]
    severe = [
        str(r.get("detail") or r.get("kind"))
        for r in risks
        if str(r.get("severity", "")).lower() == "high"
    ]
    verdict = "pass" if addressed and not severe and score >= PASS_SCORE else "fail"
    return {
        "verdict": verdict,
        "score": round(max(0.0, min(1.0, score)), 2),
        "addresses": addressed,
        "cited": len(shown),
        "risks": [f"{r.get('severity', '?')}: {r.get('detail') or r.get('kind')}" for r in risks],
        "reason": "; ".join(severe) or str(data.get("summary") or "")[:300],
        "at": time.time(),
    }


async def _evidence(
    record: LearningRecord, store: BaseStore | None
) -> tuple[list[dict], list[dict]]:
    """Resolve ``episode:`` and ``signature:`` evidence into the failures they name."""
    from novacode_cli.hermes import failure_signatures

    if store is None:
        return [], []
    episode_ids = {e.split(":")[1] for e in record.evidence if e.startswith("episode:")}
    signature_ids = [e.split(":", 1)[1] for e in record.evidence if e.startswith("signature:")]
    episodes: list[dict] = []
    if episode_ids and record.session:
        item = await store.aget(("nova", record.session, "tool_history"), "history")
        value = item.value if item is not None and isinstance(item.value, dict) else {}
        episodes = [
            e
            for e in value.get("entries", [])
            # A review cites its whole window; only the failures motivate a fix,
            # and only a failure with its error text can be replayed (episodes
            # recorded before error text was kept say just "execute · failure").
            if e.get("event_id") in episode_ids and not e.get("success", True) and e.get("error")
        ][-_MAX_EVIDENCE:]
    signatures = await failure_signatures.lookup(store, signature_ids[:_MAX_EVIDENCE])
    return episodes, signatures


def _active(ledger: LearningLedger, record: LearningRecord) -> list[str]:
    try:
        # This project's and shared knowledge; approved counts too, it goes live next turn.
        current = ledger.list(project=record.project)
    except Exception:  # noqa: BLE001
        return []
    return [
        f"- {r.target or r.id}: {(r.content.strip().splitlines() or [''])[0][:160]}"
        for r in current
        if r.status in {"approved", "applied"} and r.kind == record.kind and r.id != record.id
    ][:30]


async def evaluate(
    record: LearningRecord,
    *,
    ledger: LearningLedger,
    store: BaseStore | None,
    model: Any = None,  # noqa: ANN401 - any LangChain chat model
) -> dict[str, Any]:
    """Judge one candidate; never raises."""
    if record.kind not in EVALUATED_KINDS:
        return _unknown(f"{record.kind} candidates are not evaluated here")
    try:
        from langchain_core.messages import HumanMessage

        from novacode_cli.prompts import render_template

        episodes, signatures = await _evidence(record, store)
        if not episodes and not signatures:
            # Nothing to replay (heuristic or free-text evidence, or the episodes
            # were already evicted): say so rather than calling it a failure.
            return _unknown("no failures to replay")
        cited = [f"episode:{e['event_id']}" for e in episodes] + [
            f"signature:{s['id']}" for s in signatures
        ]
        prompt = render_template(
            "candidate_eval.jinja",
            kind=record.kind,
            target=record.target or record.id,
            content=record.content[:8000],
            applicability=record.applicability,
            episodes=episodes,
            signatures=signatures,
            active=await asyncio.to_thread(_active, ledger, record),
        )
        if model is None:
            from novacode_cli.config.model_create import create_model

            model = await asyncio.to_thread(create_model)
        response = await asyncio.wait_for(
            model.ainvoke(
                [HumanMessage(content=prompt)],
                config={
                    "run_name": "nova_candidate_eval",
                    "tags": ["nova", "hermes", "candidate_eval"],
                    "metadata": {"nova_oob": True},
                },
            ),
            TIMEOUT_SECONDS,
        )
        raw = getattr(response, "content", "")
        return judge_verdict(raw if isinstance(raw, str) else str(raw), cited)
    except Exception as exc:  # noqa: BLE001 - a broken grader is "unknown", never "pass"
        logger.info("Candidate evaluation unavailable: %s", exc)
        return _unknown(f"grader unavailable: {type(exc).__name__}")


def _event(record: LearningRecord, result: dict[str, Any], *, approved: bool) -> None:
    from novacode_cli.events import cap_event_log, nova_event_log

    verdict = result["verdict"]
    icon, color = {"pass": ("✓", "green"), "fail": ("✗", "yellow")}.get(verdict, ("?", "dim"))
    action = "approved automatically" if approved else "waiting in /learning review"
    try:
        nova_event_log.append(
            (
                "nova_candidate_evaluated",
                icon,
                color,
                f"{record.kind} {record.target or record.id}: {verdict} · {action}",
            )
        )
        cap_event_log()
    except Exception:  # noqa: BLE001
        logger.debug("candidate evaluation event not surfaced", exc_info=True)


def _store_verdict(
    ledger: LearningLedger, record: LearningRecord, result: dict[str, Any], *, auto_approve: bool
) -> bool:
    """Record the verdict; approve only a pass, only when allowed."""
    ledger.record_evaluation(record.reference, result)
    if not (auto_approve and result["verdict"] == "pass"):
        return False
    # The user may have decided, or a newer revision superseded it, while the
    # judge ran: transition() fails closed on a stale reference.
    ledger.transition(record.reference, "approve")
    return True


async def gate(
    record: LearningRecord,
    *,
    ledger: LearningLedger,
    store: BaseStore | None,
    auto_approve: bool,
    model: Any = None,  # noqa: ANN401 - any LangChain chat model
    announce: bool = True,
) -> dict[str, Any]:
    """Evaluate, store the verdict, and approve only a ``pass`` when auto-approval is on.

    ``announce=False`` skips the per-candidate notice; a batch reports once.
    """
    result = await evaluate(record, ledger=ledger, store=store, model=model)
    approved = False
    try:
        approved = await asyncio.to_thread(
            _store_verdict, ledger, record, result, auto_approve=auto_approve
        )
    except Exception:  # noqa: BLE001 - the candidate simply stays for human review
        logger.warning("Could not store or apply a candidate evaluation", exc_info=True)
    result["approved"] = approved
    if announce:
        _event(record, result, approved=approved)
    return result


def schedule(
    record: LearningRecord,
    *,
    ledger: LearningLedger,
    store: BaseStore | None,
    auto_approve: bool,
    model: Any = None,  # noqa: ANN401 - any LangChain chat model
) -> asyncio.Task | None:
    """Evaluate a staged candidate in the background; the turn never waits.

    Pass the model the session runs on: ``create_model()`` reads only the saved
    default and silently falls back to another provider when it is unusable.

    Call from the event loop (not a worker thread). Proposals are staged with
    ``auto_approve=False``; approval, when allowed, waits for a passing verdict.
    A candidate whose evaluation never ran (the process exited first) shows as
    "not evaluated" and can be judged later with ``/learning evaluate``.
    """
    if record.kind not in EVALUATED_KINDS:
        return None

    async def run() -> None:
        # Its own run: inheriting the caller's LangChain context would stream the
        # judge's output into the agent's messages.
        from langchain_core.runnables.config import var_child_runnable_config

        var_child_runnable_config.set(None)
        await gate(record, ledger=ledger, store=store, auto_approve=auto_approve, model=model)

    try:
        task = asyncio.get_running_loop().create_task(run(), name=f"nova-eval-{record.id}")
    except RuntimeError:  # no running loop: it simply stays for human review
        logger.debug("No event loop to evaluate %s; left for review", record.reference)
        return None
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def evaluate_now(
    reference: str,
    *,
    agent_dir: Path,
    project: str,
    store: BaseStore | None = None,
    model: Any = None,  # noqa: ANN401 - any LangChain chat model
) -> str:
    """``/learning evaluate <id@revision>``: judge one candidate now and report.

    Same gate as the background path, so with ``/learning auto`` on a pending
    pass is approved. Raises ``ValueError`` for an unknown, foreign, stale or
    unevaluable reference.
    """
    from novacode_cli.commands.learning_handler import evaluation_line
    from novacode_cli.hermes.ledger import LearningLedger, auto_approve_enabled

    ledger = LearningLedger(agent_dir / "learning.sqlite3")
    identity, _, revision = reference.partition("@")
    history = await asyncio.to_thread(ledger.history, identity)
    if not history or (history[-1].scope == "project" and history[-1].project != project):
        msg = "Proposal does not belong to this project"
        raise ValueError(msg)
    record = history[-1]
    if revision != str(record.revision):
        msg = f"{reference} is not the current revision ({record.reference})"
        raise ValueError(msg)
    if record.kind not in EVALUATED_KINDS:
        msg = f"{record.kind} proposals have their own A/B check; nothing to evaluate here"
        raise ValueError(msg)
    if store is None:
        from novacode_cli.memory.store import get_async_durable_store

        store = await get_async_durable_store()
    auto = (
        record.status == "candidate"
        and record.kind in AUTO_APPROVED_KINDS
        and auto_approve_enabled()
    )
    result = await gate(record, ledger=ledger, store=store, auto_approve=auto, model=model)
    suffix = " Approved automatically." if result.get("approved") else ""
    return f"{record.reference}: {evaluation_line(result)}.{suffix}"


async def evaluate_all(
    *,
    agent_dir: Path,
    project: str,
    store: BaseStore | None = None,
    model: Any = None,  # noqa: ANN401 - any LangChain chat model
) -> str:
    """``/learning evaluate all``: judge every pending skill and lesson of this project once.

    Same gate as a single evaluation, so with ``/learning auto`` on each pass is
    approved. Candidates of other projects are left for a session in that project.
    """
    from collections import Counter

    from novacode_cli.hermes.ledger import LearningLedger, auto_approve_enabled

    ledger = LearningLedger(agent_dir / "learning.sqlite3")
    pending = [
        record
        for record in await asyncio.to_thread(ledger.list, project=project)
        if record.status == "candidate" and record.kind in EVALUATED_KINDS
    ]
    if not pending:
        return "No pending skills or lessons to evaluate in this project."
    if store is None:
        from novacode_cli.memory.store import get_async_durable_store

        store = await get_async_durable_store()
    if model is None:  # one model for the whole batch, not one per candidate
        from novacode_cli.config.model_create import create_model

        model = await asyncio.to_thread(create_model)
    auto = auto_approve_enabled()
    limit = asyncio.Semaphore(_BATCH_CONCURRENCY)

    async def judge(record: LearningRecord) -> dict[str, Any]:
        async with limit:
            return await gate(
                record,
                ledger=ledger,
                store=store,
                auto_approve=auto and record.kind in AUTO_APPROVED_KINDS,
                model=model,
                announce=False,
            )

    results = await asyncio.gather(*(judge(record) for record in pending))
    verdicts = Counter(result["verdict"] for result in results)
    approved = sum(1 for result in results if result.get("approved"))
    summary = (
        f"Evaluated {len(results)} pending proposals: {verdicts['pass']} passed "
        f"({approved} approved automatically), {verdicts['fail']} failed, "
        f"{verdicts['unknown']} could not be judged."
    )
    reasons = Counter(r["reason"] for r in results if r["verdict"] == "unknown")
    if reasons:
        reason, count = reasons.most_common(1)[0]
        summary += f" Most common reason: {reason} ({count})."
    return summary
