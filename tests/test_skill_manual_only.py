"""``disable-model-invocation: true``: hidden from the model, still runs on ``/name``."""

from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from novacode_cli.backends import OptimizedFilesystemBackend
from novacode_cli.skills.refreshing_middleware import RefreshingSkillsMiddleware
from novacode_cli.skills.runtime import manual_only


def _write(root, name: str, extra: str = "") -> None:  # noqa: ANN001
    (root / name).mkdir()
    (root / name / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Deploy the {name} service\n{extra}---\n"
        f"\nBody of {name}.\n",
        encoding="utf-8",
    )


@pytest.fixture
def middleware(tmp_path, monkeypatch):  # noqa: ANN001
    monkeypatch.setattr("novacode_cli.skills.refreshing_middleware.prewarm", lambda: None)
    monkeypatch.setattr("novacode_cli.skills.skills_prefs.effective_disabled", set)
    _write(tmp_path, "auto")
    _write(tmp_path, "manual", "disable-model-invocation: true\n")
    backend = OptimizedFilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    mw = RefreshingSkillsMiddleware(backend=backend, sources=["/"], watch_dirs=[tmp_path])
    mw.before_agent({}, None, {})
    return mw


def test_flag_parsing() -> None:
    assert manual_only(b"---\nname: a\ndisable-model-invocation: true\n---\nx")
    assert not manual_only("---\nname: a\ndisable-model-invocation: false\n---\nx")
    assert not manual_only("---\nname: a\n---\nmentions disable-model-invocation: true in the body")
    assert not manual_only("---\nname: a\ndisable-model-invocation: 'true'\n---\n")


def test_model_never_sees_a_manual_skill(middleware) -> None:  # noqa: ANN001
    listing = middleware._format_skills_list([])
    assert "**auto**" in listing
    assert "manual" not in listing
    assert "**manual**" not in middleware._skill_search("deploy service")
    text, artifact = middleware._skill_load("manual", SimpleNamespace(state={}, config={}))
    assert "manual-only" in text
    assert "/manual" in text
    assert artifact == {}


def test_suggestions_skip_a_manual_skill(middleware) -> None:  # noqa: ANN001
    note = middleware._suggestions(
        {"messages": [HumanMessage("deploy the manual service")]}, middleware._model_skills
    )
    assert note is None or "**manual**" not in note.content


def test_the_user_still_runs_it_with_slash_name(middleware) -> None:  # noqa: ANN001
    result = middleware.before_agent({"messages": [HumanMessage("/manual")]}, None, {})
    pins = [m for m in result["messages"] if m.additional_kwargs.get("lc_source") == "pinned_skill"]
    assert len(pins) == 1
    assert "Body of manual." in pins[0].content


def test_load_dir_listing_tags_manual_skills(tmp_path) -> None:  # noqa: ANN001
    from novacode_cli.skills.load import _list_dir

    _write(tmp_path, "auto")
    _write(tmp_path, "manual", "disable-model-invocation: true\n")
    tags = {s["name"]: bool(s.get("manual_only")) for s in _list_dir(tmp_path)}
    assert tags == {"auto": False, "manual": True}
