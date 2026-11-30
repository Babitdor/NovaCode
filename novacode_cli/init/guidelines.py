"""The behavioral guidelines every ``/init`` puts at the top of NOVA.md.

The exploration agent writes the project-specific part of NOVA.md; a model
cannot be relied on to copy a fixed text faithfully every time, so Nova adds
this block itself after the agent finishes (:func:`ensure_guidelines`).
The block sits between markers so a later ``/init`` replaces it in place
instead of stacking a second copy.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

START = "<!-- nova:guidelines:start (maintained by /init; edits here are replaced) -->"
END = "<!-- nova:guidelines:end -->"

GUIDELINES = """\
# NOVA.md

Behavioral guidelines to reduce common LLM coding mistakes. Merge with project-specific instructions as needed.

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.
"""

_TITLE = "# NOVA.md"


def _project_part(text: str) -> str:
    """What is left of NOVA.md once Nova's block (marked or copied) is taken out."""
    start, end = text.find(START), text.find(END)
    if start != -1 and end > start:
        text = text[:start] + text[end + len(END) :]
    body = GUIDELINES[len(_TITLE) :].strip()
    text = text.replace(body, "")  # a model that copied the text without the markers
    text = text.strip()
    if text.startswith(_TITLE) and text[len(_TITLE) : len(_TITLE) + 1] in {"", "\n", "\r"}:
        text = text[len(_TITLE) :].strip()  # the block already carries the title
    return text


def with_guidelines(text: str) -> str:
    """NOVA.md text with exactly one, current copy of the guidelines at the top."""
    project = _project_part(text)
    block = f"{START}\n{GUIDELINES.rstrip()}\n{END}\n"
    return f"{block}\n{project}\n" if project else block


def ensure_guidelines(path: Path) -> None:
    """Put the guidelines at the top of NOVA.md, creating the file if needed.

    Idempotent: running it again leaves the file byte-for-byte the same.
    Written atomically, so an interrupted write cannot truncate NOVA.md.
    """
    current = path.read_text(encoding="utf-8") if path.is_file() else ""
    updated = with_guidelines(current)
    if updated == current:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".NOVA.md.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(updated)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
