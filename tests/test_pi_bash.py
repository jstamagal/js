"""Pi bash behavior through the harness tool contract."""

import re

import pytest

from js.toolkit import pi_bash
from js.toolkit.core import ToolContext, call_tool


def run(cwd, command, paranoid_mode="off", **kwargs):
    return call_tool(pi_bash.tools()[0], {"command": command, **kwargs},
                     ToolContext(cwd=cwd, paranoid_mode=paranoid_mode))


def test_command_schema_and_combined_output(tmp_path):
    schema = pi_bash.tools()[0].openai_spec()["function"]["parameters"]
    assert schema["required"] == ["command"]
    assert set(schema["properties"]) == {"command", "timeout"}
    out = run(tmp_path, "printf first; printf second >&2; printf third; false | true")
    assert not out.is_error
    assert out.dehydrated() == "firstsecondthird"
    failed = run(tmp_path, "exit 17")
    assert failed.is_error and "17" in failed.dehydrated()


def test_timeout_terminates_process_group(tmp_path):
    result = run(tmp_path, "printf started; sleep 5", timeout=0.1)
    assert result.is_error and "started" in result.dehydrated()
    assert "0.1" in result.dehydrated()


def test_tail_and_full_output(tmp_path, monkeypatch):
    monkeypatch.setattr(ToolContext, "tool_results_dir", tmp_path / "spills")
    total = pi_bash._MAX_LINES + 3
    result = run(tmp_path, f"seq {total}")
    assert not result.is_error
    lines = result.dehydrated().splitlines()
    assert lines[:pi_bash._MAX_LINES] == [str(i) for i in range(4, total + 1)]
    [saved] = (tmp_path / "spills").iterdir()
    note = "\n".join(lines[pi_bash._MAX_LINES:])
    assert str(saved) in note
    # Which lines are shown.
    assert {"4", str(total)} <= set(re.findall(r"\d+", note.replace(str(saved), "")))
    assert saved.read_text().splitlines() == [str(i) for i in range(1, total + 1)]


def test_long_line_keeps_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(ToolContext, "tool_results_dir", tmp_path / "spills")
    result = run(tmp_path, "head -c 180000 /dev/zero | tr '\\0' x; printf last")
    text, _, note = result.dehydrated().partition("\n")
    assert text == "x" * (pi_bash._MAX_BYTES - 4) + "last"
    [saved] = (tmp_path / "spills").iterdir()
    assert str(saved) in note


@pytest.mark.parametrize(("mode", "shown"), [("off", "private value"), ("on", "unset")])
def test_shell_environment_follows_paranoid_mode(tmp_path, monkeypatch, mode, shown):
    monkeypatch.setenv("JS_PI_UNLISTED", "private value")
    assert run(tmp_path, 'printf "%s" "${JS_PI_UNLISTED-unset}"', paranoid_mode=mode).dehydrated() == shown


def test_timeout_covers_background_writer_after_shell_exit(tmp_path):
    result = run(tmp_path, "(while true; do echo tick; sleep 0.02; done) &", timeout=0.3)
    assert result.is_error and "0.3" in result.dehydrated()
