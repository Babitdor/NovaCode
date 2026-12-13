"""Search synonyms for tools, written once by a model and kept on disk.

A tool is found by the words in its name and description, and people ask in other
words: "look something up online" never says ``web_search``, "kill the dev server"
never says ``terminate_task``. A model writes the missing phrasings once per
(name, description) and they join the search text, so every later search stays
local, instant and offline. With no model, or when it fails, search is unchanged.
"""

# ruff: noqa: INP001
# Matches the agents namespace.

from __future__ import annotations

import json
import logging
import re
import threading
from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage

from novacode_cli.computation_cache import digest
from novacode_cli.config import config

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

logger = logging.getLogger("nova.tool_synonyms")

BATCH = 20  # tools per model call
MAX_PER_RUN = 600  # one runaway inventory must not become a large bill
MAX_ENTRIES = 5000
MAX_CHARS = 240
DESCRIPTION_CHARS = 300

PROMPT = """You write search synonyms for a tool catalog, so an agent that describes what \
it wants in its own words finds the right tool.

For each tool below, write 6 to 10 short phrases a person might use to ask for it: \
other verbs and nouns for what it does, everyday wording, and a "use when" phrase. \
Do not repeat the tool's name or restate its description.

Reply with one JSON object mapping each tool name to a single string of phrases \
separated by commas. No other text.

Tools:
{tools}"""

_lock = threading.Lock()
_entries: dict[str, str] | None = None
_loaded_from: Path | None = None


def cache_file() -> Path:
    """Read the home each time: tests, and ``NOVA_HOME``, point it elsewhere."""
    return config.HOME_DIR / "tool_synonyms.json"


def _key(name: str, description: str) -> str:
    return digest(f"{name}\0{description}")[:24]


def _load() -> dict[str, str]:
    global _entries, _loaded_from  # noqa: PLW0603 -- one in-memory copy of the file
    path = cache_file()
    with _lock:
        if _entries is None or _loaded_from != path:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                _entries = {k: v for k, v in data.items() if isinstance(v, str)}
            except (OSError, ValueError, AttributeError):
                _entries = {}
            _loaded_from = path
        return _entries


def synonyms_for(name: str, description: str) -> str:
    """The saved synonyms of a tool, or an empty string."""
    return _load().get(_key(name, description), "")


def missing(catalog: Sequence[dict]) -> list[dict]:
    """The catalog entries that have no synonyms yet."""
    entries = _load()
    return [i for i in catalog if _key(i["name"], i["description"]) not in entries]


def _save(new: dict[str, str]) -> None:
    entries = _load()  # before the lock: what is on disk must survive this write
    with _lock:
        entries.update(new)
        while len(entries) > MAX_ENTRIES:
            del entries[next(iter(entries))]  # oldest first: dicts keep insertion order
        path = cache_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)


def _clean(text: object) -> str:
    return " ".join(text.split())[:MAX_CHARS] if isinstance(text, str) else ""


def _parse(reply: str, wanted: Sequence[dict]) -> dict[str, str]:
    """Synonyms by cache key, for the requested tools only."""
    match = re.search(r"\{.*\}", reply, re.DOTALL)
    data = json.loads(match.group(0)) if match else {}
    if not isinstance(data, dict):
        return {}
    found = {}
    for item in wanted:
        text = _clean(data.get(item["name"]))
        if text:
            found[_key(item["name"], item["description"])] = text
    return found


def generate(model: Any, items: Sequence[dict]) -> int:  # noqa: ANN401 -- a chat model
    """Ask *model* for the synonyms of *items*; the number of tools written.

    Blocking: call it from a worker thread. A batch the model garbles is skipped,
    and two in a row stop the run.
    """
    quiet = model.with_config(tags=["nostream"], metadata={"nova_oob": True})
    written = failures = 0
    for start in range(0, min(len(items), MAX_PER_RUN), BATCH):
        batch = items[start : start + BATCH]
        listing = "\n".join(
            f"- {i['name']}: {' '.join(i['description'].split())[:DESCRIPTION_CHARS]}"
            for i in batch
        )
        try:
            reply = quiet.invoke([HumanMessage(PROMPT.format(tools=listing))])
            found = _parse(str(getattr(reply, "text", None) or reply.content), batch)
        except Exception as exc:  # noqa: BLE001 -- a bad batch must not cost the others
            logger.warning("Tool synonyms batch failed: %s", type(exc).__name__)
            found = {}
        if not found:
            failures += 1
            if failures >= 2:  # noqa: PLR2004 -- two in a row: the model cannot do this
                break
            continue
        failures = 0
        _save(found)
        written += len(found)
    return written
