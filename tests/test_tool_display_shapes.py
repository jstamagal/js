"""Which shape the screen gives each tool's call and result.

Each test renders a call and its result whole, through
`tool_display.render_exchange`, and checks the shape the renderer chose: what
the header carries, and whether the program or the result is a panel, a
numbered file view or a diff. A tool the screen knows nothing about is the
baseline the shapes differ from."""

from __future__ import annotations

import re

from js import fset, tool_display
from js.toolkit import tool_screen
from js.toolkit.presentation import command_counts

SGR = re.compile(r"\x1b\[[0-9;]*m")
UNKNOWN = "mcp_unknown_tool"
SHELL_RESULT = "{out}\n[exit {code}, 0.3s]"
PATCHED = ("patched /tmp/a.py (1 edit, hash abc123)\n--- a/x\n+++ b/x\n"
           "@@ -4,2 +4,2 @@\n-old text\n+new text\n context")
READ_RESULT = "4|fourth row\n5|fifth row\n6|sixth row\n[40 total lines; continue with start_line=7]"
FIVE_LINES = "\n".join(f"result row {n}" for n in range(1, 6))


def _rows(name: str, args: dict | None, result) -> list[str]:
    """The exchange's rows without colour, rail or blank rows."""
    text = tool_display.render_exchange(name, args, result, width=200)
    rows = [SGR.sub("", row).removeprefix(fset.setting_value("EXCHANGE_RAIL")).strip() for row in text.splitlines()]
    return [row for row in rows if row]


def _header(rows: list[str]) -> str:
    return rows[0]


def _numbered(rows: list[str], number: int, text: str) -> bool:
    """A row of a numbered view: the number, then `text`."""
    return any(re.fullmatch(rf"{number}\s+{re.escape(text)}", row) for row in rows)


def _listed(header: str, arg: str) -> bool:
    """The header lists `arg` among the other arguments as `arg=value`."""
    return re.search(rf"[(,] ?{arg}=", header) is not None


# -- the baseline ----------------------------------------------------------


def test_an_unknown_tool_shows_its_path_lists_its_arguments_and_shows_its_result_as_a_panel():
    args = {"path": "/srv/data/file.txt", "mode": "fast"}
    rows = _rows(UNKNOWN, args, FIVE_LINES)
    assert "/srv/data/file.txt" in _header(rows) and _listed(_header(rows), "mode")
    assert rows[1:6] == FIVE_LINES.split("\n")
    assert "4|fourth row" in _rows(UNKNOWN, {}, READ_RESULT)
    assert "+new text" in _rows(UNKNOWN, {}, PATCHED)


# -- file tools ------------------------------------------------------------


def test_read_shows_its_path_its_range_and_its_result_as_numbered_file_rows():
    args = {"file_path": "/srv/data/notes.txt", "start_line": 4, "end_line": 6}
    rows = _rows("read", args, READ_RESULT)
    header = _header(rows)
    assert "/srv/data/notes.txt" in header
    assert "4" in header and "6" in header
    assert _numbered(rows, 5, "fifth row")
    assert not any("|" in row or "start_line=7" in row for row in rows[1:])


def test_patch_shows_its_result_as_a_numbered_diff():
    args = {"file_path": "/srv/a.py", "old_string": "old text", "new_string": "new text"}
    rows = _rows("patch", args, PATCHED)
    assert "/srv/a.py" in _header(rows)
    assert _numbered(rows, 4, "- old text") and _numbered(rows, 4, "+ new text")
    assert _numbered(rows, 5, "context")
    assert "3" in _header(_rows("patch", {"file_path": "/srv/a.py", "edits": [{}, {}, {}]}, PATCHED))


def test_write_shows_the_file_it_writes_as_numbered_rows():
    full = _rows("write", {"file_path": "/srv/w.txt", "content": "alpha\nbeta\ngamma\n"}, "wrote it")
    header = _header(full)
    assert "/srv/w.txt" in header and "3" in header and not _listed(header, "content")
    assert _numbered(full, 1, "alpha") and _numbered(full, 3, "gamma")
    one_line = _rows("write", {"file_path": "/srv/w.txt", "content": "solo"}, "wrote it")
    assert _numbered(one_line, 1, "solo")


# -- shell and fetch -------------------------------------------------------


def test_shell_shows_its_command_and_its_output_without_the_exit_line():
    result = SHELL_RESULT.format(code=0, out="compiled\nlinked\na warning")
    full = _rows("shell", {"command": "just build", "description": "build it"}, result)
    assert "just build" in _header(full)
    assert full[1:4] == ["compiled", "linked", "a warning"]
    assert not any("[exit" in row for row in full)


def test_a_failed_shell_command_shows_its_exit_and_its_output():
    result = SHELL_RESULT.format(code=2, out="no such file")
    output = tool_screen.tool_output("shell", result)
    assert output.exit_code == 2 and output.failed
    rows = _rows("shell", {"command": "ls /missing"}, result)
    assert "no such file" in rows[1] and "2" in rows[2]


def test_a_shell_command_counts_as_what_its_first_program_does():
    for command, kind in (("rg -n x src | head", "search"), ("cd /srv && git grep x", "search"), ("cat a b", "read"),
                          ("sed -n 1,9p a.py", "read"), ("ls -la", "list"), ("git status --short", "run"), ("", "run"),
                          # What writes a file is no reading.
                          ("cat > a <<EOF\nx\nEOF", "run"), ("sed -i s/a/b/ a.py", "run"), ("find . -delete", "run"),
                          ("rg x 2>/dev/null", "search"), ("rg x 2>&1 | tail", "search")):
        assert command_counts({"command": command}) == kind, command
    assert command_counts({"command": None}) == "run"


def test_a_program_shows_its_first_line_on_the_header_and_all_of_it_as_a_panel():
    programs = {"shell": "command", "terminal_session": "command", "kernel": "code", "toolbox": "source"}
    for name, key in programs.items():
        args = {key: "echo one\necho two\necho three"}
        rows = _rows(name, args, "done")
        assert "echo one" in _header(rows) and "echo two" not in _header(rows), name
        assert rows[1:4] == ["echo one", "echo two", "echo three"], name
        one = _rows(name, {key: "echo one"}, "done")
        assert "echo one" in _header(one) and "echo one" not in one[1:], name


def test_fetch_and_browse_show_the_url():
    for name in ("fetch", "browse"):
        args = {"url": "https://example.org/some/page", "path": "/srv/ignored"}
        assert "https://example.org/some/page" in _header(_rows(name, args, "page text"))


# -- search ----------------------------------------------------------------


def test_a_search_shows_what_it_looks_for_on_the_header():
    searches = {
        "fs_search": ("pattern", "needle.*"),
        "serper_search": ("query", "the query"),
        "docs_search": ("topic", "the topic"),
    }
    for name, (key, value) in searches.items():
        args = {"path": "/srv/elsewhere", key: value}
        header = _header(_rows(name, args, FIVE_LINES))
        assert value in header and not _listed(header, key), name
        assert _listed(header, "path"), name


# -- subagent and swarm tools -----------------------------------------------


def test_a_message_shows_what_it_said_and_the_result():
    said = {"send": ("to", "bob", "text"), "post_task": ("title", "Fix it", "body"),
            "finish_task": ("id", 7, "result")}
    for name, (key, value, arg) in said.items():
        args = {key: value, arg: "first said\nsecond said"}
        full = _rows(name, args, "acknowledged")
        assert str(value) in _header(full) and not _listed(_header(full), arg), name
        assert "first said" in full and "acknowledged" in full, name


def test_a_subagent_call_shows_its_agent():
    args = {"tasks": ["look around"], "agent_id": "helper"}
    assert "helper" in _header(_rows("task", args, "found it"))


def test_claim_and_release_show_their_key():
    for name in ("claim", "release"):
        header = _header(_rows(name, {"key": "build-lock", "path": "/srv/x"}, "ok"))
        assert "build-lock" in header and _listed(header, "path"), name


# -- the rest --------------------------------------------------------------


def test_skill_shows_its_name():
    assert "reviewing" in _header(_rows("skill", {"name": "reviewing"}, "loaded"))
