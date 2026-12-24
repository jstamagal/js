"""js/messages.py: a message keeps its values through its format, colour goes
to a terminal alone, and what fails is reported."""

from __future__ import annotations

import io
import re
import subprocess
from pathlib import Path

import pytest

from js import (
    cli,
    commit_helper,
    messages as msgs,
    tool_binaries,
    tooldiag,
    toolstats,
)
from js.promptexpand import expand_prompt
from js.toolkit import policy
from js.toolkit.registry import build_default_registry

ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return ANSI.sub("", text)


def test_format_specs_and_conversions_survive_painting():
    entry = msgs.Message("{fullness:.0%} {name!r}", banner=False)
    assert _plain(entry.line(fullness=0.5, name="x")) == entry.text(fullness=0.5, name="x")


def test_the_tools_table_names_an_undecided_tool():
    decisions = policy.resolve(build_default_registry().tools, ())
    rows = policy.render_table(decisions, {})
    unnamed = [d.tool.name for d in decisions if not any(re.search(rf"\b{d.tool.name}\b", row) for row in rows)]
    assert decisions and unnamed == []


def test_a_failed_directive_without_stderr_warns(capsys):
    assert expand_prompt("x !{sh exit 3} y", allow_code=True) == "x  y"
    err = _plain(capsys.readouterr().err)
    reason = msgs.DIRECTIVE_EXITED_SILENT.text(label="!{sh}", code=3)
    assert err == msgs.DIRECTIVE_NOT_EXPANDED.line(colour=False, error=reason) + "\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_the_commit_helper_speaks_in_entries(tmp_path, capsys):
    """A clean tree with no history, then a failed stage: each is
    reported, and in no colour."""
    _git(tmp_path, "init", "-q", "-b", "main")
    assert commit_helper.main(["-C", str(tmp_path), "survey"]) == 0
    out = capsys.readouterr().out
    assert msgs.SURVEY_CLEAN.text() in out
    assert msgs.SURVEY_NO_HISTORY.text() in out

    assert commit_helper.main(["-C", str(tmp_path), "stage", "nope.txt", "1"]) == 2
    err = capsys.readouterr().err.strip()
    assert err == msgs.STAGE_NO_CHANGES.text(path="nope.txt")
    assert "\x1b" not in out + err


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize(("main", "flag"), [
    (cli.main, "--help"), (cli.main, "--help-full"),
    (toolstats.main, "--help"), (tooldiag.main, "--help"),
])
def test_the_help_screens_print_and_exit_0(main, flag, capsys):
    with pytest.raises(SystemExit) as exc:
        main([flag])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip()


def test_a_bad_command_line_is_refused_by_name(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--no-such-flag"])
    assert exc.value.code == 2
    assert "--no-such-flag" in capsys.readouterr().err


def test_say_paints_a_terminal_and_nothing_else():
    terminal, pipe = _Terminal(), io.StringIO()
    msgs.say(msgs.NOT_SAVED_NO_RESUME, file=terminal)
    msgs.say(msgs.NOT_SAVED_NO_RESUME, file=pipe)
    assert terminal.getvalue() == msgs.NOT_SAVED_NO_RESUME.line() + "\n"
    assert pipe.getvalue() == msgs.NOT_SAVED_NO_RESUME.line(colour=False) + "\n"
    assert "\x1b" not in pipe.getvalue()


def test_the_urllib_fallback_is_an_entry_on_stderr_once_per_purpose(monkeypatch, capsys):
    monkeypatch.setattr(tool_binaries, "_URLLIB_FALLBACK_REPORTED", set())
    tool_binaries.warn_urllib_fallback("x")
    tool_binaries.warn_urllib_fallback("x")
    assert capsys.readouterr().err.splitlines() == [msgs.URLLIB_FALLBACK.line(colour=False, purpose="x")]
