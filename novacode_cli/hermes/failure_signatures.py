"""Cross-session failure signatures: one weakness, seen across many sessions.

Episodes (``tracker.py``) are per session and capped, so the same failure in five
sessions looks like five unrelated events and no candidate can cite it as one
pattern. This module normalizes a failed tool call's error text into a stable
signature and keeps a bounded, cross-session index of them in the store:

    ("nova", "failure_signatures") / "index" ->
        {"items": {sig_id: {"id", "tool", "example", "count",
                            "sessions", "first_seen", "last_seen"}}}

The review engine reads :func:`recurring` so its proposals target what keeps
going wrong, and cites ``signature:<id>`` as evidence; the candidate evaluator
(``candidate_eval.py``) resolves those ids back to examples. Best-effort
throughout: recording never raises into the agent's turn.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import weakref
from typing import TYPE_CHECKING, Any

from novacode_cli.session.history_export import redact

if TYPE_CHECKING:
    from langgraph.store.base import BaseStore

logger = logging.getLogger("nova.hermes.failure_signatures")

NAMESPACE = ("nova", "failure_signatures")
_KEY = "index"
#: The index is bounded; the least recurring, least recent signatures go first.
MAX_SIGNATURES = 500
_MAX_SESSIONS = 20
_MAX_EXAMPLE = 300

_NORMALIZERS = (
    (re.compile(r"(?:[A-Za-z]:)?[\\/](?:[\w.\- ]+[\\/])*[\w.\-]+"), "<path>"),
    (
        re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
        "<uuid>",
    ),
    (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"(['\"`]).*?\1"), "<value>"),
    (re.compile(r"\d+(?:\.\d+)?"), "<n>"),
    (re.compile(r"\s+"), " "),
)


# One writer at a time per event loop: Team mode runs several agents (and
# trackers) in one process, and the index is a single read-modify-write key.
# ponytail: another Nova process can still interleave a write (the store is one
# SQLite file) and lose a count; counts rank failures, they are not an audit.
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


def clean(excerpt: str) -> str:
    """The stored form of an error: token-shaped secrets masked, length capped."""
    return redact((excerpt or "").strip())[:_MAX_EXAMPLE]


def normalize(excerpt: str) -> str:
    """Strip what differs between occurrences of the same failure (paths, ids, numbers)."""
    text = (clean(excerpt).splitlines() or [""])[0]
    for pattern, replacement in _NORMALIZERS:
        text = pattern.sub(replacement, text)
    return text.strip().lower()[:200]


def signature(tool: str, excerpt: str) -> str:
    """A stable id for "this tool failing this way"."""
    return hashlib.sha1(f"{tool}\0{normalize(excerpt)}".encode()).hexdigest()[:12]  # noqa: S324 - an id, not a secret


async def _load(store: BaseStore) -> dict[str, dict[str, Any]]:
    item = await store.aget(NAMESPACE, _KEY)
    value = item.value if item is not None and isinstance(item.value, dict) else {}
    items = value.get("items")
    return items if isinstance(items, dict) else {}


async def record(store: BaseStore, tool: str, excerpt: str | None, *, session: str) -> str | None:
    """Count one failure under its signature. Returns the id, or None when there is no text."""
    if not excerpt or not excerpt.strip():
        return None
    try:
        async with _lock():
            return await _upsert(store, tool, excerpt, session)
    except Exception:  # noqa: BLE001 - attribution must never break the turn
        logger.debug("Could not record failure signature", exc_info=True)
        return None


async def _upsert(store: BaseStore, tool: str, excerpt: str, session: str) -> str:
    items = await _load(store)
    sig = signature(tool, excerpt)
    now = time.time()
    entry = items.get(sig) or {
        "id": sig,
        "tool": tool,
        "example": clean(excerpt),
        "count": 0,
        "sessions": [],
        "first_seen": now,
    }
    entry["count"] = int(entry.get("count", 0)) + 1
    entry["last_seen"] = now
    sessions = [s for s in entry.get("sessions", []) if s != session] + [session]
    entry["sessions"] = sessions[-_MAX_SESSIONS:]
    items[sig] = entry
    if len(items) > MAX_SIGNATURES:
        # Least recently seen goes first: a pattern that keeps recurring keeps
        # being seen, and a new failure always gets a chance to build a count.
        recent = sorted(items.values(), key=lambda e: e.get("last_seen", 0), reverse=True)
        items = {e["id"]: e for e in recent[:MAX_SIGNATURES]}
    await store.aput(NAMESPACE, _KEY, {"items": items})
    return sig


async def recurring(
    store: BaseStore, *, min_count: int = 3, min_sessions: int = 2, limit: int = 10
) -> list[dict[str, Any]]:
    """Failures that keep happening across sessions, most frequent first."""
    try:
        items = await _load(store)
    except Exception:  # noqa: BLE001
        return []
    hits = [
        e
        for e in items.values()
        if int(e.get("count", 0)) >= min_count and len(e.get("sessions", [])) >= min_sessions
    ]
    return sorted(hits, key=lambda e: (e["count"], e["last_seen"]), reverse=True)[:limit]


async def lookup(store: BaseStore, ids: list[str]) -> list[dict[str, Any]]:
    """Resolve ``signature:<id>`` evidence back to entries (unknown ids are skipped)."""
    try:
        items = await _load(store)
    except Exception:  # noqa: BLE001
        return []
    return [items[i] for i in ids if i in items]


def describe(entries: list[dict[str, Any]]) -> str:
    """One line per signature, for review and evaluation prompts."""
    return "\n".join(
        f"- signature:{e['id']} · {e['tool']}: {e['example'][:160]} "
        f"(×{e['count']}, {len(e.get('sessions', []))} sessions)"
        for e in entries
    )
