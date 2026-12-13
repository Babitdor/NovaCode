"""Bounded regex matching and argument signatures for tool discovery."""

from __future__ import annotations

import re
import time
from collections import OrderedDict

from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

#: One tool, ``search_tools``, finds tools now (regex as ``re:<pattern>``). These names stay
#: because Anthropic's native route is called REGEX_TOOL and old checkpoints record calls
#: to both; neither is registered as a local tool any more.
REGEX_TOOL = "tool_search_tool_regex_20251119"
BM25_TOOL = "tool_search_tool_bm25_20251119"
SEARCH_VARIANTS = frozenset({REGEX_TOOL, BM25_TOOL})


class SearchInput(BaseModel):
    """Reject argument coercion even when the provider cannot constrain sampling."""

    model_config = ConfigDict(extra="forbid", strict=True)
    query: StrictStr
    limit: StrictInt = 5
    offset: StrictInt = 0


def regex_matches(catalog: list[dict], query: str) -> list[dict]:
    """Python regex syntax, case insensitive, with a total execution deadline."""
    import regex

    if len(query) > 200:
        raise ValueError("Regex patterns must not exceed 200 characters.")
    re.compile(query, re.IGNORECASE)  # Keep the accepted syntax compatible with Python re.
    pattern = regex.compile(query, regex.IGNORECASE)
    deadline = time.monotonic() + 0.2
    matches = []
    for item in catalog:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Regex search exceeded its execution deadline.")
        for text in (item["name"], item.get("description", ""), item.get("parameters", "")):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Regex search exceeded its execution deadline.")
            if pattern.search(text, timeout=min(remaining, 0.02)):
                matches.append(item)
                break
    return matches


#: id(tool) -> (tool, text). Converting a tool to its OpenAI schema is the cost of
#: building a search catalog, and a tool's schema does not change while it lives.
#: The tool is kept so its id cannot be reused by another object.
_PARAMETER_TEXT: OrderedDict[int, tuple[object, str]] = OrderedDict()
_PARAMETER_TEXT_MAX = 4096


def parameter_text(tool) -> str:
    """Index argument names/descriptions without putting full schemas in prompts."""
    cached = _PARAMETER_TEXT.get(id(tool))
    if cached is not None and cached[0] is tool:
        return cached[1]
    text = _parameter_text(tool)
    _PARAMETER_TEXT[id(tool)] = (tool, text)
    while len(_PARAMETER_TEXT) > _PARAMETER_TEXT_MAX:
        _PARAMETER_TEXT.popitem(last=False)
    return text


def _parameter_text(tool) -> str:  # noqa: ANN001 -- as parameter_text: tool, dict or class
    try:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        spec = convert_to_openai_tool(tool)
        schema = spec.get("function", {}).get("parameters", {})
    except (TypeError, ValueError):
        return ""

    def walk(node):
        if not isinstance(node, dict):
            return []
        result = [str(node.get("description", ""))]
        for name, child in node.get("properties", {}).items():
            result.extend([name, *walk(child)])
        for name, child in node.get("$defs", {}).items():
            result.extend([name, *walk(child)])
        result.extend(walk(node.get("items")))
        for branch in node.get("anyOf", []):
            result.extend(walk(branch))
        return result

    return " ".join(walk(schema))


#: id(tool) -> (tool, signature), bounded like the parameter text above.
_SIGNATURE: OrderedDict[int, tuple[object, str]] = OrderedDict()
SIGNATURE_MAX = 240
SIGNATURE_PROPS = 12


def signature(tool) -> str:
    """One line of a tool's arguments, ``*`` marking the required ones.

    A search hit that shows ``queries*: [{use_case*, known_fields}]`` can be called
    without a separate describe, and without guessing a field into existence.
    """
    cached = _SIGNATURE.get(id(tool))
    if cached is not None and cached[0] is tool:
        return cached[1]
    text = _signature(tool)
    _SIGNATURE[id(tool)] = (tool, text)
    while len(_SIGNATURE) > _PARAMETER_TEXT_MAX:
        _SIGNATURE.popitem(last=False)
    return text


def _signature(tool) -> str:
    try:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        schema = convert_to_openai_tool(tool).get("function", {}).get("parameters", {})
    except (TypeError, ValueError):
        return ""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return ""
    required = set(schema.get("required") or [])
    parts = [
        f"{name}{'*' if name in required else ''}: {_shape(child, 0)}"
        for name, child in list(properties.items())[:SIGNATURE_PROPS]
    ]
    if len(properties) > SIGNATURE_PROPS:
        parts.append("…")
    text = ", ".join(parts)
    return text if len(text) <= SIGNATURE_MAX else text[: SIGNATURE_MAX - 1] + "…"


def _shape(node, depth: int) -> str:
    """A type, or for an object just its field names: enough to build a call."""
    if not isinstance(node, dict):
        return "any"
    for key in ("anyOf", "oneOf"):
        branches = [
            b for b in node.get(key) or [] if isinstance(b, dict) and b.get("type") != "null"
        ]
        if branches:
            return _shape(branches[0], depth)
    if node.get("enum"):
        return "|".join(str(value) for value in node["enum"][:6])
    kind = node.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "any")
    if kind == "array":
        return "[" + _shape(node.get("items"), depth) + "]"
    properties = node.get("properties")
    if kind == "object" or isinstance(properties, dict):
        if not isinstance(properties, dict) or not properties:
            return "object"
        if depth >= 2:
            return "{…}"
        required = set(node.get("required") or [])
        return (
            "{"
            + ", ".join(f"{n}{'*' if n in required else ''}" for n in list(properties)[:8])
            + "}"
        )
    return str(kind or "any")
