"""Work the harness does once and reuses gives what doing it each time gives."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth
from rich.syntax import Syntax

from js import (
    capped_process,
    context_budget,
    fset,
    pieces,
    screen,
    setcmd,
    skills,
    text_layout,
    tool_args,
    tool_display,
)


@pytest.mark.parametrize("path", ["a.py", "lib/b.c", "m.h", "index.html", "Makefile", "r.rs", "p.pl", "d.m",
                                  "notes.md", "data.json", "noext", "z.unknownext", "CMakeLists.txt",
                                  "page.tpl", "x.php", "x.js", "x.css", "x.xhtml", "x.lasso8", "Dockerfile", ".bashrc"])
@pytest.mark.parametrize("body", ["int main(){}\n", "<html>{% block %}</html>", "@interface Foo\n@end\n", "foo :- bar.\n"])
def test_the_lexer_for_a_path_is_the_one_pygments_guesses(path, body):
    assert tool_display._path_lexer({"file_path": path}, body) == Syntax.guess_lexer(path, body)


def test_coloured_source_has_the_tokens_pygments_gives_it(tmp_path):
    # In a process of its own: a lexer made before `js.code_colours` is loaded, and one after, as either can come first.
    code = "\n".join(("import re  # x", "def f(a: int = 0x1F) -> str:", "    return f'{a!r:>4} é' + \"\\n\"", "/* c */ if [ $x -eq 1 ]; then",
                      "<b class='k'>t &amp; u</b> <script>var a = /r+/g;</script>", "key: [1, 2.5e3, true]", "# head", "```py", "x = 1", "```", "\"open"))
    script = f"""
from pygments.lexer import RegexLexer
from pygments.lexers import get_lexer_by_name
names = ["python", "bash", "javascript", "html", "yaml", "c", "markdown", "rust", "css", "c#"]
early = [get_lexer_by_name(name) for name in names]
stock = RegexLexer.get_tokens_unprocessed
want = [list(lexer.get_tokens({code!r})) for lexer in early]
from js import code_colours
def anew(kind):
    if "_tokens" in vars(kind):
        del kind._tokens
    return kind()
for made in (early, [anew(type(lexer)) for lexer in early]):
    for name, lexer, tokens in zip(names, made, want):
        assert list(lexer.get_tokens({code!r})) == tokens, name
assert RegexLexer.get_tokens_unprocessed is not stock
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert done.returncode == 0, done.stderr


def test_a_mail_is_coloured_the_same_whatever_was_coloured_before_it():
    from js.code_colours import coloured

    mail = 'Subject: hi\n\n{"a": true}\n--XX\n\nplain <b>body</b>\n--XX--\n'
    first = coloured(mail, "email", "monokai")
    coloured('Content-Type: multipart/mixed; boundary="XX"\n\n--XX\nContent-Type: text/html\n\n<b>x</b>\n--XX--\n', "email", "monokai")
    coloured('Content-Type: application/json\n\n{"a": true}\n', "email", "monokai")
    assert coloured(mail, "email", "monokai") == first


def test_the_names_lexers_share_are_the_ones_pygments_gives_them():
    from pygments.lexers import LEXERS, find_lexer_class

    shared: dict[str, set[str]] = {}
    for module, title, *_ in LEXERS.values():
        if names := find_lexer_class(title).alias_filenames:
            shared.setdefault(module, set()).update(names)
    assert {module: set(names) for module, names in tool_display.SHARED_NAMES.items()} == shared


@pytest.mark.parametrize("texts", [("a\t", "\tbc\t\td", "e\t"), ("12345678\t", "x"), ("漢\t", "é\t漢字\t", "z\t")])
def test_a_tab_stops_at_the_column_its_whole_line_gives_it(texts):
    line = "".join(texts)
    want = ""
    for char in line:
        want += " " * (text_layout.TAB - sum(map(get_cwidth, want)) % text_layout.TAB) if char == "\t" else char
    assert fset.to_plain(pieces.expanded([("", text) for text in texts])) == want


def test_several_colours_from_one_read_are_each_colour_looked_up_alone():
    names = ["COLOR_TOOL", "COLOR_ACCENT", "COLOR_OK", "COLOR_ERROR", "COLOR_PANEL", "PALETTE_03"]
    assert fset.hexes(names) == [fset.hex_for(name) for name in names]


@pytest.mark.parametrize("text", ["", "plain ascii", "x" * 300, "tab\there", "café", "漢字 wide", "bell\x07"])
def test_cells_counts_columns_the_same_for_ascii_and_any_other_text(text):
    assert text_layout.cells(text) == sum(get_cwidth(char) for char in fset.plain(text).expandtabs(text_layout.TAB))


@pytest.mark.parametrize("text", ["short", "exactly ten", "a much longer line that has to wrap somewhere"])
def test_a_line_that_fits_is_one_row_ending_at_its_end(text):
    cuts = text_layout.cut_points(text, len(text))
    assert cuts == [len(text)]
    assert text_layout.cut_points(text, 10)[-1] == len(text)


def test_a_config_line_applies_its_setting():
    store: dict = {}
    result = setcmd.apply_config_line(store, "set SCROLLBACK_LINES_MAX 123")
    assert result.changed and result.changed_keys == ["SCROLLBACK_LINES_MAX"]
    assert store["SCROLLBACK_LINES_MAX"] == 123
    unset = setcmd.apply_config_line(store, "set -SCROLLBACK_LINES_MAX", baseline={})
    assert unset.changed and "SCROLLBACK_LINES_MAX" not in json.dumps(store)


def test_schema_error_still_names_bad_arguments_and_a_bad_schema():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    assert tool_args.schema_error({"n": 1}, schema) is None
    assert "integer" in tool_args.schema_error({"n": "one"}, schema)
    assert tool_args.schema_error({"n": 2}, schema) is None
    assert tool_args.schema_error({}, {"type": "no-such-type"}) is not None


def test_a_wait_ends_with_the_process_and_gives_none_while_it_runs():
    quick = capped_process.start_capped([sys.executable, "-c", "raise SystemExit(3)"], None, cwd=None, cap=100)
    assert quick.wait(10).returncode == 3
    slow = capped_process.start_capped([sys.executable, "-c", "import time; time.sleep(30)"], None, cwd=None, cap=100)
    try:
        started = time.monotonic()
        assert slow.wait(0.2) is None
        assert time.monotonic() - started < 5
    finally:
        slow.send_kill()
        assert slow.wait(10) is not None


def test_a_capped_run_returns_its_output_as_soon_as_the_process_ends():
    started = time.monotonic()
    result = capped_process.run_capped(["sh", "-c", "printf out; printf err >&2"], None, timeout=10, cwd=None, cap=10_000)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"out", b"err")
    assert time.monotonic() - started < capped_process.READER_GRACE_S


def test_a_usage_anchor_holds_for_the_same_history_and_not_for_a_changed_one():
    history = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}]
    state = context_budget.TokenState()
    usage = type("Usage", (), {"input_tokens": 1000, "output_tokens": 10})()
    state.record_provider_usage(usage, messages=history)
    grown = [*history, {"role": "user", "content": "more"}]
    assert state.current_context_tokens(messages=grown)[1] is True
    copied = [dict(message) for message in grown]
    assert state.current_context_tokens(messages=copied)[1] is True
    rewritten = [{"role": "user", "content": "something else"}, *grown[1:]]
    assert state.current_context_tokens(messages=rewritten)[1] is False


def test_an_edited_skill_file_is_indexed_again(tmp_path):
    skill = tmp_path / "skills" / "tidy" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: tidy\ndescription: first words\n---\nbody\n", encoding="utf-8")
    assert skills._indexed(skill, "project").description == "first words"
    assert skills._indexed(skill, "project") is skills._indexed(skill, "project")
    skill.write_text("---\nname: tidy\ndescription: other words, longer\n---\nbody\n", encoding="utf-8")
    assert skills._indexed(skill, "project").description == "other words, longer"


def test_the_screen_redraw_cap_follows_its_setting():
    async def main() -> tuple[float | None, float | None]:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            def on_line(line: str) -> None:
                return None

            fset.bind_settings({"SCREEN_REDRAWS_MAX": 20})
            app, _scrollback = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None,
                on_line=on_line, on_interrupt=lambda: None, on_eof=lambda: None)
            capped = app.min_redraw_interval
            fset.bind_settings({"SCREEN_REDRAWS_MAX": 0})
            task = asyncio.ensure_future(app.run_async())
            await asyncio.sleep(0.1)
            app.invalidate()
            await asyncio.sleep(0.1)
            uncapped = app.min_redraw_interval
            app.exit()
            await task
            return capped, uncapped

    try:
        capped, uncapped = asyncio.run(main())
    finally:
        fset.bind_settings(None)
    assert capped == pytest.approx(1 / 20)
    assert uncapped is None


def test_a_parameter_description_is_what_its_file_says_now(tmp_path, monkeypatch):
    from js.toolkit import descriptions

    page = tmp_path / "thing.md"
    monkeypatch.setattr(descriptions, "_description_path", lambda name: page)
    page.write_text(f"The tool.\n{descriptions._PARAMETERS}\n### first\none\n\n### second\ntwo\n")
    assert descriptions.load_parameter_description("thing", "first") == "one"
    assert descriptions.load_parameter_description("thing", "second") == "two"
    with pytest.raises(ValueError):
        descriptions.load_parameter_description("thing", "third")
    page.write_text(f"The tool.\n{descriptions._PARAMETERS}\n### second\nchanged now\n")
    assert descriptions.load_parameter_description("thing", "second") == "changed now"
    with pytest.raises(ValueError):
        descriptions.load_parameter_description("thing", "first")
    page.write_text("")
    assert descriptions.load_parameter_description("thing", "second") == ""


def test_file_stamp_changes_with_the_file_and_is_none_without_it(tmp_path):
    from js import paths

    target = tmp_path / "f"
    assert paths.file_stamp(target) is None
    target.write_text("a")
    first = paths.file_stamp(target)
    target.write_text("ab")
    assert first is not None and paths.file_stamp(str(target)) != first


def _modules_after(code: str) -> set[str]:
    done = subprocess.run(
        [sys.executable, "-c", f"import sys\ntry:\n    {code}\nexcept SystemExit:\n    pass\n"
                               "print('\\n'.join(m for m in sys.modules if m.startswith('js.')), file=sys.stderr)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=True)
    return set(done.stderr.split())


def test_help_alone_does_not_load_the_run_modules():
    loaded = _modules_after("from js.entry import main; main(['--help'])")
    assert "js.cli" not in loaded


def test_the_command_line_loads_no_mode_it_does_not_run():
    loaded = _modules_after("import js.cli")
    assert not loaded & {"js.repl", "js.bench", "js.commit_cli", "js.verify"}
