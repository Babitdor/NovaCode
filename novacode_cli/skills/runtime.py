"""Small, transcript-backed skill snapshots and explicit reload signals."""

from __future__ import annotations

import re
from html import escape
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

_reload_generation = 0
SKILL_REFERENCE = re.compile(
    r"(?<!\S)[/$]([a-z0-9]+(?:[._-][a-z0-9]+)*(?::[a-z0-9]+(?:[._-][a-z0-9]+)*)?)(?![\w/:-])"
)


def requested_skill_names(text: str) -> list[str]:
    """Auto-pin only clear invocations; leave ambiguous prose to model selection."""
    # Quoted examples and code are data, not requests to load instructions.
    prose = re.sub(r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`", "", text)
    names = []
    for match in SKILL_REFERENCE.finditer(prose):
        prefix = prose[: match.start()].split("\n")[-1]
        if re.fullmatch(r"\s*(?:please\s+)?", prefix, re.IGNORECASE) or re.fullmatch(
            r"\s*(?:please\s+)?(?:use|apply|follow|load|invoke|run)\s+",
            prefix,
            re.IGNORECASE,
        ):
            names.append(match.group(1))
    return list(dict.fromkeys(names))


def request_reload() -> None:
    """Invalidate every skills middleware, including already-built subagents."""
    global _reload_generation  # noqa: PLW0603 — process-wide invalidation signal
    _reload_generation += 1


def reload_generation() -> int:
    """Return the current library invalidation generation."""
    return _reload_generation


_FRONTMATTER = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)


def manual_only(content: str | bytes) -> bool:
    """True if the SKILL.md frontmatter sets ``disable-model-invocation: true``.

    Such a skill is never shown to the model (listing, suggestions, search) and
    the model cannot load it on its own; the user runs it with ``/name``.
    """
    if isinstance(content, bytes):
        if b"disable-model-invocation" not in content:
            return False  # the common case: skip the YAML parse
        content = content.decode("utf-8", "replace")
    elif "disable-model-invocation" not in content:
        return False
    match = _FRONTMATTER.match(content)
    if not match:
        return False
    import yaml

    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return False
    return isinstance(parsed, dict) and parsed.get("disable-model-invocation") is True


class ManualOnlyTagger:
    """Wraps a discovery backend and notes manual-only skills as deepagents reads them.

    deepagents drops unknown frontmatter keys, so the flag is read from the same
    bytes it downloads: no second pass over every SKILL.md.
    """

    def __init__(self, backend: object) -> None:  # noqa: D107
        self.backend = backend
        self.manual: set[str] = set()

    def download_files(self, paths: list[str]) -> list[Any]:
        """Delegate, noting each SKILL.md whose bytes set the flag."""
        responses = self.backend.download_files(paths)  # type: ignore[attr-defined]
        for path, response in zip(paths, responses, strict=False):
            if getattr(response, "content", None) and manual_only(response.content):
                self.manual.add(path)
        return responses

    def tag(self, skills: list[Any]) -> list[Any]:
        """Mark the skills read through this wrapper; returns the same list."""
        for skill in skills:
            if skill["path"] in self.manual:
                skill["manual_only"] = True
        return skills

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401, D105
        return getattr(self.backend, name)


def skill_snapshot(skill: dict[str, Any], content: str) -> tuple[str, dict[str, Any]]:
    """Strip frontmatter and attach its optional tool names to a small snapshot."""
    import yaml

    plugin_root = skill.get("plugin_root")
    if isinstance(plugin_root, str):
        content = content.replace("${CLAUDE_PLUGIN_ROOT}", plugin_root)
    metadata: dict[str, Any] = {}
    body = content
    match = _FRONTMATTER.match(content)
    if match:
        body = content[match.end() :].strip()
        try:
            parsed = yaml.safe_load(match.group(1))
            metadata = parsed.get("metadata", {}) if isinstance(parsed, dict) else {}
        except yaml.YAMLError:
            pass
    include = metadata.get("include_tools", "") if isinstance(metadata, dict) else ""
    snapshot = {key: str(skill.get(key, "")) for key in ("name", "path", "description")}
    snapshot["include_tools"] = include.split() if isinstance(include, str) else []
    return body, snapshot


def pinned_message(skill: dict[str, Any], content: str) -> HumanMessage:
    """Create the append-only instruction snapshot recognized by the TUI."""
    body, snapshot = skill_snapshot(skill, content)
    return HumanMessage(
        content=(
            f'<skill name="{escape(snapshot["name"], quote=True)}" '
            f'path="{escape(snapshot["path"], quote=True)}">\n{body}\n</skill>'
        ),
        additional_kwargs={"lc_source": "pinned_skill", "skill": snapshot},
    )


def active_skill_names(messages: list[Any], skills: Sequence[Mapping[str, Any]]) -> set[str]:
    """Only successful loads still in context activate a skill's private tools."""
    by_path = {str(skill["path"]).replace("\\", "/"): skill["name"] for skill in skills}
    known = {skill["name"]: str(skill["path"]) for skill in skills}
    calls: dict[str, str] = {}
    active: set[str] = set()
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                if call.get("name") == "read_file":
                    args = call.get("args") or {}
                    path = str(args.get("file_path", args.get("path", ""))).replace("\\", "/")
                    if path in by_path:
                        calls[call["id"]] = by_path[path]
        if isinstance(message, HumanMessage):
            snapshot = message.additional_kwargs.get("skill", {})
            if message.additional_kwargs.get("lc_source") != "pinned_skill":
                continue
        elif isinstance(message, ToolMessage):
            if message.status == "error" or str(message.content).lstrip().lower().startswith(
                "error"
            ):
                continue
            name = calls.get(message.tool_call_id)
            if name:
                active.add(name)
            artifact = message.artifact if message.name == "skills_load" else None
            snapshot = artifact.get("skill", {}) if isinstance(artifact, dict) else {}
        else:
            continue
        if (
            isinstance(snapshot, dict)
            and snapshot.get("name") in known
            and known[snapshot["name"]] == snapshot.get("path")
        ):
            active.add(snapshot["name"])
    return active
