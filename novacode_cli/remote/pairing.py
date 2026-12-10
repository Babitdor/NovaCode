"""DM pairing: a stranger who messages the bot privately gets a code; the owner approves it.

Only the gateway accepts paired people (:func:`enable`); the TUI ignores them,
because only the gateway runs their turns as guests: web search and chat, no
files, no commands, none of the owner's memory, and no approvals
(``agents/guest.py``). The owner approves from the owner chat (``/pair approve
CODE``) or the command line (``nova gateway pair approve CODE``).

The record is ``~/.nova/pairing.json``, re-read on every check so an approval
from another process takes effect at once.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

CODE_TTL = 3600  # seconds a pairing code stays valid
MAX_PENDING = 3  # per platform; more requests are ignored until one expires
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
_enabled = False


def enable(value: bool = True) -> None:  # noqa: FBT001, FBT002
    """Accept paired people in this process (the gateway calls this)."""
    global _enabled  # noqa: PLW0603
    _enabled = value


def enabled() -> bool:
    """Whether this process accepts paired people."""
    return _enabled


def path() -> Path:
    """The pairing record."""
    return Path.home() / ".nova" / "pairing.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    now = time.time()
    paired = data.get("paired") if isinstance(data.get("paired"), dict) else {}
    pending = data.get("pending") if isinstance(data.get("pending"), dict) else {}
    pending = {
        code: entry
        for code, entry in pending.items()
        if isinstance(entry, dict) and entry.get("expires", 0) > now
    }
    return {"paired": paired, "pending": pending}


def _save(data: dict[str, Any]) -> None:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, target)


def key(platform: str, user_id: object) -> str:
    """The record key for one person on one platform."""
    return f"{platform}:{user_id}"


def is_paired(platform: str, user_id: object) -> bool:
    """Whether the owner approved this person."""
    return key(platform, user_id) in _load()["paired"]


def request(platform: str, user_id: object, name: str) -> str | None:
    """A pairing code for this person (the same one while it is valid), or None when too many wait."""
    data = _load()
    who = key(platform, user_id)
    for code, entry in data["pending"].items():
        if entry.get("key") == who:
            return code
    waiting = [e for e in data["pending"].values() if e.get("key", "").startswith(platform + ":")]
    if len(waiting) >= MAX_PENDING:
        return None
    code = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    data["pending"][code] = {"key": who, "name": name, "expires": time.time() + CODE_TTL}
    _save(data)
    return code


def approve(code: str) -> dict[str, Any] | None:
    """Pair the person who was given ``code``; returns their record, or None for an unknown code."""
    data = _load()
    entry = data["pending"].pop(code.strip().upper(), None)
    if entry is None:
        return None
    record = {
        "name": entry.get("name", ""),
        "approved": time.strftime("%Y-%m-%d %H:%M"),
    }
    data["paired"][entry["key"]] = record
    _save(data)
    return {"key": entry["key"], **record}


def revoke(who: str) -> bool:
    """Unpair by record key (``telegram:123``) or bare user id."""
    data = _load()
    matches = [k for k in data["paired"] if who in (k, k.split(":", 1)[-1])]
    for match in matches:
        del data["paired"][match]
    if matches:
        _save(data)
    return bool(matches)


def describe() -> str:
    """Paired people and waiting codes, for the owner."""
    data = _load()
    lines = ["Paired (guests: web search and chat only):"]
    lines += [
        f"  {k}  {v.get('name', '')}  since {v.get('approved', '?')}"
        for k, v in data["paired"].items()
    ]
    if len(lines) == 1:
        lines.append("  nobody")
    if data["pending"]:
        lines.append("Waiting for approval:")
        for code, entry in data["pending"].items():
            minutes = max(1, int((entry["expires"] - time.time()) / 60))
            lines.append(f"  {code}  {entry['key']}  {entry.get('name', '')}  ({minutes} min left)")
    return "\n".join(lines)


def command(args: list[str]) -> str:
    """Run ``pair [list|approve CODE|revoke ID]``; returns the reply."""
    action = args[0].lower() if args else "list"
    if action == "list":
        return describe()
    if action == "approve" and len(args) == 2:  # noqa: PLR2004
        record = approve(args[1])
        if record is None:
            return "No such code (codes expire after an hour)."
        return f"Paired {record['key']} ({record['name']}). They can chat and search the web; nothing else."
    if action == "revoke" and len(args) == 2:  # noqa: PLR2004
        return "Unpaired." if revoke(args[1]) else "Nobody by that id is paired."
    return "Usage: pair [list | approve CODE | revoke ID]"


_last_offer: dict[str, float] = {}
OFFER_COOLDOWN = 600  # seconds between replies to the same stranger


def offer(platform: str, user_id: object, name: str) -> tuple[str, str | None] | None:
    """``(reply, code)`` for a stranger, or None if they were answered recently."""
    who = key(platform, user_id)
    now = time.monotonic()
    if now - _last_offer.get(who, -OFFER_COOLDOWN) < OFFER_COOLDOWN:
        return None
    _last_offer[who] = now
    code = request(platform, user_id, name)
    return offer_text(code), code


def owner_notice(platform: str, user_id: object, name: str, code: str) -> str:
    """What the owner is told about a stranger's request."""
    return (
        f"{name} ({platform} {user_id}) asked to talk to Nova. "
        f"Approve as a guest (web search and chat only) with: /pair approve {code}"
    )


def offer_text(code: str | None) -> str:
    """What a stranger is told."""
    if code is None:
        return "Too many people are waiting for approval. Try again later."
    return (
        f"Hi! This is a private assistant. Ask its owner to approve you with code {code} "
        "(valid for an hour). Until then your messages are not read."
    )
