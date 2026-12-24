"""A media label stays within its bound and keeps the file's name, so two
results' media under one long directory are told apart."""

import pytest

from js import history_record


@pytest.fixture(autouse=True)
def bound(monkeypatch):
    monkeypatch.setattr(history_record, "MEDIA_LABEL_HEAD_MAX", 120)


def _within_bound(label, call_id):
    empty = history_record.media_label(call_id, "")
    return len(label.encode("utf-8")) <= len(empty.encode("utf-8")) + history_record.MEDIA_LABEL_HEAD_MAX


def test_two_long_path_media_results_keep_their_file_names():
    parent = "/" + "long-directory-name/" * 12
    a = history_record.media_label("call_a", f"VISUAL_FILE {parent}a.png mime=image/png size=6 bytes")
    b = history_record.media_label("call_b", f"VISUAL_FILE {parent}b.png mime=image/png size=6 bytes")
    assert "a.png" in a and "b.png" in b
    assert "b.png" not in a and "a.png" not in b
    assert _within_bound(a, "call_a") and _within_bound(b, "call_b")


@pytest.mark.parametrize("name", ["a" * 96 + ".png", "画像" * 12 + ".png", "a mime=literal.png"])
def test_a_fitting_name_is_kept_whole(name):
    label = history_record.media_label("call", "VISUAL_FILE /" + "parent/" * 100 + name + " mime=image/png size=100000 bytes")
    assert name in label
    assert _within_bound(label, "call")


def test_a_short_first_line_is_kept_and_later_lines_are_not():
    text = "VISUAL_FILE /tmp/a.png mime=image/png\nprivate following line"
    label = history_record.media_label("call", text)
    assert text.split("\n")[0] in label
    assert "private following line" not in label


def test_an_oversized_unicode_name_keeps_its_extension_and_valid_text():
    label = history_record.media_label("call", "VISUAL_FILE /tmp/" + "画像" * 80 + ".png mime=image/png size=1 bytes")
    assert "画像" in label and ".png" in label
    assert "�" not in label
    assert _within_bound(label, "call")


def test_other_long_text_keeps_both_ends():
    label = history_record.media_label("call", "VISUAL_FILE " + "x" * 300 + " mime=not-a-mime")
    assert label.count("x") < 300 and "mime=not-a-mime" in label
    assert _within_bound(label, "call")
