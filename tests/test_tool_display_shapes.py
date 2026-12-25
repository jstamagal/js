"""What the screen shows of each tool's call and result.

Each test renders a call and its result whole, through
`tool_display.render_exchange`, and checks that nothing of either is lost:
the arguments a tool shows in a way of its own, every line of its program and
its result. A line number beside a file's text must be the right one. Where on
the screen they stand is not checked."""

from __future__ import annotations

import re

import pytest

from js import fset, messages as msgs, tool_display
from js.toolkit import tool_screen
from js.toolkit.presentation import command_counts

SGR = re.compile(r"\x1b\[[0-9;]*m")
UNKNOWN = "mcp_unknown_tool"
SHELL_RESULT = "{out}\n[exit {code}, 0.3s]"
EDITED = ("Successfully replaced 1 block(s) in a.py.\n--- a/x\n+++ b/x\n"
          "@@ -4,2 +4,2 @@\n-old text\n+new text\n context")
PAGE = "fourth row\nfifth row\nsixth row\n\n[34 more lines in file. Use offset=7 to continue.]"
# As chats saved before the tools were Pi's hold them.
PATCHED = ("patched /tmp/a.py (1 edit, hash abc123)\n--- a/x\n+++ b/x\n"
           "@@ -4,2 +4,2 @@\n-old text\n+new text\n context")
READ_RESULT = "4|fourth row\n5|fifth row\n6|sixth row\n[40 total lines; continue with start_line=7]"
FIVE_LINES = "\n".join(f"result row {n}" for n in range(1, 6))


def _rows(name: str, args: dict | None, result) -> list[str]:
    """The exchange's rows without colour, rail or blank rows."""
    text = tool_display.render_exchange(name, args, result, width=200)
    rows = [SGR.sub("", row).removeprefix(fset.setting_value("EXCHANGE_RAIL")).strip() for row in text.splitlines()]
    return [row for row in rows if row]


def _text(name: str, args: dict | None, result) -> str:
    return "\n".join(_rows(name, args, result))


def _in_order(rows: list[str], lines: list[str]) -> bool:
    """Every one of `lines` is on a row, each below the one before it."""
    below = iter(rows)
    return all(any(line in row for row in below) for line in lines)


def _numbered(rows: list[str], number: int, text: str) -> bool:
    """A row has `text`, and a line number beside it is `number`."""
    return any(text in row and set(re.findall(r"\d+", row.replace(text, ""))) <= {str(number)} for row in rows)


# -- the baseline ----------------------------------------------------------


def test_an_unknown_tool_shows_its_arguments_and_its_whole_result():
    args = {"path": "/srv/data/file.txt", "mode": "fast"}
    rows = _rows(UNKNOWN, args, FIVE_LINES)
    text = "\n".join(rows)
    assert "/srv/data/file.txt" in text and "mode" in text and "fast" in text
    assert _in_order(rows, FIVE_LINES.split("\n"))
    assert "4|fourth row" in _text(UNKNOWN, {}, READ_RESULT)
    assert "+new text" in _text(UNKNOWN, {}, PATCHED)


# -- file tools ------------------------------------------------------------


@pytest.mark.parametrize("args, result", [
    ({"path": "/srv/data/notes.txt", "offset": 4, "limit": 3}, PAGE),
    ({"file_path": "/srv/data/notes.txt", "start_line": 4, "end_line": 6}, READ_RESULT),
], ids=["read", "saved read"])
def test_read_shows_its_path_its_range_and_its_result_with_line_numbers(args, result):
    call = _text("read", args, None)
    assert "/srv/data/notes.txt" in call
    assert {"4", "6"} <= set(re.findall(r"\d+", call))
    rows = _rows("read", args, result)
    assert _numbered(rows, 4, "fourth row") and _numbered(rows, 5, "fifth row") and _numbered(rows, 6, "sixth row")


@pytest.mark.parametrize("name, args, result", [
    ("edit", {"path": "/srv/a.py", "edits": [{"oldText": "old text", "newText": "new text"}]}, EDITED),
    ("patch", {"file_path": "/srv/a.py", "old_string": "old text", "new_string": "new text"}, PATCHED),
], ids=["edit", "saved patch"])
def test_edit_shows_its_result_as_a_numbered_diff(name, args, result):
    rows = _rows(name, args, result)
    assert "/srv/a.py" in "\n".join(rows)
    assert _numbered(rows, 4, "old text") and _numbered(rows, 4, "new text")
    assert _numbered(rows, 5, "context")
    changed, _ = tool_screen.tool_output(name, result, args).diff
    assert [role for _, text, role in changed if "old text" in text] == ["removed"]
    assert [role for _, text, role in changed if "new text" in text] == ["added"]
    edits = _text(name, {"path": "/srv/a.py", "edits": [{}, {}, {}]}, result)
    assert msgs.plural(3, msgs.TOOL_EDIT_NOUN.words()) in edits


def test_an_edit_of_a_saved_chat_shows_what_it_was_asked_to_change():
    args = {"path": "/srv/a.py", "edits": [{"oldText": "old text", "newText": "new\ntext"}, {"oldText": "gone", "newText": ""}]}
    changed, _ = tool_screen.tool_output("edit", "Successfully replaced 2 block(s) in /srv/a.py.", args).diff
    assert [text.strip("+- ") for _, text, role in changed if role == "removed"] == ["old text", "gone"]
    assert [text.strip("+- ") for _, text, role in changed if role == "added"] == ["new", "text"]


def test_write_shows_the_file_it_writes_as_numbered_rows():
    full = _rows("write", {"path": "/srv/w.txt", "content": "alpha\nbeta\ngamma\n"}, "wrote it")
    text = "\n".join(full)
    assert "/srv/w.txt" in text and msgs.plural(3, msgs.TOOL_LINE_NOUN.words()) in text
    assert _numbered(full, 1, "alpha") and _numbered(full, 3, "gamma")
    one_line = _rows("write", {"path": "/srv/w.txt", "content": "solo"}, "wrote it")
    assert _numbered(one_line, 1, "solo")


# -- shell and fetch -------------------------------------------------------


def test_shell_shows_its_command_and_its_output():
    result = SHELL_RESULT.format(code=0, out="compiled\nlinked\na warning")
    full = _rows("shell", {"command": "just build", "description": "build it"}, result)
    assert "just build" in "\n".join(full)
    assert _in_order(full, ["compiled", "linked", "a warning"])


def test_a_failed_shell_command_shows_its_exit_and_its_output():
    result = SHELL_RESULT.format(code=2, out="no such file")
    output = tool_screen.tool_output("shell", result)
    assert output.exit_code == 2 and output.failed
    text = _text("shell", {"command": "ls /missing"}, result)
    assert "no such file" in text and msgs.TOOL_EXIT_CODE.words(exit_code=2) in text


def test_a_shell_command_counts_as_what_its_first_program_does():
    for command, kind in (("rg -n x src | head", "search"), ("cd /srv && git grep x", "search"), ("cat a b", "read"),
                          ("sed -n 1,9p a.py", "read"), ("ls -la", "list"), ("git status --short", "run"), ("", "run"),
                          # What writes a file is no reading.
                          ("cat > a <<EOF\nx\nEOF", "run"), ("sed -i s/a/b/ a.py", "run"), ("find . -delete", "run"),
                          ("rg x 2>/dev/null", "search"), ("rg x 2>&1 | tail", "search")):
        assert command_counts({"command": command}) == kind, command
    assert command_counts({"command": None}) == "run"


def test_a_program_is_shown_whole():
    programs = {"shell": "command", "terminal_session": "command", "kernel": "code", "toolbox": "source"}
    for name, key in programs.items():
        rows = _rows(name, {key: "echo one\necho two\necho three"}, "done")
        assert _in_order(rows, ["echo one", "echo two", "echo three"]), name
        assert "echo one" in _text(name, {key: "echo one"}, "done"), name


def test_fetch_and_browse_show_the_url():
    for name in ("fetch", "browse"):
        args = {"url": "https://example.org/some/page", "path": "/srv/ignored"}
        assert "https://example.org/some/page" in _text(name, args, "page text")


# -- search ----------------------------------------------------------------


def test_a_search_shows_what_it_looks_for():
    searches = {
        "fs_search": ("pattern", "needle.*"),
        "serper_search": ("query", "the query"),
        "docs_search": ("topic", "the topic"),
    }
    for name, (key, value) in searches.items():
        text = _text(name, {"path": "/srv/elsewhere", key: value}, FIVE_LINES)
        assert value in text and "/srv/elsewhere" in text, name


# -- subagent and swarm tools -----------------------------------------------


def test_a_message_shows_what_it_said_and_the_result():
    said = {"send": ("to", "bob", "text"), "post_task": ("title", "Fix it", "body"),
            "finish_task": ("id", 7, "result")}
    for name, (key, value, arg) in said.items():
        text = _text(name, {key: value, arg: "first said\nsecond said"}, "acknowledged")
        assert str(value) in text, name
        assert "first said" in text and "second said" in text and "acknowledged" in text, name


def test_a_subagent_call_shows_its_agent():
    args = {"tasks": ["look around"], "agent_id": "helper"}
    assert "helper" in _text("task", args, "found it")


def test_claim_and_release_show_their_key():
    for name in ("claim", "release"):
        text = _text(name, {"key": "build-lock", "path": "/srv/x"}, "ok")
        assert "build-lock" in text and "/srv/x" in text, name


# -- the rest --------------------------------------------------------------


def test_skill_shows_its_name():
    assert "reviewing" in _text("skill", {"name": "reviewing"}, "loaded")
