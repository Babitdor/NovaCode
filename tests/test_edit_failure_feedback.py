"""A failed edit must explain itself.

A live session sent a long single-line ``old_string`` for an inline arrow
function that the file wraps across several lines. The upstream error echoed
the whole 111-character line back, and Nova's hint found nothing — it required
one file line to contain the entire first line of ``old_string``, which a
flattened multi-line fragment can never satisfy. The model got no usable
feedback and retried blindly.
"""

from __future__ import annotations

from pathlib import Path

from novacode_cli.backends.filesystem import (
    OptimizedFilesystemBackend,
    _locate_edit_region,
    _looks_truncated,
)

WRAPPED = """export async function fill(value: string) {
  const typeInto = (value) =>
    pageEval(() => {
      const input = document.querySelector(".file-dialog input");
      input.value = value;
    });
}
"""


def _backend(tmp_path: Path) -> OptimizedFilesystemBackend:
    (tmp_path / "page.ts").write_text(WRAPPED, encoding="utf-8")
    return OptimizedFilesystemBackend(root_dir=str(tmp_path), virtual_mode=True)


def test_truncated_old_string_is_diagnosed(tmp_path):
    """The exact trace: a '…' left in the argument from truncated output."""
    sent = (
        "  const typeInto = (value) => pageEval('(() => { const input = "
        'document.querySelector(".file-dialog input"); if \u2026\n'
    )
    result = _backend(tmp_path).edit("/page.ts", sent, "REPLACED")
    assert result.error
    assert "ellipsis" in result.error
    assert "pick" not in result.error.lower() or "truncated" in result.error.lower()
    assert "copy it verbatim" in result.error


def test_flattened_multiline_old_string_reports_the_region(tmp_path):
    """Reformatted text (no ellipsis) still locates the right line."""
    sent = (
        "  const typeInto = (value) => pageEval(() => { const input = "
        'document.querySelector(".file-dialog input"); input.value = value; });'
    )
    result = _backend(tmp_path).edit("/page.ts", sent, "REPLACED")
    assert result.error
    assert "near line 2" in result.error
    assert "const typeInto" in result.error
    assert "shorter unique fragment" in result.error


def test_unrelated_text_gets_a_search_hint_not_a_wrong_line(tmp_path):
    """A generic word must not point at an unrelated line."""
    result = _backend(tmp_path).edit(
        "/page.ts", "function neverExistsInThisFile(arg) { return arg * 2; }", "X"
    )
    assert result.error
    assert "nothing similar was found" in result.error
    assert "grep" in result.error
    # Crucially: no misleading line pointer.
    assert "near line" not in result.error


def test_ellipsis_detection_ignores_spread_and_attribute_access():
    assert _looks_truncated("if (retry) \u2026 continue;")
    assert _looks_truncated("return items ... more")
    # Real code: spread and optional access are not truncation markers.
    assert not _looks_truncated("const all = [...first, ...second];")
    assert not _looks_truncated("const v = obj?.value;")
    assert not _looks_truncated('join(".").split("..")')


def test_locator_returns_none_for_generic_only_text():
    content = "function alpha() {\n  return 1;\n}\n"
    assert _locate_edit_region(content, "function") is None
    assert _locate_edit_region(content, "") is None
