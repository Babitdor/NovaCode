"""An agent's question as a chat message, and the reply read back as its answer."""

from __future__ import annotations


def question_text(request: dict) -> str:
    """The question in real Markdown: the bridge renders it, and single asterisks are *italic*."""
    prompt = request.get("question") or request.get("prompt") or "The agent has a question:"
    options = request.get("options") or []
    context = request.get("context")
    lines = []
    if context:
        lines.append(f"ℹ️ **Context:** {context}\n")
    lines.append(f"❓ **Question:** {prompt}")
    if options:
        lines.append("\n**Options:**")
        lines.extend(f"{i}. {option}" for i, option in enumerate(options, 1))
        lines.append("\n_Reply with the number or the option text._")
    return "\n".join(lines)


def read_answer(text: str, options: list) -> dict:
    """The interrupt result for a reply: an option by its number or its text, else the words."""
    text = text.strip()
    if text.isdecimal() and 0 < int(text) <= len(options):
        index = int(text) - 1
        return {"response": {"answer": options[index], "selected_index": index}}
    for index, option in enumerate(options):
        if str(option).lower() == text.lower():
            return {"response": {"answer": option, "selected_index": index}}
    return {"response": {"answer": text, "selected_index": None}}
