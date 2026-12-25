"""Under `js -C DIR` a directive in prompt text that comes from a file the
jail lets tools write (the project's AGENTS.md, an agent directory in DIR)
is resolved inside the jail; one from a file outside it runs as ever."""

from __future__ import annotations

import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from jail_probe import bwrap_starts
from test_subagent_isolation import make_cfg

from js import jail, persona
from js.persona import PromptPart


@pytest.fixture
def jailed(tmp_path, monkeypatch):
    """A jail at tmp_path/foo, a Config that runs inline code there, and a
    file in the operator's home that the jail does not show."""
    if not bwrap_starts():
        pytest.skip("bubblewrap cannot start a jail here")
    (Path(os.environ["HOME"]) / "notes.txt").write_text("operator's notes")
    root = tmp_path / "foo"
    (root / ".js").mkdir(parents=True)
    (root / "inside.txt").write_text("in the jail")
    monkeypatch.chdir(root)
    jail.enter(root)
    return replace(make_cfg(tmp_path, "a", root), allow_inline_code=True, jail_bind=())


def expand(text: str, cfg, origin: Path) -> str:
    return persona.expand_agent_text(text, cfg, parts=(PromptPart(str(origin), text),))


@pytest.mark.parametrize("name", ["AGENTS.md", ".js/etc/agents/a/01-prompt.md"])
def test_code_in_a_file_in_dir_runs_in_the_jail(jailed, tmp_path, name):
    outside = tmp_path / "outside.txt"
    text = f"!{{sh echo x > {outside}; ls ~; pwd}}"

    out = expand(text, jailed, Path.cwd() / name)

    # It wrote the jail's own empty home, not the host's.
    assert not outside.exists()
    assert "notes.txt" not in out and str(Path.cwd()) in out


def test_code_in_a_file_outside_the_jail_runs_on_the_host(jailed, tmp_path):
    marker = tmp_path / "host.txt"

    out = expand(f"!{{sh echo x > {marker}; echo ran}} !{{py print('too')}}", jailed, tmp_path / "agents" / "a" / "01-prompt.md")

    assert out == "ran too" and marker.read_text() == "x\n"


def test_a_file_directive_in_a_file_the_jail_can_write_reads_only_the_jail(jailed):
    notes = Path(os.environ["HOME"]) / "notes.txt"
    text = f"[!{{file {notes}}}] [!{{file {Path.cwd() / 'inside.txt'}}}]"

    assert expand(text, jailed, Path.cwd() / "AGENTS.md") == "[] [in the jail]"
    assert expand(text, jailed, notes.parent / "01-prompt.md") == "[operator's notes] [in the jail]"


def test_only_the_part_the_jail_can_write_is_confined(jailed, tmp_path):
    host, outside = tmp_path / "host.txt", tmp_path / "outside.txt"
    mine = f"!{{sh echo x > {host}; echo host}}"
    theirs = f"!{{sh echo x > {outside}; echo jail}}"
    parts = (PromptPart(str(tmp_path / "agents" / "a" / "01-prompt.md"), mine),
             PromptPart(str(Path.cwd() / "AGENTS.md"), theirs))

    out = persona.expand_agent_text(f"{mine}\n\n{theirs}", jailed, parts=parts)

    assert out == "host\n\njail"
    assert host.exists() and not outside.exists()


def test_a_part_that_cannot_be_placed_confines_the_whole_text(jailed, tmp_path):
    outside = tmp_path / "outside.txt"
    parts = (PromptPart(str(Path.cwd() / "AGENTS.md"), "text that the prompt does not hold"),)

    persona.expand_agent_text(f"!{{sh echo x > {outside}}}", jailed, parts=parts)

    assert not outside.exists()


@pytest.mark.parametrize("subsystem,body", [
    ("python", "import os, pathlib; print(sorted(os.listdir(pathlib.Path.home())))"),
    ("py", "import pathlib; print(pathlib.Path.cwd())"),
])
def test_an_interpreted_snippet_runs_in_the_jail(jailed, subsystem, body):
    out = expand(f"```!{subsystem}\n{body}\n```", jailed, Path.cwd() / "AGENTS.md")

    assert out and "notes.txt" not in out


@pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler")
def test_a_compiled_snippet_runs_in_the_jail(jailed, tmp_path):
    outside = tmp_path / "outside.txt"
    body = ('#include <stdio.h>\nint main(void){FILE*f=fopen("PATH","w");'
            'if(f){fputs("x",f);fclose(f);}puts("ran");return 0;}').replace("PATH", str(outside))

    assert expand(f"```!c\n{body}\n```", jailed, Path.cwd() / "AGENTS.md") == "ran"
    assert not outside.exists()


def test_without_a_jail_every_directive_runs_as_ever(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = replace(make_cfg(tmp_path, "a", tmp_path), allow_inline_code=True)
    marker = tmp_path / "host.txt"

    out = expand(f"!{{sh echo x > {marker}; echo ran}}", cfg, tmp_path / "AGENTS.md")

    assert out == "ran" and marker.exists()
