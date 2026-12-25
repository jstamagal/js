"""read, write and edit: Pi's rules for the text, and what js does around
them. Which files it opens, what it refuses to damage, when a file changed
since the model saw it, and long files that no cap cuts a second time."""

from __future__ import annotations

import json
import math
import os
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest
from turn_driver import config, run

from js import paths
from js.tool_result_messages import provider_text
from js.toolkit import fs, pi_text
from js.toolkit.core import ToolContext
from js.toolkit.registry import build_default_registry
from js.toolkit.subagents import _child_context


@pytest.fixture(autouse=True, params=["js-files", "pi_plain"])
def rules(request, monkeypatch):
    """Every test runs with the library, and as on a machine that has none."""
    assert pi_text._library(), "js-files is not built"
    if request.param == "pi_plain":
        monkeypatch.setattr(pi_text, "_library", lambda: None)


def _lines(count: int) -> str:
    return "".join(f"line {n}\n" for n in range(1, count + 1))


def _edit(path, old: str, new: str, context: ToolContext) -> str:
    return str(fs.edit(str(path), [{"oldText": old, "newText": new}], context=context))


# ------------------------------------------------------------ with and without the library

_BITS = ["a", "b", "foo", " ", "  ", "\n", "\n", "\n", "\r\n", "\r\n", "\r", "\t", "é", "e\u0301", "ﬁ", "“", '"', "’", "'", "—",
         "-", "\xa0", "\u2028", "\ufeff", "😀", "Ａ", "\x0b", "\x1c", "\x85"]
_NAMES = ["a", "..", ".", "", "é", "e\u0301", "x y", "it's", "Shot 1 PM.png", "%2E.", "%20", "%", "%C3%A9", "%ff", "%2F",
          "q?x= '", "h#f`é", "\t", "a\\b", "\0", "z" * 130]
_HEADS = [b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xf7", b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR", b"\x89PNG\r\n\x1a\n", b"GIF89a",
          b"RIFF1234WEBP", b"BM" + bytes(8) + b"\x36\0\0\0\x28\0\0\0" + bytes(8) + b"\1\0\x18\0", b"BM", b"a\0"]


def _any_call(some: random.Random) -> tuple:
    """A call of pi_text with what files and models can hold."""
    def text(most: int) -> str:
        return "".join(some.choices(_BITS, k=some.randrange(most)))

    kind = some.choice(["places", "read", "edit"])
    if kind == "places":
        lead = some.choice(["", "/", "~/", "file://", "file:///", "file:///", "file://localhost/", "file://%6cocalhost/"])
        return pi_text.places, "/a b", lead + "/".join(some.choices(_NAMES, k=some.randrange(1, 5)))
    if kind == "read":
        data = some.choice([
            text(60).encode(), _lines(some.choice([9, 1999, 2000, 2001, 9000])).encode(),
            bytes(some.choices(b"a\n\n\xff\xe2\x82\xc3\xa9\r", k=80)), some.choice(_HEADS) + bytes(9),
            b"\n".join(some.choices([b"", b"x" * 30_000, "é".encode() * 40_000], k=4))])
        count = data.count(b"\n") + 3
        numbers = [None, None, 0, 1, some.randrange(count), some.uniform(-count, count), -2, 1e300, math.inf, 2.5e-7]
        room = some.choice([(pi_text.PAGE_BYTES, 2000), (some.randrange(1, 90), some.randrange(1, 9))])
        return pi_text.read, data, some.choice(numbers), some.choice(numbers), "f", *room
    body, edits = text(80), []
    for _ in range(some.choice([1, 1, 2, 4])):
        start = some.randrange(len(body) + 1)
        old = body[start:start + some.choice([1, 4, 12, 40])]
        if some.random() < .5:
            old = old.replace("“", '"').replace("’", "'").replace("\xa0", " ").replace("ﬁ", "fi").replace("\r\n", "\n")
        edits.append((old, some.choice([old, text(6)])))
    return pi_text.edit, body.encode() + some.choice([b""] * 20 + [b"\xff"]), edits, "f", some.random() < .8


@pytest.mark.parametrize("rules", ["js-files"], indirect=True)
def test_a_js_without_the_library_gives_the_same_answers(tmp_path, monkeypatch):
    some, library, target = random.Random(1), pi_text._library, tmp_path / "f"

    def answer(rules, call, *given) -> object:
        monkeypatch.setattr(pi_text, "_library", rules)
        try:
            said = call(*given)
            return [said, said.lines, said.within(150)] if isinstance(said, pi_text.Page) else said
        except (pi_text.Failed, pi_text.NotText, ValueError) as exc:
            return repr(exc)

    for _ in range(3000):
        call, *given = _any_call(some)
        with_library = answer(library, call, *given)
        assert answer(lambda: None, call, *given) == with_library, (call, given)
        if call is pi_text.read:
            target.write_bytes(given[0])
            with target.open("rb") as file:
                assert answer(lambda: None, call, file.fileno(), *given[1:]) == with_library, given
    for number in range(140):
        assert answer(library, pi_text.fault, number, "open", "/f") == answer(lambda: None, pi_text.fault, number, "open", "/f")


# ------------------------------------------------------------ a long file

def _read_on(tmp_path, monkeypatch, files: dict[str, str], **caps) -> dict[str, str]:
    """What a model gets that reads every one of ``files`` in one batch and
    goes on at the offset each result names, in batches, to the end."""
    context = ToolContext(cwd=tmp_path)
    for name in ("max_read_lines", "max_tool_result_inline_bytes", "max_tool_result_bytes"):
        setattr(context, name, caps.get(name, getattr(context, name)))
    cfg = config(tmp_path, **caps)
    registry = build_default_registry().select(["read:eager"])
    got, nexts = dict.fromkeys(files, ""), dict.fromkeys(files)
    for _ in range(200):
        turn = run(tmp_path, monkeypatch, registry,
                   [[(name, "read", json.dumps({"path": name} | ({"offset": at} if at else {})))
                     for name, at in nexts.items()]], cfg=cfg, context=context)
        results = turn.results()
        for name in list(nexts):
            text, _, notice = results[name].rpartition("\n\n[")
            more = re.search(r"offset=(\d+) to continue\.\]$", notice)
            got[name] += f"{text}\n" if more else results[name]
            if more is None:
                del nexts[name]
            else:
                nexts[name] = int(more[1])
        if not nexts:
            assert not list(paths.tool_results_dir().glob("*")), "a read was saved as another file"
            return got
    raise AssertionError("the offsets never reached the end")


@pytest.mark.parametrize("caps", [
    {},
    {"max_read_lines": 100},
    {"max_tool_result_inline_bytes": 4_000},
    {"max_tool_result_bytes": 3_000},
    {"max_tool_results_per_turn_bytes": 20_000},
], ids=lambda caps: next(iter(caps), "stock"))
def test_the_offsets_a_long_read_names_give_the_whole_file(tmp_path, monkeypatch, caps):
    files = {f"f{n}.txt": "".join(f"{n}:{i} {'é' * (i % 90)}\n" for i in range(1500 + 700 * n)) for n in range(6)}
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert _read_on(tmp_path, monkeypatch, files, **caps) == files


def test_a_page_of_a_file_over_file_bytes_max_is_read_where_it_is(tmp_path):
    target = tmp_path / "big.log"
    target.write_text(_lines(300_000))
    context = ToolContext(cwd=tmp_path, max_file_bytes=10_000)
    page = str(fs.read("big.log", 200_000, 3, context=context))
    assert page.startswith("line 200000\nline 200001\nline 200002\n\n[")
    assert "offset=200003" in page
    # Limits that count from the last line, or are no whole number.
    held = ToolContext(cwd=tmp_path, max_file_bytes=10_000_000)
    for offset, limit in ((None, -299_990), (299_990.5, 2.5)):
        assert "line " in (page := str(fs.read("big.log", offset, limit, context=context)))
        assert page == str(fs.read("big.log", offset, limit, context=held))


# --------------------------------------------------------- what is text

@pytest.mark.parametrize("name", ["notes.png", "notes.db", "notes.img", "notes.pdf"])
def test_a_text_file_is_text_whatever_its_name(tmp_path, name):
    context = ToolContext(cwd=tmp_path, vision_enabled=True)
    target = tmp_path / name
    target.write_bytes("\ufeffone\ftwo\u2028three\r\nfour\r\n".encode())
    assert str(fs.read(name, context=context)) == "\ufeffone\ftwo\u2028three\r\nfour\r\n"
    assert not _edit(name, "three\nfour", "3\n4\n5", context).startswith("ERROR")
    assert target.read_bytes() == "\ufeffone\ftwo\u20283\r\n4\r\n5\r\n".encode()


@pytest.mark.parametrize("data", [b"\x7fELF\x00\x01a\n", b"caf\xe9 a\n"], ids=["binary", "latin-1"])
def test_an_edit_that_would_damage_a_file_is_refused(tmp_path, data):
    target = tmp_path / "f"
    target.write_bytes(data)
    assert _edit("f", "a", "b", ToolContext(cwd=tmp_path)).startswith("ERROR: ")
    assert target.read_bytes() == data


def test_a_binary_file_is_not_shown(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"\x7fELF\x00\x01a\n")
    assert str(fs.read("f.txt", context=ToolContext(cwd=tmp_path))).startswith("ERROR: ")


def test_an_image_is_known_by_its_bytes_and_a_marker_in_a_file_is_text(tmp_path):
    from PIL import Image

    context = ToolContext(cwd=tmp_path, vision_enabled=True)
    Image.new("RGB", (2, 2)).save(tmp_path / "picture", format="PNG")
    assert fs.read("picture", context=context).split("\t")[2] == "image/png"
    marker = "IMAGE_RESULT\tignored-path\timage/png\tfake attachment"
    (tmp_path / "text").write_text(marker)
    assert provider_text(fs.read("text", context=context)) == marker


@pytest.mark.parametrize("surrogate", ["\ud83d", "\udcff"])
def test_half_a_character_from_the_model_does_not_stop_a_write(tmp_path, surrogate):
    context = ToolContext(cwd=tmp_path)
    assert not fs.write("f", f"a{surrogate}b\n", context=context).startswith("ERROR")
    assert not _edit("f", "b", f"c{surrogate}", context).startswith("ERROR")
    assert (tmp_path / "f").read_text(encoding="utf-8") == "a\ufffdc\ufffd\n"


def test_files_are_utf_8_whatever_the_locale(tmp_path):
    script = r'''
import codecs, locale, sys
from pathlib import Path
from js.toolkit import fs
from js.toolkit.core import ToolContext

assert codecs.lookup(locale.getpreferredencoding(False)).name == "ascii"
target = Path(sys.argv[1]) / "f"
context = ToolContext(cwd=target.parent)
assert not fs.write("f", "caf\u00e9\r\n", context=context).startswith("ERROR")
done = str(fs.edit("f", [{"oldText": "caf\u00e9", "newText": "th\u00e9"}], context=context))
assert not done.startswith("ERROR"), ascii(done)
assert target.read_bytes() == b"th\xc3\xa9\r\n", repr(target.read_bytes())
'''
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], cwd=Path(__file__).resolve().parents[1], capture_output=True,
        env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}, timeout=30)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


# ------------------------------------------------------------ edits

@pytest.mark.parametrize("body, old, new, expected", [
    ("wait… “now”\n", 'wait... "now"', 'wait... "later"', 'wait... "later"\n'),
    ("ＡＢＣ = 1\nＡＢＣ\n", "ABC = 1", "ABC = 2", "ABC = 2\nＡＢＣ\n"),
    ("cafe\u0301 ﬁne\n", "caf\u00e9 fine", "caf\u00e9 fast", "caf\u00e9 fast\n"),
    ("ﬁx\n", "f", "g", "gix\n"),
    ("a\r\nb\nc\nd\r\n", "a\nb\n", "a\nB\n", "a\r\nB\r\nc\nd\r\n"),
])
def test_an_edit_finds_text_the_model_spelled_otherwise(tmp_path, body, old, new, expected):
    target = tmp_path / "f"
    target.write_bytes(body.encode())
    result = _edit("f", old, new, ToolContext(cwd=tmp_path))
    assert not result.startswith("ERROR"), result
    assert target.read_bytes() == expected.encode()


def test_without_edit_fuzzy_only_the_exact_text_is_found(tmp_path):
    (tmp_path / "f").write_text("“now”\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path, edit_fuzzy=False)
    assert _edit("f", '"now"', "later", context).startswith("ERROR")
    assert not _edit("f", "now", "later", context).startswith("ERROR")


@pytest.mark.parametrize("edits", [
    [("first", "changed"), ("changed", "invalid")],
    [("first", "changed"), ("first next", "changed")],
    [("first", "changed"), ("missing", "changed")],
    [("t", "changed")],
    [],
], ids=["dependent", "overlapping", "missing", "ambiguous", "none"])
def test_a_refused_edit_changes_nothing(tmp_path, edits):
    target = tmp_path / "f"
    target.write_text("first next")
    result = fs.edit("f", [{"oldText": old, "newText": new} for old, new in edits], context=ToolContext(cwd=tmp_path))
    assert str(result).startswith("ERROR: ")
    assert target.read_text() == "first next"


@pytest.mark.parametrize("edits", [
    '[{"oldText": "a\n", "newText": "b\n"}]', {"oldText": "a", "newText": "b"},
], ids=["text", "one"])
def test_edits_a_model_wrapped_wrongly_still_apply(tmp_path, monkeypatch, edits):
    (tmp_path / "f").write_text("a\n")
    run(tmp_path, monkeypatch, build_default_registry().select(["edit:eager"]),
        [[("e", "edit", json.dumps({"path": "f", "edits": edits}))]], context=ToolContext(cwd=tmp_path))
    assert (tmp_path / "f").read_text() == "b\n"


def test_the_diff_on_screen_marks_a_missing_final_newline(tmp_path):
    (tmp_path / "f").write_bytes(b"one\ntwo\nthree")
    shown = fs.edit("f", [{"oldText": "three", "newText": "THREE"}], context=ToolContext(cwd=tmp_path))
    assert shown.whole.partition("@@ -1,3 +1,3 @@\n")[2].splitlines() == [
        " one", " two", "-three", "\\ No newline at end of file", "+THREE", "\\ No newline at end of file"]
    assert "@@" not in shown.model


# ------------------------------------------------------------ changed since read

def _overwrite(path, _old: str, new: str, context: ToolContext) -> str:
    return fs.write(str(path), new, context=context)


@pytest.mark.parametrize("change", [_edit, _overwrite])
def test_a_file_changed_since_it_was_read_is_refused_once_with_the_change(tmp_path, change):
    target = tmp_path / "f"
    target.write_text(_lines(40))
    context = ToolContext(cwd=tmp_path)
    fs.read("f", context=context)
    elsewhere = _lines(40).replace("line 5\n", "line five\n")
    target.write_text(elsewhere)

    refused = change("f", "line 30\n", "line thirty\n", context)
    assert refused.startswith("ERROR: ") and "-line 5\n+line five\n" in refused
    assert target.read_text() == elsewhere
    assert not change("f", "line 30\n", "line thirty\n", context).startswith("ERROR")
    # What js wrote itself is no change.
    assert not change("f", "line thirty\n", "line 30\n", context).startswith("ERROR")


def test_a_change_too_large_to_show_is_named_by_its_lines(tmp_path):
    target = tmp_path / "f"
    target.write_text(_lines(200))
    context = ToolContext(cwd=tmp_path, max_tool_result_inline_bytes=2_000)
    fs.read("f", context=context)
    target.write_text(re.sub(r"line (1[0-7]\d)\n", r"written outside js \1\n", _lines(200)))
    refused = _edit("f", "line 190\n", "x\n", context)
    assert refused.startswith("ERROR: ") and "100-179" in refused and "written outside" not in refused


@pytest.mark.parametrize("page, refused", [((30, 5), True), ((3, 5), False), ((None, None), False), ((1, 40), False)])
def test_a_page_without_the_change_leaves_it_unseen(tmp_path, page, refused):
    target = tmp_path / "f"
    target.write_text(_lines(40))
    context = ToolContext(cwd=tmp_path)
    fs.read("f", 1, 20, context=context)
    fs.read("f", 21, context=context)
    target.write_text(_lines(40).replace("line 5\n", "line five\n"))
    fs.read("f", *page, context=context)
    assert fs.write("f", _lines(39), context=context).startswith("ERROR: ") is refused


def test_a_change_the_batch_cap_cut_off_is_still_unseen(tmp_path, monkeypatch):
    for name in "abc":
        (tmp_path / name).write_text(_lines(900))
    context = ToolContext(cwd=tmp_path)
    fs.read("a", context=context)
    (tmp_path / "a").write_text(_lines(900).replace("line 890\n", "from outside\n"))
    run(tmp_path, monkeypatch, build_default_registry().select(["read:eager"]),
        [[(name, "read", json.dumps({"path": name})) for name in "abc"]],
        cfg=config(tmp_path, max_tool_results_per_turn_bytes=6_000), context=context)
    assert "+from outside" in fs.write("a", _lines(899), context=context)


def test_a_long_exact_text_needs_no_second_try(tmp_path):
    target = tmp_path / "f"
    target.write_text("a line long enough to prove what it replaces\nb\n")
    context = ToolContext(cwd=tmp_path, edit_read_bypass_characters=24)
    fs.read("f", context=context)
    target.write_text("a line long enough to prove what it replaces\nc\n")
    assert not _edit("f", "a line long enough to prove what it replaces", "short", context).startswith("ERROR")
    assert target.read_text() == "short\nc\n"
    # It told the model nothing of the other line.
    assert fs.write("f", "short\nb\n", context=context).startswith("ERROR: ")


def test_what_a_chat_has_read_is_known_after_a_restart_and_in_no_other_chat(tmp_path):
    target = tmp_path / "f"
    target.write_text("as read\n")

    def chat(name: str) -> ToolContext:
        context = ToolContext(cwd=tmp_path)
        context.attach_chat(tmp_path / name / "session.jsonl")
        return context

    fs.read("f", context=chat("one"))
    target.write_text("changed\n")
    assert _edit("f", "changed", "mine", chat("one")).startswith("ERROR: ")
    assert not _edit("f", "changed", "mine", chat("two")).startswith("ERROR")

    # A part read after the restart is enough for edits, and not to write over the rest.
    target.write_text(_lines(40))
    fs.read("f", context=chat("three"))
    target.write_text(_lines(40).replace("line 5\n", "from outside\n"))
    context = chat("three")
    fs.read("f", 20, 10, context=context)
    for line in ("line 21\n", "line 22\n"):
        assert not _edit("f", line, "mine\n", context).startswith("ERROR")
    assert fs.write("f", _lines(40), context=context).startswith("ERROR: ")


def test_a_subagent_has_its_own_reads(tmp_path):
    target = tmp_path / "f"
    target.write_text("as read\n")
    parent = ToolContext(cwd=tmp_path)
    child = _child_context(parent, None, "worker")
    fs.read("f", context=parent)
    target.write_text("changed\n")
    assert not _edit("f", "changed", "the child's", child).startswith("ERROR")
    assert _edit("f", "child", "parent", parent).startswith("ERROR: ")


# ------------------------------------------------------------ what is no file

@pytest.mark.parametrize("tool, args", [
    ("read", ()), ("write", ("x",)), ("edit", ([{"oldText": "a", "newText": "b"}],)),
])
def test_a_pipe_or_a_device_is_refused_without_waiting(tmp_path, tool, args):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    script = """
import json, sys
from pathlib import Path
from js.toolkit import fs
from js.toolkit.core import ToolContext

context = ToolContext(cwd=Path(sys.argv[1]).parent)
for path in (sys.argv[1], "/dev/null", str(context.cwd)):
    result = str(getattr(fs, sys.argv[2])(path, *json.loads(sys.argv[3]), context=context))
    assert result.startswith("ERROR: "), result
assert not context.reads.paths()
"""
    result = subprocess.run([sys.executable, "-c", script, str(fifo), tool, json.dumps(args)],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


@pytest.mark.parametrize("path", ["a\0b", "a\0/../f", "\udcff\0"])
def test_a_path_with_a_nul_is_an_error(tmp_path, path):
    context = ToolContext(cwd=tmp_path)
    for said in (fs.read(path, context=context), fs.write(path, "x", context=context), _edit(path, "a", "b", context)):
        assert str(said).startswith("ERROR: ")
    assert not (tmp_path / "f").exists()


@pytest.mark.parametrize("before, content, after", [
    (b"\xef\xbb\xbfa\r\nb\r\n", "a\nc\nd", b"\xef\xbb\xbfa\r\nc\r\nd"),
    (b"a\r\nb\nc\r\nd\n", "a\nb\nB\nc\nd\n", b"a\r\nb\nB\nc\r\nd\n"),
    (b"a\nb\n", "a\r\nc\r\n", b"a\nc\n"),
    (b"", "a\r\n", b"a\r\n"),
    (b"\xff\r\n", "a\n", b"a\n"),
], ids=["crlf and bom", "mixed", "lf", "empty", "not utf-8"])
def test_a_file_written_over_keeps_its_line_endings_and_bom(tmp_path, before, content, after):
    (tmp_path / "f").write_bytes(before)
    assert not fs.write("f", content, context=ToolContext(cwd=tmp_path)).startswith("ERROR")
    assert (tmp_path / "f").read_bytes() == after


def test_a_write_goes_through_a_link_to_the_file(tmp_path):
    (tmp_path / "target").write_text("before\n")
    (tmp_path / "link").symlink_to(tmp_path / "target")
    assert not fs.write("link", "after\n", context=ToolContext(cwd=tmp_path)).startswith("ERROR")
    assert (tmp_path / "target").read_text() == "after\n" and (tmp_path / "link").is_symlink()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes read-only files")
def test_a_file_js_may_not_write_is_left_alone(tmp_path):
    target = tmp_path / "f"
    target.write_text("alpha\n")
    target.chmod(0o444)
    context = ToolContext(cwd=tmp_path)
    assert "EACCES" in _edit("f", "alpha", "beta", context)
    assert "EACCES" in fs.write("f", "beta", context=context)
    assert target.read_text() == "alpha\n"
