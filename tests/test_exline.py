"""The vi input buffer's `:` ex line: ex commands act on the buffer, command
words go to the command table, program names edit the buffer."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import subprocess
import sys
from dataclasses import replace

import pytest
from repl_driver import record_turns, run_async

from js import exline, pastes, paths, setting_values, settings
from js.config import from_env


class FakeEditor:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.sent: list[str] = []

    def insert(self, text: str) -> None:
        self.text += text

    async def submit(self) -> None:
        self.sent.append(self.text)
        self.text = ""

    async def run(self, argv: list[str]) -> int:
        return subprocess.run(argv, check=False).returncode


def test_ex_table_accepts_an_assembly_command():
    editor = FakeEditor("draft")

    async def clear(arg, editor, dispatch):
        editor.text = ""

    asyncio.run(exline.run_ex("clear", editor, is_command=lambda verb: False,
                             dispatch=None, commands={"clear": clear}))
    assert editor.text == ""


def _run(line: str, editor: FakeEditor, dispatched: list[str] | None = None, commands=("set", "quit")):
    async def dispatch(command_line: str) -> None:
        (dispatched if dispatched is not None else []).append(command_line)

    asyncio.run(exline.run_ex(line, editor, is_command=lambda verb: verb in commands, dispatch=dispatch))


def _program(tmp_path, name: str, body: str) -> None:
    """An executable on PATH that edits the file it is given."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / name
    script.write_text(f"#!{sys.executable}\nimport sys, pathlib\np = pathlib.Path(sys.argv[-1])\n{body}\n",
                      encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"


def test_w_writes_the_buffer_and_keeps_it(tmp_path):
    editor = FakeEditor("draft line")
    target = tmp_path / "draft.txt"

    _run(f"w {target}", editor)
    _run("w", editor)

    assert target.read_text(encoding="utf-8").strip() == "draft line"
    assert (paths.notes_dir() / exline.BUFFER_FILE).read_text(encoding="utf-8").strip() == "draft line"
    assert editor.text == "draft line"
    assert editor.sent == []


@pytest.mark.parametrize("verb", ["w", "wq", "e"])
def test_ex_file_operations_include_collapsed_paste_content(tmp_path, monkeypatch, verb):
    pasted = "\n".join(f"row {n}" for n in range(30))
    editor = FakeEditor(f"review {pastes.keep(pasted, 10)}")
    target = tmp_path / "draft.txt"
    written = []

    async def inspect_file(argv):
        from pathlib import Path

        written.append(Path(argv[-1]).read_text(encoding="utf-8"))
        return 0

    monkeypatch.setattr(editor, "run", inspect_file)
    _run("e" if verb == "e" else f"{verb} {target}", editor)
    content = written[0] if verb == "e" else target.read_text(encoding="utf-8")
    assert content.removesuffix("\n") == f"review {pasted}"


def test_external_edit_preserves_literal_markers_inside_collapsed_pastes(monkeypatch):
    with pastes.using_store({}):
        literal = pastes.keep("other pasted content", 10)
        pasted = f"quoted marker: {literal}\n" + "row\n" * 12 + "last row"
        editor = FakeEditor(pastes.keep(pasted, 10))

        async def unchanged(argv):
            return 0

        monkeypatch.setattr(editor, "run", unchanged)
        asyncio.run(exline.edit_buffer(editor, ["unused"]))

        assert pastes.expand(editor.text) == pasted


def test_x_sends_the_buffer():
    editor = FakeEditor("send me")

    _run("x", editor)

    assert editor.sent == ["send me"]


def test_q_quits_through_the_command_table():
    dispatched: list[str] = []

    _run("q", FakeEditor(), dispatched)

    assert dispatched == ["/quit"]


def test_command_words_dispatch_through_the_table():
    dispatched: list[str] = []
    editor = FakeEditor("unsent")

    _run("set model some/model", editor, dispatched)

    assert dispatched == ["/set model some/model"]
    assert editor.text == "unsent"
    assert editor.sent == []


@pytest.mark.parametrize("verb", ["set", "Set"])
def test_ex_set_model_changes_the_model(tmp_path, monkeypatch, verb):
    """`:set model X` from the ex line reaches the live model; the table's verbs
    are case-insensitive there as everywhere."""
    monkeypatch.chdir(tmp_path)
    cfg = replace(from_env(), session_file=tmp_path / "session.jsonl")
    turns = record_turns(monkeypatch)

    async def typing(enter, ex):
        await ex(f"{verb} model new/model", FakeEditor())
        await enter("hello")

    run_async(monkeypatch, cfg, typing, model="old/model", live_settings=settings.seed_defaults())

    [turn] = turns
    assert turn.cfg.model == "new/model"


def test_program_name_edits_the_buffer_and_returns_it_unsent(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.environ["PATH"])
    _program(tmp_path, "fakevim", "p.write_text(p.read_text() + ' edited\\n')")
    editor = FakeEditor("hello")
    dispatched: list[str] = []

    _run("fakevim", editor, dispatched)

    assert editor.text == "hello edited"
    assert editor.sent == []
    assert dispatched == []


def test_editor_argv_prefers_setting_then_visual_then_editor(monkeypatch):
    monkeypatch.setenv("VISUAL", "visual -f")
    monkeypatch.setenv("EDITOR", "editor")
    monkeypatch.setattr(exline.shutil, "which", lambda name: f"/bin/{name}")
    live = {"EDITOR_PROGRAM": 'configured "two words"'}
    settings.bind_live_settings(live)
    assert exline.editor_argv() == ["configured", "two words"]
    live["EDITOR_PROGRAM"] = ""
    assert exline.editor_argv() == ["visual", "-f"]
    monkeypatch.delenv("VISUAL")
    assert exline.editor_argv() == ["editor"]


def test_editor_argv_passes_over_a_blank_variable(monkeypatch):
    monkeypatch.setattr(exline.shutil, "which", lambda name: f"/bin/{name}")
    settings.bind_live_settings({})
    monkeypatch.setenv("VISUAL", "   ")
    monkeypatch.setenv("EDITOR", "editor -w")
    assert exline.editor_argv() == ["editor", "-w"]
    monkeypatch.setenv("EDITOR", " ")
    assert exline.editor_argv() == ["/bin/nvim"]


@pytest.mark.parametrize("missing", range(5))
def test_editor_argv_probes_path_in_order(monkeypatch, missing):
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    settings.bind_live_settings({})
    candidates = ["nvim", "vim", "vi", "nano"]
    seen = []

    def which(name):
        seen.append(name)
        return f"/bin/{name}" if name in candidates[missing:] else None

    monkeypatch.setattr(exline.shutil, "which", which)
    if missing < len(candidates):
        assert exline.editor_argv() == [f"/bin/{candidates[missing]}"]
    else:
        with pytest.raises(ValueError) as error:
            exline.editor_argv()
        assert error.value.args[0].message is exline.msgs.EDITOR_NOT_CONFIGURED
    assert seen == candidates[:missing + 1]


@pytest.mark.parametrize("program", ["nvim '", "   "])
def test_editor_program_setting_refuses_unsplittable_or_empty(program):
    spec = settings.SPEC_BY_KEY["EDITOR_PROGRAM"]

    value, error = setting_values.coerce_value(spec, program)
    assert value is None and error
    assert setting_values.coerce_value(spec, 'nvim -c "set ft=markdown"') == ('nvim -c "set ft=markdown"', None)


def test_invalid_explicit_editor_is_reported_before_launch(monkeypatch):
    settings.bind_live_settings({"EDITOR_PROGRAM": "missing-editor"})
    monkeypatch.setattr(exline.shutil, "which", lambda name: None)
    with pytest.raises(ValueError) as error:
        exline.editor_argv()
    assert error.value.args[0].message is exline.msgs.EDITOR_NOT_FOUND


def test_e_opens_editor_on_the_buffer_and_returns_it_unsent(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.environ["PATH"])
    _program(tmp_path, "fakeed", "p.write_text('written in the editor\\nsecond line\\n')")
    monkeypatch.setenv("VISUAL", "fakeed")
    editor = FakeEditor("start")

    _run("e", editor)

    assert editor.text == "written in the editor\nsecond line"
    assert editor.sent == []


def test_r_inserts_a_file(tmp_path):
    source = tmp_path / "snippet.txt"
    source.write_text("inserted", encoding="utf-8")
    editor = FakeEditor("before ")

    _run(f"r {source}", editor)

    assert editor.text == "before inserted"


def test_unknown_word_changes_nothing():
    editor = FakeEditor("keep")
    dispatched: list[str] = []

    _run("definitely-not-a-program-xyz", editor, dispatched)

    assert editor.text == "keep"
    assert dispatched == []


def test_n_appends_a_timestamped_note_and_sends_nothing():
    editor = FakeEditor("the message")
    dispatched: list[str] = []

    _run("n remember the milk", editor, dispatched)
    _run("n second", editor, dispatched)

    lines = (paths.notes_dir() / exline.NOTES_FILE).read_text(encoding="utf-8").splitlines()
    assert [re.sub(r"^\[[^\]]+\] ", "", line) for line in lines] == ["remember the milk", "second"]
    assert all(re.match(r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] ", line) for line in lines)
    assert editor.text == "the message"
    assert editor.sent == []
    assert dispatched == []


def test_bare_n_opens_the_notes_file_in_the_editor(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.environ["PATH"])
    _program(tmp_path, "fakeed", "p.write_text(p.read_text() + 'typed in the notes buffer\\n')")
    monkeypatch.setenv("VISUAL", "fakeed")
    exline.append_note("first")
    editor = FakeEditor("the message")

    _run("n", editor)

    notes = (paths.notes_dir() / exline.NOTES_FILE).read_text(encoding="utf-8")
    assert notes.endswith("typed in the notes buffer\n")
    assert editor.text == "the message"
    assert editor.sent == []


@pytest.mark.parametrize("line,expected", [("q!", "/quit"), ("w!", None), ("e!", None)])
def test_force_forms_do_what_the_plain_verb_does(tmp_path, monkeypatch, line, expected):
    editor = FakeEditor("text")
    dispatched: list[str] = []
    said: list = []
    monkeypatch.setattr(exline.msgs, "say", lambda message, **fields: said.append(message))
    if line == "e!":
        _program(tmp_path, "fakeed", "p.write_text('edited')")
        monkeypatch.setattr(exline, "editor_argv", lambda: ["fakeed"])
    _run(line, editor, dispatched)
    assert exline.msgs.EX_UNKNOWN not in said
    if expected:
        assert dispatched == [expected]
    if line == "w!":
        assert (paths.notes_dir() / exline.BUFFER_FILE).read_text(encoding="utf-8").strip() == "text"
    if line == "e!":
        assert editor.text == "edited"


def test_wq_writes_then_sends(tmp_path):
    editor = FakeEditor("final")
    target = tmp_path / "out.txt"
    _run(f"wq {target}", editor)
    assert target.read_text(encoding="utf-8").strip() == "final"
    assert editor.sent == ["final"]


def test_an_editor_that_exits_nonzero_leaves_the_buffer_alone(tmp_path, monkeypatch):
    """vim's :cq aborts the edit; the half-edited file must not replace the buffer."""
    _program(tmp_path, "abortive", "p.write_text('half edited')\nsys.exit(1)")
    editor = FakeEditor("original")
    _run("abortive", editor)
    assert editor.text == "original"


def test_ex_program_policy_can_refuse_a_program(monkeypatch):
    editor = FakeEditor("buffer")
    calls = []
    monkeypatch.setattr(exline.shutil, "which", lambda name: "/bin/" + name)
    async def dispatch(line):
        raise AssertionError(line)
    def allowed(name):
        calls.append(name)
        return False
    asyncio.run(exline.run_ex("editor", editor, is_command=lambda name: False,
                              dispatch=dispatch, program_allowed=allowed))
    assert calls == ["editor"]
    assert editor.text == "buffer" and editor.sent == []
