"""Every /init leaves the behavioral guidelines at the top of NOVA.md, exactly once."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from novacode_cli.init import guidelines as g

PROJECT = "# NOVA.md\n\n**A CLI that greets.**\n\n## Commands\n\n| Test | `uv run pytest` |\n"


def _count(text: str) -> int:
    return text.count("## 1. Think Before Coding")


def test_the_guidelines_are_the_exact_text():
    text = g.GUIDELINES
    assert text.startswith("# NOVA.md\n\nBehavioral guidelines to reduce common LLM coding mistakes.")
    for heading in (
        "## 1. Think Before Coding",
        "## 2. Simplicity First",
        "## 3. Surgical Changes",
        "## 4. Goal-Driven Execution",
    ):
        assert heading in text
    assert "1. [Step] → verify: [check]" in text
    assert text.rstrip().endswith(
        "clarifying questions come before implementation rather than after mistakes."
    )


def test_guidelines_go_on_top_with_one_title_and_the_project_guide_after():
    out = g.with_guidelines(PROJECT)
    assert out.startswith(g.START + "\n# NOVA.md\n")
    assert out.count("# NOVA.md") == 1, "the agent's title is not repeated"
    assert out.index(g.END) < out.index("**A CLI that greets.**")
    assert "| Test | `uv run pytest` |" in out
    assert _count(out) == 1


def test_it_is_idempotent_and_a_rerun_keeps_one_current_block(tmp_path: Path):
    path = tmp_path / ".nova" / "NOVA.md"
    path.parent.mkdir()
    path.write_text(PROJECT, encoding="utf-8")
    g.ensure_guidelines(path)
    first = path.read_bytes()
    g.ensure_guidelines(path)
    assert path.read_bytes() == first, "a second run changes nothing"

    # /init again: the agent updates its part and leaves Nova's block in place.
    updated = path.read_text(encoding="utf-8").replace("greets", "greets loudly")
    path.write_text(updated, encoding="utf-8")
    g.ensure_guidelines(path)
    text = path.read_text(encoding="utf-8")
    assert _count(text) == 1
    assert "greets loudly" in text


def test_a_copied_or_hand_edited_block_is_normalized():
    copied = g.GUIDELINES + "\n" + PROJECT  # the agent copied the text, no markers
    assert _count(g.with_guidelines(copied)) == 1
    edited = g.with_guidelines(PROJECT).replace("If uncertain, ask.", "Never ask.")
    out = g.with_guidelines(edited)
    assert "Never ask." not in out
    assert "If uncertain, ask." in out
    assert _count(out) == 1


def test_only_an_exact_duplicate_title_is_dropped():
    out = g.with_guidelines("# NOVA.md for the payments service\n\nDetails.\n")
    assert "# NOVA.md for the payments service" in out
    assert g.with_guidelines("") == f"{g.START}\n{g.GUIDELINES.rstrip()}\n{g.END}\n"


class Renderer:
    def __init__(self, content: str | None) -> None:
        self.content = content
        self.results: list = []

    def emit(self, event) -> None:  # noqa: ANN001
        pass

    def result(self, result) -> None:  # noqa: ANN001
        self.results.append(result)

    async def run_exploration(self, *, nova_md_path: Path, session_state, **_kw) -> None:  # noqa: ANN001, ANN003
        assert session_state.plan_mode_enabled is False, "/init explores outside plan mode"
        if self.content is not None:
            nova_md_path.parent.mkdir(parents=True, exist_ok=True)
            nova_md_path.write_text(self.content, encoding="utf-8")


async def _init(tmp_path: Path, content: str | None):  # noqa: ANN202
    from novacode_cli.commands.init_handler import InitFlags, InitOrchestrator

    path = tmp_path / ".nova" / "NOVA.md"
    state = SimpleNamespace(plan_mode_enabled=True)
    renderer = Renderer(content)
    result = await InitOrchestrator(
        project_root=tmp_path,
        nova_md_path=path,
        flags=InitFlags(None),
        renderer=renderer,
        agent=None,
        session_state=state,
        assistant_id="nova-agent",
        token_tracker=None,
    ).run()
    assert state.plan_mode_enabled is True, "plan mode is restored"
    assert renderer.results == [result]
    return result, path


@pytest.mark.asyncio
async def test_init_adds_the_guidelines_to_what_the_agent_wrote(tmp_path: Path):
    result, path = await _init(tmp_path, PROJECT)
    assert result.ok
    assert result.message == ""
    text = path.read_text(encoding="utf-8")
    assert text.startswith(g.START)
    assert "**A CLI that greets.**" in text
    assert _count(text) == 1


@pytest.mark.asyncio
async def test_init_writes_the_guidelines_even_when_the_agent_wrote_nothing(tmp_path: Path):
    result, path = await _init(tmp_path, None)
    assert result.ok is False, "the exploration still failed"
    assert "only the behavioral guidelines" in result.message
    assert path.read_text(encoding="utf-8") == g.with_guidelines("")


@pytest.mark.asyncio
async def test_a_failed_write_is_reported_not_raised(tmp_path: Path, monkeypatch):
    def broken(_path):  # noqa: ANN001, ANN202
        raise PermissionError("read-only")

    monkeypatch.setattr(g, "ensure_guidelines", broken)
    result, _path = await _init(tmp_path, PROJECT)
    assert result.ok is False
    assert "read-only" in result.message


def test_the_exploration_prompt_leaves_the_block_to_nova():
    from novacode_cli.prompts import render_template

    prompt = render_template("init_exploration.jinja", project_root="/p", nova_md_path="/p/NOVA.md")
    assert "nova:guidelines" in prompt
    assert "Do not write,\ncopy, edit or remove that block" in prompt
