"""The @file completion scan is reused across keystrokes, not repeated per key."""

from novacode_cli.tui import app as tui_app


def test_scan_order_and_skips(tmp_path):
    (tmp_path / "src" / "deep").mkdir(parents=True)
    (tmp_path / "src" / "deep" / "Alpha.py").write_text("")
    (tmp_path / "node_modules" / "alpha").mkdir(parents=True)
    (tmp_path / "alpha.md").write_text("")

    tags = [tag for name, tag in tui_app._scan_files(tmp_path) if name.startswith("alpha")]

    assert tags == ["@alpha.md", "@src/deep/Alpha.py"]  # shallow first, noise skipped


def test_file_index_is_reused_between_keys(tmp_path, monkeypatch):
    (tmp_path / "alpha.md").write_text("")
    from novacode_cli.config.config import settings

    monkeypatch.setattr(type(settings), "get_workspace_root", lambda _self: tmp_path)
    monkeypatch.setattr(tui_app, "_FILE_INDEX_TTL", 3600)  # slow CI must not expire it
    calls = []
    scan = tui_app._scan_files
    monkeypatch.setattr(tui_app, "_scan_files", lambda root: calls.append(root) or scan(root))

    class App:
        _file_index = None
        _panes: list = []

        def _get_agent_names(self):
            return []

    app = App()
    for fragment in ("a", "al", "alp"):
        assert tui_app.NovaApp._at_candidates(app, fragment) == ["@alpha.md"]
    assert len(calls) == 1
