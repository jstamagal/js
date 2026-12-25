"""The shell tool runs `SHELL_PROGRAM` (bash and zsh as login shells) with
stderr merged into stdout, reports the exit a shell gives a pipeline (its
last stage's), gives the command all of js's environment with PARANOID_MODE
off, and with it on names the filtered environment only when the command
asked for it."""

from __future__ import annotations

import shutil
import time

import pytest

from js.tool_binaries import TOOLS_DIR
from js.toolkit import ToolContext, login_shell, outcome, shell

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
needs_zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is not installed")


def _exit_code(result: str) -> int:
    finished = outcome.shell_exit(result)
    assert finished is not None, result
    return finished[0]


def _output(result: str) -> str:
    finished = outcome.shell_exit(result)
    assert finished is not None, result
    return finished[1]


@needs_bash
def test_shell_program_bash_runs_bash_as_a_login_shell(tmp_path):
    context = ToolContext(cwd=tmp_path, shell_program="bash")

    result = shell.shell('printf %s "${BASH_VERSION:+is-bash}"; shopt -q login_shell', context=context)

    assert _exit_code(result) == 0
    assert "is-bash" in _output(result)


@needs_zsh
def test_shell_program_zsh_runs_zsh_as_a_login_shell(tmp_path):
    context = ToolContext(cwd=tmp_path, shell_program="zsh")

    result = shell.shell('printf %s "${ZSH_VERSION:+is-zsh}"; [[ -o login ]]', context=context)

    assert _exit_code(result) == 0
    assert "is-zsh" in _output(result)


@needs_bash
def test_the_login_profile_sets_path_and_the_managed_directory_stays_first(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".bash_profile").write_text('PATH="/from-profile:$PATH"\n')
    context = ToolContext(cwd=tmp_path, shell_program="bash", shell_managed_path=True)

    entries = _output(shell.shell('printf %s "$PATH"', context=context)).strip().split(":")

    assert entries[0] == str(TOOLS_DIR)
    assert "/from-profile" in entries


@needs_bash
def test_a_command_has_all_the_profile_sets_and_sees_it_change(tmp_path, monkeypatch, system_profile):
    system_profile("export SYSTEM=1")
    (tmp_path / ".bash_profile").write_text('. ~/.more\n')
    (tmp_path / ".more").write_text("""
shopt -s extglob expand_aliases
alias hey='echo "from an alias"'
list=(a $'b\\nc'); export OUT=$'x\\ny'; unset GONE; umask 027
greet() { echo "${1/+(l)/L} ${#list[@]}"; }
""")
    monkeypatch.setenv("GONE", "still here")
    context = ToolContext(cwd=tmp_path, shell_program="bash")
    command = 'hey; greet hello; printf "%s|" "$OUT" "${list[1]}" "$GONE" "$BASH_ENV"; umask; echo $LINENO'

    for _ in range(4):
        assert _output(shell.shell(command, context=context)) == (
            "from an alias\nheLo 2\nx\ny|b\nc|||0027\n1\n")
    (tmp_path / ".more").write_text("greet() { echo changed; }")
    assert _output(shell.shell("greet", context=context)) == "changed\n"


@pytest.fixture
def system_profile(tmp_path, monkeypatch):
    """Writes an /etc/profile that bash commands are handed as soon as js can."""
    def write(text):
        (tmp_path / "profile").write_text(text)
        time.sleep(0.05)  # what changed while it was read is read once more
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(login_shell, "_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setattr(login_shell, "_PLAIN", 0)
    monkeypatch.setattr(login_shell, "_DEAR", 0)
    monkeypatch.setattr(login_shell, "_starts", {})
    return write


@needs_bash
def test_a_command_handed_the_system_profile_has_what_one_that_reads_it_has(tmp_path, system_profile):
    system_profile("""
export BASH_COMPLETION_USER_DIR=/opt/comp EPOCHS=3 MULTI=$'a\ndeclare -x FAKE="1"'; BASH_IT=/opt/it
declare -A MAP=([a]="x y"); readonly TMOUT=900; unset GONE; umask 027; set -o pipefail; shopt -s extglob
greet() { echo "${1/+(l)/L}"; }; alias ll='ls -l'; trap 'echo bye' USR1; complete -W 'a b' foo; enable -n test
""")
    context = ToolContext(cwd=tmp_path, shell_program="bash", max_bash_output_bytes=1 << 20)
    command = ("env -u _ | sort; declare -p BASH_IT MAP TMOUT MULTI; declare -f; declare -F; alias; shopt -p; set +o; "
               "umask; trap -p; ulimit -a; pwd; complete -p; enable -n")

    read, _, handed = [_output(shell.shell(command, context=context)) for _ in range(3)]

    assert [start.handed for start in login_shell._starts.values()] == [True]
    assert handed == read


@needs_bash
def test_a_file_the_system_profile_finds_by_a_listing_is_seen_by_the_next_command(tmp_path, system_profile):
    (tmp_path / "parts").mkdir()
    system_profile(f'for part in $(ls {tmp_path}/parts); do . {tmp_path}/parts/$part; done')
    context = ToolContext(cwd=tmp_path, shell_program="bash")

    for _ in range(3):
        shell.shell("true", context=context)
    shell.shell("echo NEW=1 > parts/new.sh", context=context)

    assert _output(shell.shell("echo $NEW", context=context)) == "1\n"


@needs_bash
@pytest.mark.parametrize("line", [
    'for part in "$HOME"/parts/*.sh; do . "$part"; done',
    "D=$HOME; read V < $D/value",
    'cd "$HOME"; [ -d late ] && L=1; cd - >/dev/null',
    'date > "$HOME/.last"',
    'case $- in *x*) set +x; echo silenced >&2; set -x;; esac',
])
def test_every_command_reads_a_system_profile_that_js_cannot_follow(tmp_path, system_profile, line):
    (tmp_path / "parts").mkdir()
    (tmp_path / "parts" / "a.sh").touch()
    (tmp_path / "value").write_text("1\n")
    system_profile(line)
    context = ToolContext(cwd=tmp_path, shell_program="bash")

    results = [_output(shell.shell("echo hi", context=context)) for _ in range(2)]

    assert results == ["hi\n"] * 2
    assert list(login_shell._starts.values()) == [-1]


@pytest.mark.parametrize("program", [p for p in ("bash", "zsh", "/bin/sh") if shutil.which(p)])
def test_a_pipeline_exits_with_its_last_stage(tmp_path, program):
    context = ToolContext(cwd=tmp_path, shell_program=program)

    assert _exit_code(shell.shell("false | cat", context=context)) == 0
    # The first stage dies of SIGPIPE when head stops reading; the call is a success.
    assert _exit_code(shell.shell("yes | head -1", context=context)) == 0


def test_stderr_is_merged_into_the_output_in_order(tmp_path):
    result = shell.shell("echo one; echo two >&2; echo three", context=ToolContext(cwd=tmp_path))

    assert _output(result) == "one\ntwo\nthree\n"


def test_missing_shell_program_is_an_error(tmp_path):
    context = ToolContext(cwd=tmp_path, shell_program="no-such-shell-js-test")

    result = shell.shell("true", context=context)

    assert result.startswith("ERROR:")
    assert "no-such-shell-js-test" in result


def test_failed_command_without_filtered_reference_has_no_env_preamble(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_TEST_FILTERED", "secret")

    result = shell.shell("echo nope >&2; exit 3",
                         context=ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="on"))

    assert _exit_code(result) == 3
    assert _output(result) == "nope\n"


def test_paranoid_mode_off_gives_the_command_every_variable_unnamed(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_TEST_SECRET_X", "reached")
    context = ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="off")

    result = shell.shell('echo "value=${JS_TEST_SECRET_X:-unset}"', context=context)

    assert "value=reached" in result
    assert "JS_TEST_SECRET_X" not in result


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

    for name in ("JS_TEST_PASSED", "JS_TEST_NEVER_SET", "HOME"):
        assert name not in result


def test_js_home_is_not_reported_as_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_HOME", str(tmp_path))

    result = shell.shell('echo "$JS_HOME"; exit 1',
                         context=ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="on"))

    assert "JS_HOME" not in result
    assert str(tmp_path) in result


def test_shell_own_variables_are_not_reported_as_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("SHLVL", "3")

    result = shell.shell('echo "$SHLVL $PWD"; exit 1',
                         context=ToolContext(cwd=tmp_path, shell_program="/bin/sh", paranoid_mode="on"))

    assert "SHLVL" not in result and "PWD" not in result


@needs_zsh
def test_zsh_passes_an_unmatched_glob_through_like_bash(tmp_path):
    context = ToolContext(cwd=tmp_path, shell_program="zsh")

    result = shell.shell("printf %s --include=*.log", context=context)

    assert _exit_code(result) == 0
    assert "--include=*.log" in _output(result)
