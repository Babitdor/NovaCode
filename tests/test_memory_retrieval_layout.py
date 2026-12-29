"""Project pages land where recall reads, and long pages are searched whole."""

from novacode_cli.backends.filesystem import AgentMemoryBackend
from novacode_cli.hermes.ledger import LearningLedger
from novacode_cli.memory import semantic
from novacode_cli.memory.search import MemorySearchService, passages

KEY = "my-app-0a1b2c3d"


def test_only_findable_project_pages_can_be_written(tmp_path):
    (tmp_path / "memories/projects/other-11112222").mkdir(parents=True)
    (tmp_path / "memories/projects/legacy").mkdir()
    backend = AgentMemoryBackend(str(tmp_path), project_key=KEY)

    for good in (KEY, "other-11112222"):
        assert backend.write(f"/memories/projects/{good}/a.md", "x").error is None
    for bad in ("flat.md", "my-app/a.md", "legacy/a.md", "new-99998888/a.md", f"{KEY}/sub/a.md"):
        error = backend.write(f"/memories/projects/{bad}", "x").error
        assert error and f"/memories/memories/projects/{KEY}/" in error, bad


def test_passages_cover_the_whole_page():
    body = "# T\n\n## One\n" + "word word\n" * 400 + "## Two\nneedle\n"
    found = passages(body)
    assert "".join(found) == body
    assert max(map(len, found)) <= 1200 and found[-1] == "## Two\nneedle\n"


def test_a_page_is_matched_by_its_best_passage(tmp_path, monkeypatch):
    monkeypatch.setattr(
        semantic, "similarities", lambda _q, texts: [0.9 if "needle" in t else 0.0 for t in texts]
    )
    (tmp_path / "memories").mkdir()
    (tmp_path / "memories/long.md").write_text("filler\n" * 500 + "## Deep\nneedle\n")

    found = MemorySearchService(tmp_path).local_candidates("unrelated wording")

    assert [c.topic for c in found] == ["long"]


def test_an_imported_page_is_hidden_only_once_it_is_decided(tmp_path):
    (tmp_path / "memories").mkdir()
    page = tmp_path / "memories/lessons.md"
    page.write_text("zanzibar deploys need the flag\n")
    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    ledger.import_legacy([page], project=KEY)

    def topics(project):
        service = MemorySearchService(tmp_path, project_key=project)
        return {c.topic for c in service.local_candidates("zanzibar deploys flag")}

    assert "lessons" in topics(KEY)  # still waiting for review
    approved = ledger.transition(ledger.list()[0].reference, "approve")
    assert "lessons" in topics(KEY)  # approved is not yet served
    ledger.transition(approved.reference, "apply")
    assert "lessons" not in topics(KEY)  # the ledger copy replaces it here
    assert "lessons" in topics("elsewhere-12345678")  # which cannot see that copy

    page.write_text("zanzibar deploys need the flag\nand a second new fact\n")
    assert "lessons" in topics(KEY)  # new text was never reviewed


def test_a_rejected_import_stays_hidden(tmp_path):
    (tmp_path / "memories").mkdir()
    page = tmp_path / "memories/lessons.md"
    page.write_text("zanzibar deploys need the flag\n")
    ledger = LearningLedger(tmp_path / "learning.sqlite3")
    ledger.import_legacy([page], project=KEY)
    ledger.transition(ledger.list()[0].reference, "reject")

    assert not MemorySearchService(tmp_path).local_candidates("zanzibar deploys flag")
