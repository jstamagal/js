"""Only discovered theme files become entries in the theme cache."""

import pytest

from js import fset, paths


@pytest.fixture
def themes_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    themes = tmp_path / "etc" / "themes"
    themes.mkdir(parents=True)
    return themes


def test_a_theme_whose_file_is_gone_still_draws_and_may_come_back(themes_dir, monkeypatch):
    theme = themes_dir / "new-theme"
    theme.write_text("fset PALETTE_04 #123456\n", encoding="utf-8")
    assert fset.set_entry(fset.THEME, "new-theme") is None
    theme.unlink()
    monkeypatch.setattr(fset, "_looked", None)
    try:
        assert fset.runs("%C04x", [])
    finally:
        fset.reset()
    theme.write_text("fset PALETTE_04 #123456\n", encoding="utf-8")
    assert fset.theme_entries("new-theme") == {"PALETTE_04": "#123456"}


@pytest.mark.parametrize("content, expected", [
    ("fset PALETTE_04 #123456\n", {"PALETTE_04": "#123456"}),
    ("", {}),
])
def test_existing_theme_keeps_cached_read_semantics(monkeypatch, themes_dir, content, expected):
    path = themes_dir / "existing"
    path.write_text(content, encoding="utf-8")
    read_file = fset.read_file
    reads = []

    def counted(path):
        reads.append(path)
        return read_file(path)

    monkeypatch.setattr(fset, "read_file", counted)
    assert fset.theme_entries("existing") == expected
    path.write_text("fset PALETTE_04 #abcdef\n", encoding="utf-8")
    assert fset.theme_entries("existing") == expected
    assert reads == [path]
