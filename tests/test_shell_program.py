"""The shell tool runs `SHELL_PROGRAM`, with pipefail where the shell has it,
gives the command all of js's environment with PARANOID_MODE off, and with it
on names the filtered environment only when the command asked for it."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from js.toolkit import ToolContext, shell

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
needs_zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is not installed")


def _exit_code(result: str) -> int:
    for line in result.splitlines():
        if line.startswith("exit="):
            return int(line.split("=", 1)[1])
    raise AssertionError(f"no exit line in {result!r}")


def _shell_line(result: str) -> str:
    return result.splitlines()[0]


@needs_bash
def test_default_context_runs_bash(tmp_path):
    result = shell.shell('printf %s "${BASH_VERSION:+is-bash}"', context=ToolContext(cwd=tmp_path))

    assert Path(_shell_line(result).removeprefix("shell=")).name == "bash"
    assert "is-bash" in result


@needs_zsh
def test_shell_program_zsh_runs_zsh(tmp_path):
    context = ToolContext(cwd=tmp_path, shell_program="zsh")

    result = shell.shell('printf %s "${ZSH_VERSION:+is-zsh}"', context=context)

    assert Path(_shell_line(result).removeprefix("shell=")).name == "zsh"
    assert "is-zsh" in result


@needs_bash
def test_bash_pipeline_reports_the_failing_stage(tmp_path):
    result = shell.shell("false | cat", context=ToolContext(cwd=tmp_path, shell_program="bash"))

    assert _exit_code(result) == 1


@needs_zsh
def test_zsh_pipeline_reports_the_failing_stage(tmp_path):
    result = shell.shell("false | cat", context=ToolContext(cwd=tmp_path, shell_program="zsh"))

    assert _exit_code(result) == 1


def test_sh_runs_without_pipefail(tmp_path):
    result = shell.shell("false | cat", context=ToolContext(cwd=tmp_path, shell_program="/bin/sh"))

    assert _exit_code(result) == 0


def test_missing_shell_program_is_an_error(tmp_path):
    context = ToolContext(cwd=tmp_path, shell_program="no-such-shell-js-test")

    result = shell.shell("true", context=context)

    assert result.startswith("ERROR:")
    assert "no-such-shell-js-test" in result


def test_failed_command_without_filtered_reference_has_no_env_preamble(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_TEST_FILTERED", "secret")

    result = shell.shell("echo nope >&2; exit 3", context=ToolContext(cwd=tmp_path, shell_program="/bin/sh"))

    assert _exit_code(result) == 3
    assert "environment=filtered" not in result


def test_paranoid_mode_off_gives_the_command_every_variable_unnamed(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_TEST_SECRET_X", "reached")
    context = ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="off")

    result = shell.shell('echo "value=${JS_TEST_SECRET_X:-unset}"', context=context)

    assert "value=reached" in result
    assert "environment=filtered" not in result


@pytest.mark.parametrize(("env", "shown"), [(None, "value=unset"), (["JS_TEST_SECRET_X"], "value=reached")])
def test_paranoid_mode_on_keeps_a_variable_out_unless_named(tmp_path, monkeypatch, env, shown):
    monkeypatch.setenv("JS_TEST_SECRET_X", "reached")
    context = ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="on")

    result = shell.shell('echo "value=${JS_TEST_SECRET_X:-unset}"', env=env, context=context)

    assert shown in result


@pytest.mark.parametrize("reference", ["$JS_TEST_FILTERED", "${JS_TEST_FILTERED}", "${JS_TEST_FILTERED:-x}"])
def test_command_referencing_filtered_variable_gets_env_preamble(tmp_path, monkeypatch, reference):
    monkeypatch.setenv("JS_TEST_FILTERED", "secret")
    context = ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="on")

    result = shell.shell(f'echo "{reference}"', context=context)

    assert "environment=filtered" in result
    assert "JS_TEST_FILTERED" in result


def test_allowed_or_unset_references_get_no_env_preamble(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_TEST_PASSED", "fine")
    monkeypatch.delenv("JS_TEST_NEVER_SET", raising=False)
    context = ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="on")

    result = shell.shell(
        'echo "$JS_TEST_PASSED $JS_TEST_NEVER_SET $HOME"; exit 1',
        env=["JS_TEST_PASSED"],
        context=context,
    )

    assert "environment=filtered" not in result


def test_js_home_is_not_reported_as_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_HOME", str(tmp_path))

    result = shell.shell('echo "$JS_HOME"; exit 1',
                         context=ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="on"))

    assert "environment=filtered" not in result
    assert str(tmp_path) in result


def test_shell_own_variables_are_not_reported_as_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("SHLVL", "3")

    result = shell.shell('echo "$SHLVL $PWD"; exit 1', context=ToolContext(cwd=tmp_path, shell_program="/bin/sh"))

    assert "environment=filtered" not in result


@needs_bash
def test_registered_setting_can_disable_pipefail(tmp_path):
    from types import SimpleNamespace

    from js import turn_settings

    context = ToolContext(cwd=tmp_path, shell_program="bash")
    turn_settings.install(context, SimpleNamespace(**turn_settings.project({"SHELL_PIPEFAIL": False})))
    result = shell.shell("false | cat", context=context)
    assert _exit_code(result) == 0


@needs_zsh
def test_zsh_passes_an_unmatched_glob_through_like_bash(tmp_path):
    context = ToolContext(cwd=tmp_path, shell_program="zsh")

    result = shell.shell("printf %s --include=*.log", context=context)

    assert _exit_code(result) == 0
    assert "--include=*.log" in result
