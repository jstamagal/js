"""Frontmatter closes on an exact delimiter line."""

import pytest

from js import persona


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_empty_frontmatter_closes_on_immediate_following_line(tmp_path, newline):
    text = newline.join(["---", "---", "", "  body", "", ""])
    data, body = persona.split_frontmatter(tmp_path / "prompt.md", text)
    assert data == {}
    assert body == newline + "  body"


@pytest.mark.parametrize("delimiter", ["----", "---x", "--- ", " ---"])
def test_delimiter_prefix_does_not_close_frontmatter(tmp_path, delimiter):
    text = "---\nmodel: unit\n" + delimiter + "\nbody\n"
    with pytest.raises(ValueError):
        persona.split_frontmatter(tmp_path / "prompt.md", text)


def test_frontmatter_can_close_at_end_of_file(tmp_path):
    assert persona.split_frontmatter(tmp_path / "prompt.md", "---\n---") == ({}, "")


def test_nonfrontmatter_keeps_existing_body_trimming(tmp_path):
    assert persona.split_frontmatter(tmp_path / "prompt.md", "  body\n\n") == (None, "  body")
