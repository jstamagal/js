"""A tool call comes out ok, as an answer of no, or as an error (`js.toolkit.outcome`),
and every place that shows or counts it reads the same three states."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from repl_driver import pane_on

from js import (
    console,
    fset,
    output,
    runtime,
    screen,
    screen_scrollback,
    session_text,
    setcmd,
    setting_values,
    settings,
    tool_display,
    toolstats,
    turn_settings,
)
from js.headless import tool_result_summary
from js.history_record import history_to_ai_messages
from js.tool_errors import ToolErrorTracker
from js.toolkit import outcome, shell
from js.toolkit.core import Output, ToolContext, ToolOutput, ToolResult
from js.toolkit.tool_screen import ScreenResult, outcome_of, stands_alone, tool_output

SGR = re.compile(r"\x1b\[[0-9;]*m")
TABLE = turn_settings.answer_exits(settings.default_value("SHELL_ANSWER_EXITS"))


def _shell_result(code: int, output: str = "") -> str:
    """A finished shell result as the shell tool writes it."""
    return f"{output}\n[exit {code}, 0.1s]" if output else f"[exit {code}, 0.1s]"


def _no() -> str:
    """What `rg` finding nothing returns: an answer of no for a call that ran `rg`."""
    return _shell_result(1)


RG = {"command": "rg x"}


def _answer(command: str, code: int = 1, output: str = "", *, table=TABLE) -> str | None:
    found = outcome.answer(command, code, output, table)
    return None if found is None else found[0]


# --- which exits are answers --------------------------------------------------


@pytest.mark.parametrize("command, program", [
    ("rg -n zzz src", "rg"),
    ("echo ---; diff a b", "diff"),                    # only the last list's exit is the command's
    ("[ -f x ] && echo yes", "["),
    ("test -f a && test -f b", "test"),
    ("test -d build", "test"),
    ("timeout 30 rg zzz", "rg"),
    ("LC_ALL=C env -u FOO grep zzz f", "grep"),
    ("git -C ../repo grep zzz", "git grep"),
    ("git --git-dir .git diff --quiet", "git diff"),
    ("git diff --quiet HEAD", "git diff"),
    ("/usr/bin/grep zzz f", "grep"),
    ("printf 'a\\n' > f\nrg zzz f", "rg"),             # an earlier line ran and stderr is empty
])
def test_an_exit_the_table_lists_is_an_answer_of_the_command_that_set_it(command, program):
    assert _answer(command) == program


@pytest.mark.parametrize("command, code, output", [
    ("grep absent [invalid\n# trailing comment", 1, "bash: line 1: no match: [invalid\n"),
    ("grep absent *.nope", 1, "zsh:1: no matches found: *.nope\n"),
    ("echo ---; grep absent *.nope", 1, "---\nbash: line 2: no match: *.nope\n"),
    ("cat missing | diff - b", 1, "cat: missing: No such file or directory\n0a1\n> b\n"),
    ("printf '%d' x; diff a b", 1, "bash: line 1: printf: x: invalid number\n1c1\n"),
    ("exec -a grep false", 1, ""),
    ("exec -ca grep false", 1, ""),
    ("grep absent /dev/null && git grep absent", 1, ""),
    ("rg zzz src", 2, ""),                        # rg's 2 is an error
    ("python t.py | tail -5", 1, ""),             # python is not in the table
    ("curl -fsSL URL | rg zzz", 1, "curl: (6) Could not resolve host\n"),  # rg searched nothing
    ("gen 2>/dev/null | rg zzz", 1, ""),          # gen's failure would not reach stderr
    ("cd /nowhere && rg zzz", 1, "bash: line 1: cd: /nowhere: No such file\n"),
    ("python check.py && rg zzz", 1, ""),        # the 1 can be python's: rg never ran
    ("set -e\nfalse\nrg zzz f", 1, ""),
    ("set -euo pipefail; make; rg zzz log", 1, ""),
    ("cd /nowhere || exit 1\nrg zzz f", 1, ""),
    ("if [ ! -d x ]; then exit 1; fi\nrg zzz f", 1, ""),
    ("[ -d x ] || { exit 1; }\nrg zzz f", 1, ""),
    ("python check.py &&\n  rg zzz f", 1, ""),     # one && chain over two lines
    ("sudo -u nobody rg zzz f", 1, ""),           # sudo exits 1 when it fails itself
    ("for f in *; do rg x $f; done", 1, ""),
    ("rg zzz | head input.txt", 1, ""),           # a pipeline exits with its last stage
    ("rg 'unclosed", 1, ""),
])
def test_an_exit_that_is_not_an_answer_is_none(command, code, output):
    assert _answer(command, code, output) is None


@pytest.mark.parametrize("command, output", [
    ("which nosuchprogram", "which: no nosuchprogram in (/usr/bin)\n"),
    ("echo hi\nwhich nosuchprogram", "hi\nwhich: no nosuchprogram in (/usr/bin)\n"),
    ("echo ---; diff a b", "---\n1c1\n< a\n---\n> b\n"),
    ("diff *.txt b", "1c1\n< a\n---\n> b\n"),
    ("cat a | diff - b", "1c1\n< a\n---\n> b\n"),
])
def test_output_does_not_stop_an_exit_being_an_answer(command, output):
    assert _answer(command, 1, output) is not None


def test_the_table_is_the_setting():
    assert _answer("pytest -q tests", 5, table={**TABLE, "pytest": {5: "no tests"}}) == "pytest"
    assert _answer("rg zzz", 1, table={key: value for key, value in TABLE.items() if key != "rg"}) is None
    for broken in ({"rg": 1}, {"rg": None}, {"rg": ["1"]}, None, ["rg"]):
        assert _answer("rg zzz", 1, table=broken) is None


def test_a_bad_table_is_refused_by_set():
    spec = settings.SPEC_BY_KEY["SHELL_ANSWER_EXITS"]
    for raw in ('["rg"]', '{"rg": 1}', '{"rg": {"one": "no match"}}', '{"rg": {"1": ""}}', '{"rg": {"0": "x"}}'):
        value, error = setting_values.coerce_value(spec, raw)
        assert error is not None, raw
    value, error = setting_values.coerce_value(spec, '{"pytest": {"5": "no tests"}}')
    assert error is None and setting_values.parse_answer_exits(value) == {"pytest": {5: "no tests"}}


def test_one_entry_is_set_on_top_of_the_table_and_a_bad_one_is_refused():
    store = {"SHELL_ANSWER_EXITS": json.loads(json.dumps(settings.default_value("SHELL_ANSWER_EXITS")))}
    assert setcmd.apply_set(store, "SHELL_ANSWER_EXITS.pytest.5", '"no tests"').error is None
    for key, raw in (("SHELL_ANSWER_EXITS.rg", "1"), ("SHELL_ANSWER_EXITS.rg.1", '""'),
                     ("SHELL_ANSWER_EXITS.foo.0", "x")):
        assert setcmd.apply_set(store, key, raw).error is not None, key
    table = setting_values.parse_answer_exits(store["SHELL_ANSWER_EXITS"])
    assert table["pytest"] == {5: "no tests"} and table["rg"] == {1: "no match"}


# --- what the shell tool tells the model --------------------------------------


def _outcome(command: str, result, **answers) -> outcome.Outcome:
    return outcome_of("shell", result, {"command": command})


@pytest.mark.parametrize("command, state", [
    ("printf '%s\\n' a | # a continued pipe\n grep zzz", outcome.NO),
    ("cat /dev/null | grep zzz", outcome.NO),
    ("printf 'a\\n' | rg zzz | head -3", outcome.OK),       # head's exit
    ("false | grep absent | head -3", outcome.OK),
    ("printf 'a\\n' |& grep zzz", outcome.ERROR),
    ("printf 'a\\n' | grep a | grep zzz", outcome.ERROR),
    ("printf 'a\\n' | grep zzz |", outcome.ERROR),
    ("cat missing.txt | grep needle", outcome.ERROR),
    ("grep absent /dev/null # nothing to find", outcome.NO),
    ("grep absent /dev/null\n# trailing comment", outcome.NO),
    ("printf 'a\\n' | grep a | awk 'BEGIN { exit 1 }'", outcome.ERROR),
    ("printf 'b\\na\\n' | grep . | sort -c 2>/dev/null", outcome.ERROR),
    ("false | grep absent", outcome.ERROR),
    ("false | # upstream failure\n grep absent", outcome.ERROR),
    ("false && grep absent /dev/null | head -3", outcome.ERROR),
    ("false 2>/dev/null | grep absent /dev/null", outcome.ERROR),
    ("diff <(echo a) <(echo b)", outcome.ERROR),
    ("test -f /no/such/file", outcome.NO),
    ("true && grep absent /dev/null", outcome.NO),
    (": && # unconditional guard\n grep absent /dev/null", outcome.NO),
    ("grep '|' /dev/null", outcome.NO),
    ("grep '&&' /dev/null", outcome.NO),
    ("grep ';' /dev/null", outcome.NO),
    (r"grep \| /dev/null", outcome.NO),
    ("awk 'BEGIN { exit 1 }' ';' grep absent", outcome.ERROR),
    ("diff a b && grep absent /dev/null", outcome.ERROR),
    ("true >/dev/null && grep absent /dev/null", outcome.ERROR),
    ("ls /no/such/directory", outcome.ERROR),
    ("rg zzz /no/such/directory", outcome.ERROR),
    ("exit 3", outcome.ERROR),
    ("printf start; yes | head -n 1", outcome.OK),
    ("yes | head -n 1", outcome.OK),
    ("true", outcome.OK),
])
@pytest.mark.parametrize("program", ["bash", "zsh"])
def test_a_shell_call_comes_out_by_its_command_and_the_model_sees_only_the_exit(tmp_path, command, state, program):
    if shutil.which(program) is None:
        pytest.skip(f"{program} is unavailable")
    context = ToolContext(cwd=tmp_path)
    context.shell_program = program
    result = shell.shell(command, context=context)
    came_out = _outcome(command, result)
    assert came_out.state == state
    assert outcome.shell_exit(str(result)) is not None
    if came_out.words:
        assert came_out.words not in str(result)


@pytest.mark.parametrize("command, state", [
    ("echo ---; diff a b", outcome.NO),
    ("diff a.t* b", outcome.NO),
    ("cat a.txt | diff - b", outcome.NO),
    ("cat missing | diff - b", outcome.ERROR),
    ("echo ---; diff a missing", outcome.ERROR),
])
@pytest.mark.parametrize("program", ["bash", "zsh"])
def test_a_command_that_prints_and_exits_with_an_answer_comes_out_no(tmp_path, command, state, program):
    if shutil.which(program) is None:
        pytest.skip(f"{program} is unavailable")
    (tmp_path / "a").write_text("a\n")
    (tmp_path / "a.txt").write_text("a\n")
    (tmp_path / "b").write_text("b\n")
    context = ToolContext(cwd=tmp_path, shell_program=program)
    assert _outcome(command, shell.shell(command, context=context)).state == state


@pytest.mark.parametrize("program", ["bash", "zsh"])
@pytest.mark.parametrize("operator", ["|", "|&"])
@pytest.mark.parametrize("pipeline, code, state", [
    ("yes apple {pipe} head -n 1", 0, outcome.OK),
    ("false {pipe} yes apple {pipe} head -n 1", 0, outcome.OK),
    ("yes apple {pipe} head -n invalid", 1, outcome.ERROR),
])
def test_a_pipeline_reports_the_exit_and_merged_output_the_shell_gives(tmp_path, program, operator, pipeline,
                                                                       code, state):
    shell_path = shutil.which(program)
    if shell_path is None:
        pytest.skip(f"{program} is unavailable")
    command = pipeline.format(pipe=operator)
    context = ToolContext(cwd=tmp_path, shell_program=program)
    _, env = shell.shell_environment(context)
    expected = subprocess.run([shell_path, "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, check=False, cwd=tmp_path, env=env, text=True)

    result = shell.shell(command, context=context)

    assert expected.returncode == code
    exit_code, output = outcome.shell_exit(str(result))
    assert exit_code == code
    assert output.rstrip("\n") == expected.stdout.rstrip("\n")
    assert _outcome(command, result).state == state


@pytest.mark.parametrize("program", ["bash", "zsh", "/bin/sh"])
@pytest.mark.parametrize("command, state, code", [
    ("printf x | grep absent", outcome.NO, 1),
    ("false | grep absent", outcome.ERROR, 1),
    ("cat missing.txt | grep absent", outcome.ERROR, 1),
    ("printf x | grep absent | head", outcome.OK, 0),
])
def test_a_pipeline_answer_comes_from_its_last_stage(tmp_path, program, command, state, code):
    if shutil.which(program) is None:
        pytest.skip(f"{program} is unavailable")
    context = ToolContext(cwd=tmp_path, shell_program=program)
    result = shell.shell(command, context=context)
    assert outcome.shell_exit(str(result))[0] == code
    assert _outcome(command, result).state == state


@pytest.mark.parametrize("command", [
    "set -C; printf x | grep absent",
    """trap 'printf "ERR:%s\\n" "$BASH_COMMAND" >&2' ERR; printf x | grep absent""",
    """trap 'printf "EXIT:%s\\n" "$BASH_COMMAND" >&2' EXIT; printf x | grep absent""",
])
def test_shell_tool_preserves_pipeline_execution(tmp_path, command):
    context = ToolContext(cwd=tmp_path, shell_program="bash")
    _, env = shell.shell_environment(context)
    expected = subprocess.run(["bash", "-l", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, check=False, cwd=tmp_path, env=env, text=True)
    exit_code, output = outcome.shell_exit(str(shell.shell(command, context=context)))
    assert exit_code == expected.returncode
    assert output == expected.stdout


@pytest.mark.parametrize("program", ["bash", "zsh"])
def test_classified_pipeline_preserves_stdout_and_runs_once(tmp_path, program):
    shell_path = shutil.which(program)
    if shell_path is None:
        pytest.skip(f"{program} is unavailable")
    context = ToolContext(cwd=tmp_path, shell_program=program)
    _, env = shell.shell_environment(context)
    # The mapped stage checks input and records its invocations.
    stage = "read -r input; printf '%s\\n' \"$input\" >> calls; exit 1"
    command = f"printf 'input\\n' | sh -c {shlex.quote(stage)} # trailing comment \\"
    expected = subprocess.run([shell_path, "-c", command], stdin=subprocess.DEVNULL,
                              capture_output=True, check=False, cwd=tmp_path, env=env, text=True)
    assert (tmp_path / "calls").read_text() == "input\n"
    (tmp_path / "calls").unlink()
    result = shell.shell(command, context=context)
    assert expected.returncode == 1 and expected.stderr == expected.stdout == ""
    assert outcome.shell_exit(str(result)) == (1, "")
    assert (tmp_path / "calls").read_text() == "input\n"
    came_out = outcome.of_text(str(result), False, command=True, script=command,
                               answers={"sh": {1: "fixture answer"}})
    assert came_out == outcome.Outcome(outcome.NO, "fixture answer")


@pytest.mark.parametrize("code", [0, 3])
def test_a_command_that_prints_error_first_is_read_by_its_exit(tmp_path, code):
    command = f"printf 'ERROR: from the command\\n'; exit {code}"
    result = shell.shell(command, context=ToolContext(cwd=tmp_path))
    assert str(result).startswith("ERROR: from the command")
    state = outcome.OK if code == 0 else outcome.ERROR
    assert _outcome(command, result).state == state
    assert tool_output("shell", result, {"command": command}).outcome.state == state
    assert tool_result_summary(result, "shell", {"command": command})["outcome"] == state
    tracker = ToolErrorTracker(limit=1)
    tracker.record("shell", result)
    assert bool(tracker.errors) is False
    sent = history_to_ai_messages("", [{"role": "tool", "tool_call_id": "c", "name": "shell",
                                        "content": str(result)}])[-1]
    assert sent.parts[0].result_kind != "error"


def test_the_shell_tools_own_refusal_is_still_an_error():
    result = shell.shell("", context=ToolContext())
    assert str(result).startswith("ERROR") and _outcome("", result).state == outcome.ERROR


def test_a_command_named_with_its_subcommand_answers(tmp_path):
    subprocess.run("git init -q && echo a > f && git add f && echo b > f", shell=True, cwd=tmp_path, check=True)
    result = shell.shell("git diff --quiet", context=ToolContext(cwd=tmp_path))
    assert _outcome("git diff --quiet", result) == outcome.Outcome(outcome.NO, "files differ")


def test_a_description_is_not_echoed_to_the_model(tmp_path):
    result = shell.shell("exit 3", description="x\nanswer=fine", context=ToolContext(cwd=tmp_path))
    assert "answer=fine" not in result
    assert _outcome("exit 3", result).state == outcome.ERROR


def test_the_outcome_of_a_cut_result_is_read_from_what_the_model_gets(tmp_path):
    cut = ToolOutput(_shell_result(2, "boom"), whole=_shell_result(2, "boom" * 100))
    assert _outcome("rg x", cut).state == outcome.ERROR


def test_an_asked_for_kill_is_ok_and_a_deadline_kill_is_an_error(tmp_path):
    context = ToolContext(cwd=tmp_path)
    context.shell_wait_seconds = 1
    started = shell.shell("sleep 30", context=context)
    assert outcome.shell_exit(started) is None
    handle = re.search(r"handle (\d+)", started).group(1)
    assert outcome_of("shell", shell.shell(action="kill", handle=handle, context=context)).state == outcome.OK

    context.shell_kill_unfinished = True
    assert outcome_of("shell", shell.shell("sleep 30", context=context)).state == outcome.ERROR


@pytest.mark.parametrize("name, result", [
    ("read", "ERROR: /no/such.txt does not exist"),                  # a read of a missing file
    ("patch", "ERROR: old_string not found in /x.py"),               # a patch that did not apply
    ("fetch", "ERROR: HTTP 404 Not Found: there is nothing at this URL"),        # a fetch that got 404
    ("fetch", "ERROR: timed out: example.com sent no answer in 15 s (FETCH_TIMEOUT); with save= it gets 300 s"),
    ("some_mcp_tool", ToolResult.text("refused", is_error=True)),
])
def test_a_failed_call_of_any_tool_is_an_error(name, result):
    assert outcome_of(name, result).state == outcome.ERROR


def test_a_file_that_reads_like_a_shell_result_is_only_a_file():
    text = Output(_shell_result(2, "boom"))
    assert outcome_of("read", text).state == outcome.OK
    assert tool_output("read", text).state == outcome.OK


def test_session_text_says_what_an_answer_means():
    assert session_text._outcome("shell", _shell_result(1), "diff a b").startswith("files differ")
    assert session_text._outcome("shell", _shell_result(2, "boom"), "diff a b").startswith("exit 2")


@pytest.mark.parametrize("content", [_no(), _shell_result(2, "boom"), "file contents\n[exit 1, 0.1s]"])
def test_transcript_uses_the_call_name_to_classify_shell_results(content):
    transcript = session_text._Transcript()
    transcript.feed({"role": "assistant", "tool_calls": [
        {"id": "read-call", "function": {"name": "read", "arguments": {"path": "a.txt"}}},
    ]})
    transcript.feed({"role": "tool", "tool_call_id": "read-call", "content": content})
    row, = transcript.entries.values()
    assert row.outcome == f"{len(content.encode())}B"


# --- the row -----------------------------------------------------------------


def _header(rendered: str) -> str:
    return SGR.sub("", rendered).splitlines()[0].removeprefix(fset.setting_value("EXCHANGE_RAIL")).strip()


def test_each_state_has_its_own_mark_and_red_is_only_the_error():
    rows = {
        outcome.OK: _shell_result(0),
        outcome.NO: _no(),
        outcome.ERROR: _shell_result(2, "rg: /x: No such file or directory"),
    }
    marks = {state: settings.default_value(key) for state, key in (
        (outcome.OK, "EXCHANGE_MARK_OK"), (outcome.NO, "EXCHANGE_MARK_NO"), (outcome.ERROR, "EXCHANGE_MARK_FAILED"))}
    assert len(set(marks.values())) == 3
    colours = tool_display.theme()
    for state, result in rows.items():
        output = tool_output("shell", result, {"command": "rg x /x"})
        assert output.state == state
        for level in (1, 2, 3):
            rendered = tool_display.render_exchange("shell", {"command": "rg x /x"}, result, level=level)
            assert _header(rendered).startswith(marks[state])
        block = tool_display._Block(80, colours, tool_display._MARK_OF[state])
        assert (block.colour() == colours.error) == (state == outcome.ERROR)


def test_an_answer_of_no_says_what_it_means_in_place_of_its_exit():
    result = _shell_result(1)
    for level in (1, 2):
        shown = SGR.sub("", tool_display.render_exchange("shell", {"command": "diff a b"}, result, level=level))
        assert "files differ" in shown and not re.search(r"\bexit 1\b", shown)


def test_a_screen_result_built_with_an_exit_and_no_outcome_is_an_error():
    assert ScreenResult([], exit_code=2).failed
    assert not ScreenResult([]).failed


def _traced_on_screen(calls) -> str:
    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key = ""

    telemetry = runtime.Telemetry(None)
    telemetry.pane = pane_on(scroll)
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOL_DISPLAY": 1})
    for name, args, result in calls:
        opened = console.trace_call(telemetry, context, name, args)
        console.trace_result(telemetry, context, name, result, args=args, exchange=opened)
    console.settle_tool_trace(telemetry)
    scroll.flush()
    return SGR.sub("", scroll.text)


def test_a_run_of_calls_is_one_row_and_only_what_failed_opens_under_it():
    no = _no()
    error = _shell_result(2, "one\nrg: /x: No such file or directory")
    shown = _traced_on_screen([("shell", {"command": "rg one"}, no), ("read", {"file_path": "a.py"}, "1|x")])
    rows = [row for row in shown.splitlines() if row.strip()]
    assert len(rows) == 1 and "1 pattern" in rows[0] and "1 file" in rows[0] and "failed" not in rows[0]

    shown = _traced_on_screen([("shell", {"command": "rg one"}, no), ("shell", {"command": "cd /srv && rg two"}, error)])
    head, call, *output = [row.strip() for row in shown.splitlines() if row.strip()]
    assert "2 patterns" in head and "1 failed" in head
    assert call.startswith("rg two") and "2" in call and "rg one" not in shown
    assert output == ["one", "rg: /x: No such file or directory"]


@pytest.mark.parametrize(("level", "drawn"), [("normal", False), ("verbose", True)])
def test_a_run_counts_a_kernel_cell_and_marks_the_one_that_raised(monkeypatch, level, drawn):
    scroll = screen_scrollback.Scrollback()
    pane = pane_on(scroll)
    monkeypatch.setattr("sys.stderr", screen._ScreenStdout(pane, None))
    sink = console.ConsoleSink(runtime.Telemetry(None, pane=pane))
    context = ToolContext(cwd="/tmp")
    for code, error in (("fine()", ""), ("broken()", "Traceback\n\nKeyError: 'paper'")):
        call = output.Key()
        sink.emit(output.event("tool_call", call=call, name="kernel", args={"code": code}, malformed=False, context=context))
        sink.emit(output.event("kernel_execution", context=context, level=level, code=code, stdout="PRINTED\n", stderr="",
                               display="", error=error, elapsed=0.1, cell=1, added=[], removed=[], namespace=[], images=[]))
        sink.emit(output.event("tool_result", call=call, name="kernel", args={"code": code}, result=error or "PRINTED",
                               malformed=False, context=context, view=None))
    scroll.flush()
    shown = SGR.sub("", scroll.text)
    assert "2 cells" in shown and "1 failed" in shown and "KeyError: 'paper'" in shown
    assert ("PRINTED" in shown) is drawn


def test_only_a_call_that_says_something_or_draws_a_picture_keeps_a_row_of_its_own():
    assert stands_alone("generate", {"operation": "image"}) and stands_alone("post", {"text": "found it"})
    for name, args in (("shell", {"command": "make"}), ("some_mcp_tool", {}), ("task", {"action": "list"}),
                       ("task", {"tasks": ["a"]}), ("skill", {"name": "x"})):
        assert not stands_alone(name, args), name


def test_a_run_counts_the_subagents_it_started_not_the_calls_that_started_them():
    [row] = [row for row in _traced_on_screen([("task", {"tasks": ["a", "b"], "agent_id": "coder"}, "HANDLE t1 RUNNING"),
                                               ("task", {"tasks": ["c"], "agent_id": "coder"}, "HANDLE t2 RUNNING"),
                                               ("skill", {"name": "x"}, "text")]).splitlines() if row.strip()]
    assert "3 subagents" in row and "1 skill" in row


# --- what is counted ---------------------------------------------------------


def test_the_json_stream_tells_an_answer_from_a_failure():
    no = tool_result_summary(_no(), "shell", RG)
    error = tool_result_summary(_shell_result(2, "boom"), "shell", RG)
    assert (no["outcome"], no["ok"], no["answer"]) == ("no", True, "no match")
    assert (error["outcome"], error["ok"], error["answer"]) == ("error", False, None)
    assert tool_result_summary("fine", "read")["outcome"] == "ok"


def test_toolstats_counts_answers_apart_from_errors(tmp_path):
    results = [_no(),
               _shell_result(2, "boom"), "ERROR: no such file", _shell_result(0)]
    lines = []
    for number, text in enumerate(results):
        call = {"id": f"c{number}", "function": {"name": "shell", "arguments": json.dumps(RG)}}
        lines.append(json.dumps({"kind": "message", "message": {"role": "assistant", "tool_calls": [call]}}))
        lines.append(json.dumps({"kind": "message", "message": {"role": "tool", "name": "shell",
                                                                 "tool_call_id": f"c{number}", "content": text}}))
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(lines) + "\n")
    summary = toolstats.summarize(path)
    assert (summary["tool_errors"], summary["tool_answers_no"]) == (2, 1)
