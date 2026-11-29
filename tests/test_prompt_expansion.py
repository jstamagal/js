"""Tests for {{VAR}} / !{sub ...} / ```!sub inline-directive expansion."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from js import messages as msgs, promptexpand
from js.promptexpand import PromptExpansionError, expand_prompt

# ---- {{VAR}} env shorthand (always on) ----

def test_env_shorthand_expands():
    assert expand_prompt("ctx: {{FOO}}", env={"FOO": "bar"}) == "ctx: bar"


def test_unset_env_shorthand_is_empty_string():
    assert expand_prompt("a{{MISSING}}b", env={}) == "ab"


def test_unrecognized_braces_left_literal():
    text = "use {{double word}} as a marker"
    assert expand_prompt(text, env={}) == text


def test_no_directives_returned_unchanged():
    text = "plain prompt with $ and # and no directives"
    assert expand_prompt(text, env={}) == text


def test_single_pass_no_recursion():
    # an expanded value containing another directive is NOT re-scanned
    assert expand_prompt("{{A}}", env={"A": "{{B}}", "B": "leak"}) == "{{B}}"


# ---- !{env ...} / !{file ...} (read-only subsystems, ungated) ----

def test_inline_env_subsystem():
    assert expand_prompt("v=!{env WHO}", env={"WHO": "ape"}) == "v=ape"


def test_inline_file_subsystem(tmp_path):
    f = tmp_path / "ctx.txt"
    f.write_text("hello from file", encoding="utf-8")
    assert expand_prompt(f"data: !{{file {f}}}", env={}) == "data: hello from file"


def test_file_missing_skips():
    # A missing/unreadable file embeds nothing instead of aborting the prompt.
    assert expand_prompt("a!{file /no/such/path/xyz}b", env={}) == "ab"


def test_unknown_subsystem_errors():
    with pytest.raises(PromptExpansionError) as e:
        expand_prompt("!{wat hi}", env={}, on_error="raise")
    known = ", ".join(sorted(promptexpand._SUBSYSTEMS))
    assert str(e.value) == msgs.DIRECTIVE_UNKNOWN_SUBSYSTEM.text(name="wat", known=known)


# ---- backtick-quoted directives stay literal (documentation, not a request) ----

def test_backtick_wrapped_code_directive_not_evaluated():
    # the bug: a `!{sh ...}` example in a prompt tripped the code gate at load.
    text = "Executable directives -- `!{sh ...}`, `!{bash ...}` -- use sparingly."
    assert expand_prompt(text, allow_code=False) == text


def test_directive_inside_a_longer_markdown_code_span_never_runs(tmp_path):
    marker = tmp_path / "executed"
    text = f"``example `tick`: !{{sh touch {marker}}} end``"

    actual = expand_prompt(text, allow_code=True)

    assert not marker.exists()
    assert actual == text


def test_code_span_after_escaped_backslash_never_runs():
    text = r"\\`example !{sh printf EXECUTED} end`"

    assert expand_prompt(text, allow_code=True) == text


def test_backtick_wrapped_readonly_directive_not_blanked():
    # `!{file PATH}` / `{{ENV}}` examples must survive, not expand to "".
    text = "Inject with `!{file PATH}` or `{{ENV_NAME}}` in the prompt."
    assert expand_prompt(text, env={}) == text


def test_unwrapped_directive_still_expands_next_to_backticks():
    # a stray leading backtick must NOT suppress a real directive.
    assert expand_prompt("see `code`: !{env WHO}", env={"WHO": "ape"}) == "see `code`: ape"


def test_lone_leading_backtick_does_not_suppress():
    assert expand_prompt("`!{env WHO}", env={"WHO": "ape"}) == "`ape"


# ---- backslash escapes ANY form (the only escape for fenced blocks) ----

def test_backslash_escapes_inline_code_directive():
    assert expand_prompt(r"run \!{sh echo hi}", allow_code=False) == "run !{sh echo hi}"


def test_backslash_escapes_env_shorthand():
    assert expand_prompt(r"lit \{{FOO}}", env={"FOO": "bar"}) == "lit {{FOO}}"


def test_backslash_escapes_fenced_block():
    text = "show:\n\\```!sh\necho hi\n```\n"
    assert expand_prompt(text, allow_code=False) == "show:\n```!sh\necho hi\n```\n"


def test_unescaped_directive_after_escaped_one_still_runs():
    out = expand_prompt(r"\!{env WHO} vs !{env WHO}", env={"WHO": "ape"})
    assert out == "!{env WHO} vs ape"


# ---- code subsystems are gated ----

def test_sh_gated_off_errors():
    with pytest.raises(PromptExpansionError) as e:
        expand_prompt("!{sh echo hi}", allow_code=False, on_error="raise")
    assert "--im-a-pussy" in str(e.value)


def test_sh_inline_runs_when_allowed():
    assert expand_prompt("!{sh printf hello}", allow_code=True) == "hello"


# ---- default degrade: a failed directive expands to nothing, never raised ----

def test_unknown_subsystem_expands_to_nothing(capsys):
    out = expand_prompt("a !{wat hi} b", env={})
    assert out == "a  b"
    assert capsys.readouterr().err  # a warning, and the load goes on


def test_code_while_off_expands_to_nothing(capsys):
    out = expand_prompt("run !{sh echo hi} now", allow_code=False)
    assert out == "run  now"
    assert capsys.readouterr().err  # a warning, and the load goes on


def test_one_bad_directive_does_not_kill_the_others():
    # The good !{env} still expands even though the sibling directive failed.
    out = expand_prompt("!{wat x} then !{env WHO}", env={"WHO": "ape"})
    assert out == " then ape"


def test_failed_code_run_expands_to_nothing(capsys):
    out = expand_prompt("!{sh sh -c 'exit 3'}", allow_code=True)
    assert out == ""
    assert capsys.readouterr().err  # a warning, and the load goes on


def test_nonzero_directives_use_available_stdout_and_warn(capsys):
    text = "!{sh echo 'no GPU found'; exit 23}\n```!sh\nexit 17\n```"
    out = expand_prompt(text, allow_code=True)
    assert out == "no GPU found\n"
    warnings = capsys.readouterr().err.splitlines()
    assert len(warnings) == 2
    assert "23" in warnings[0] and "17" in warnings[1]


def test_sh_nonzero_exit_errors():
    with pytest.raises(PromptExpansionError) as e:
        expand_prompt("!{sh sh -c 'echo boom >&2; exit 4'}", allow_code=True, on_error="raise")
    assert "4" in str(e.value) and "boom" in str(e.value)


# ---- fenced ```!sub blocks ----

def test_fence_sh_block():
    text = "out:\n```!sh\nprintf one\nprintf two\n```\n"
    assert expand_prompt(text, allow_code=True) == "out:\nonetwo\n"


def test_fence_gated_off_errors():
    text = "```!sh\necho hi\n```"
    with pytest.raises(PromptExpansionError):
        expand_prompt(text, allow_code=False, on_error="raise")


@pytest.mark.skipif(not shutil.which("python3"), reason="python3 not on PATH")
def test_fence_python_block():
    text = "```!python\nprint(6 * 7)\n```"
    assert expand_prompt(text, allow_code=True) == "42"


@pytest.mark.parametrize("subsystem", ["python", "py"])
def test_python_directive_uses_harness_interpreter(subsystem, monkeypatch):
    import sys

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    directive = f"!{{{subsystem} import sys; print(sys.executable)}}"
    assert expand_prompt(directive, allow_code=True, on_error="raise") == sys.executable


def test_python_fence_nested_in_list_removes_markdown_indent():
    text = "- result:\n  ```!python\n  if True:\n      print(42)\n  ```"
    assert expand_prompt(text, allow_code=True, on_error="raise") == "- result:\n  42"


@pytest.mark.skipif(not shutil.which("python3"), reason="python3 not on PATH")
def test_inline_python_runs_in_invocation_cwd(tmp_path, monkeypatch):
    # An env-probing directive must see the dir js was launched from, not the
    # throwaway temp dir the snippet is compiled in.
    monkeypatch.chdir(tmp_path)
    out = expand_prompt("cwd=!{python import os; print(os.getcwd())}", allow_code=True)
    assert out == f"cwd={tmp_path.resolve()}"


@pytest.mark.skipif(not shutil.which("python3"), reason="python3 not on PATH")
def test_inline_python_snippet_does_not_litter_cwd(tmp_path, monkeypatch):
    # Running in the invocation cwd must not leave the snippet file behind there.
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    expand_prompt("!{python print(1)}", allow_code=True)
    assert list(project.iterdir()) == []


@pytest.mark.skipif(not (shutil.which("cc") or shutil.which("gcc")), reason="no C compiler")
def test_fence_c_block_compiles_runs_injects_stdout():
    text = '```!c\n#include <stdio.h>\nint main(void){ printf("answer=%d", 6*7); return 0; }\n```'
    assert expand_prompt(text, allow_code=True) == "answer=42"


# ---- persona integration: cfg.allow_inline_code drives the gate ----

def _cfg(prompts_dir, *, allow_inline_code=False):
    class Cfg:
        pass
    c = Cfg()
    c.prompt_roots = ()
    c.agents_files = ()
    c.allow_inline_code = allow_inline_code
    c.prompts_dir = prompts_dir
    return c


def test_persona_expands_env(tmp_path, monkeypatch):
    import js.persona as P
    d = tmp_path / "agent"
    d.mkdir()
    (d / "00-prompt.md").write_text("hello {{NAME}}\n", encoding="utf-8")
    monkeypatch.setenv("NAME", "world")
    spec = P.load_configured_prompt_spec(_cfg(d))
    assert "hello world" in spec.system


def test_persona_code_blocked_drops_directive_and_starts(tmp_path, capsys):
    # Opt-out (allow_inline_code False): the code directive must NOT abort the
    # load — it expands to nothing and js keeps starting, with a stderr warning.
    import js.persona as P
    d = tmp_path / "agent"
    d.mkdir()
    (d / "00-prompt.md").write_text("ctx !{sh echo hi}\n", encoding="utf-8")
    spec = P.load_configured_prompt_spec(_cfg(d, allow_inline_code=False))
    assert "!{sh echo hi}" not in spec.system and "ctx " in spec.system
    assert capsys.readouterr().err  # a warning, and the load goes on


def test_persona_unknown_subsystem_degrades(tmp_path, capsys):
    # A bad directive (unknown subsystem) degrades gracefully at load: dropped +
    # one warning + startup continues — never a raw traceback at startup.
    import js.persona as P
    d = tmp_path / "agent"
    d.mkdir()
    (d / "00-prompt.md").write_text("ctx !{wat huh}\n", encoding="utf-8")
    spec = P.load_configured_prompt_spec(_cfg(d, allow_inline_code=True))
    assert "!{wat huh}" not in spec.system and "ctx " in spec.system
    assert capsys.readouterr().err  # a warning, and the load goes on


def test_persona_passes_configured_inline_code_timeout(tmp_path, monkeypatch):
    import js.persona as P

    seen = {}

    def fake_expand(text, *, allow_code=False, env=None, code_env=None, timeout_s=None, max_output_bytes=None):
        seen["text"] = text
        seen["allow_code"] = allow_code
        seen["timeout_s"] = timeout_s
        seen["max_output_bytes"] = max_output_bytes
        return text + " expanded"

    d = tmp_path / "agent"
    d.mkdir()
    (d / "00-prompt.md").write_text("ctx !{sh echo hi}\n", encoding="utf-8")
    cfg = _cfg(d, allow_inline_code=True)
    cfg.inline_code_timeout_s = 17
    monkeypatch.setattr(P, "expand_prompt", fake_expand)

    spec = P.load_configured_prompt_spec(cfg)

    assert "expanded" in spec.system
    assert seen["allow_code"] is True
    assert seen["timeout_s"] == 17
    assert seen["max_output_bytes"] == 256 * 1024


# --- fenced directives must open a line, like real markdown fences -------------
#
# Regression: AGENTS.md documents js's own syntax and mentions ` ```!sub ` inside a
# backtick span mid-sentence. The fenced branch had no line anchor and no backtick
# guard, so it matched there and (body being .*? under DOTALL) swallowed the next
# paragraph as a script, printing
#   js: prompt directive left literal: unknown inline subsystem 'sub'
# on every single run, because AGENTS.md is loaded into the system prompt.

def test_fence_mentioned_mid_sentence_is_not_a_directive(capsys):
    text = "see ```!sub ` fenced block for detail\nmore prose\n```\ntail"

    actual = expand_prompt(text, allow_code=True)

    assert actual == text
    assert capsys.readouterr().err == ""


def test_fence_at_line_start_still_runs():
    actual = expand_prompt("```!sh\necho HELLO\n```", allow_code=True)

    assert actual.strip() == "HELLO"


def test_fence_indented_up_to_three_spaces_still_runs():
    """Markdown allows a fence up to three spaces in; a list-nested fence must work."""
    actual = expand_prompt("  ```!sh\necho INDENTED\n```", allow_code=True)

    assert actual == "  INDENTED"


def test_an_indented_fence_keeps_its_place_in_the_surrounding_list():
    """Stripping the indent pulls the expansion out of the list it was written in,
    which changes what the assembled prompt means."""
    text = "- step one\n  ```!sh\necho STEP_TWO\n```\n- step three"

    actual = expand_prompt(text, allow_code=True)

    assert actual == "- step one\n  STEP_TWO\n- step three"


def test_fence_indented_four_spaces_is_a_code_block_not_a_fence():
    text = "    ```!sh\necho NO\n```"

    assert expand_prompt(text, allow_code=True) == text


def test_escaped_fence_drops_only_the_backslash():
    actual = expand_prompt("\\```!sh\necho NOPE\n```", allow_code=True)

    assert actual == "```!sh\necho NOPE\n```"


def test_escaped_indented_fence_keeps_its_indent():
    actual = expand_prompt("  \\```!sh\necho NOPE\n```", allow_code=True)

    assert actual == "  ```!sh\necho NOPE\n```"


def test_repo_agents_md_expands_to_itself(capsys):
    """The file that triggered this bug, verbatim, must round-trip untouched."""
    agents_md = Path(__file__).resolve().parents[1] / "AGENTS.md"
    if not agents_md.is_file():
        pytest.skip("AGENTS.md not present in this tree")
    text = agents_md.read_text(encoding="utf-8")

    actual = expand_prompt(text, allow_code=True)

    assert actual == text
    assert capsys.readouterr().err == ""


# --- global instruction files ---------------------------------------------------

def test_global_instruction_files_are_js_md_only(tmp_path, monkeypatch):
    """Global context is JS.md. A global AGENTS.md must NOT be loaded everywhere."""
    from js import paths

    monkeypatch.setattr(paths, "home", lambda: tmp_path)

    assert [p.name for p in paths.global_instruction_files()] == ["JS.md", "JS.local.md"]


# --- the stock agent's environment block -----------------------------------------


def _recording_sh(bodies: list[str]):
    """An `sh` code subsystem that records each body it runs, then runs it;
    its output loses its trailing newlines, as the stock runner's does."""

    def run(body, *, timeout_s, max_output_bytes):
        bodies.append(body)
        result = subprocess.run(["sh", "-c", body], capture_output=True, text=True, timeout=timeout_s)
        return result.stdout.rstrip("\n")

    return run


def test_fenced_directive_with_empty_body_does_not_swallow_the_next_fence():
    """An empty ```! body must not swallow the next fence."""
    text = "```!sh\n```\nfoo\n```!sh\necho HI\n```\n"
    bodies = []
    out = expand_prompt(text, allow_code=True, subsystems={"sh": (True, _recording_sh(bodies))})
    assert bodies == ["", "echo HI"], bodies
    assert out == "\nfoo\nHI\n", repr(out)


def test_fenced_directive_allows_indented_closer():
    """A fence closed with the same indent the opener has must run."""
    text = "  ```!sh\necho IND\n  ```\n"
    out = expand_prompt(text, allow_code=True)
    assert out == "  IND\n", repr(out)


def test_unterminated_stream_after_python_fence_fails_closed():
    """A ```! opener must not close at the next ```python opener:
    the body never runs, the unterminated directive is dropped, the python
    fence stays."""
    text = "```!sh\necho SWALLOWED\n```python\nprint(1)\n```\n"
    out = expand_prompt(text, allow_code=True)
    assert out == "```python\nprint(1)\n```\n"


def test_fenced_directive_accepts_crlf_closer():
    """A CRLF-terminated fence closes and runs."""
    text = "```!sh\r\necho CRLF\r\n```\r\n"
    out = expand_prompt(text, allow_code=True)
    assert "CRLF" in out, repr(out)


def test_fenced_directive_with_foreign_fence_in_body_never_executes(tmp_path):
    """A body carrying its own ``` opener must not run AT ALL: the shell would
    execute everything before the stray fence."""
    marker = tmp_path / "marker"
    text = "```!sh\nprintf SIDE_EFFECT > " + str(marker) + "\n```python\nprint(1)\n```\n"
    assert "\n" in text  # real newlines, not escaped ones
    runner_calls = []
    out = expand_prompt(text, allow_code=True, subsystems={"sh": (True, _recording_sh(runner_calls))})
    assert runner_calls == [], runner_calls
    assert not marker.exists()
    assert out == "```python\nprint(1)\n```\n"


def test_file_directive_with_non_utf8_bytes_embeds_nothing(tmp_path):
    """A non-UTF-8 file raises UnicodeDecodeError (a ValueError), not OSError;
    embeds nothing either way."""
    path = tmp_path / "bin.dat"
    path.write_bytes(b"\xff\xfe\x00binary\xff")
    # warns and embeds nothing (on_error=drop default)
    out = expand_prompt(f"!{{file {path}}}", allow_code=True)
    assert out == ""
    # on_error=raise propagates
    with pytest.raises(PromptExpansionError):
        expand_prompt(f"!{{file {path}}}", allow_code=True, on_error="raise")
    # a directive after the broken one still runs (warn path, not silent "")
    out2 = expand_prompt(f"!{{file {path}}} and !{{env AFTER}}", allow_code=True, env={"AFTER": "SURVIVED"})
    assert out2.endswith(" and SURVIVED"), repr(out2)


def test_expansion_accepts_subsystems_and_warning_sink(capsys):
    from js.promptexpand import expand_prompt

    warnings = []
    result = expand_prompt("!{custom hi} !{missing}",
                           subsystems={"custom": (False, lambda body, **kwargs: "!{custom again}")},
                           warn=lambda message, **fields: warnings.append((message, fields)))
    assert result == "!{custom again} "
    assert len(warnings) == 1
    assert capsys.readouterr().err == ""


# ---- braces inside inline arguments ----

def test_inline_arguments_keep_balanced_braces():
    assert expand_prompt(
        'dir: !{sh printf %s "${JS_TEST_UNSET_NAME:-fallback}"} end', allow_code=True,
    ) == "dir: fallback end"
    assert expand_prompt(
        "!{sh printf 'a b\\n' | awk '{print $2}'}", allow_code=True,
    ) == "b"
    assert expand_prompt(
        '!{sh printf %s "${JS_TEST_UNSET_A:-${JS_TEST_UNSET_B:-deep}}"}', allow_code=True,
    ) == "deep"


def test_inline_arguments_with_an_unbalanced_brace_end_at_the_first_closing_brace():
    assert expand_prompt('!{sh printf %s "{"} tail', allow_code=True) == "{ tail"


def test_inline_directive_stops_before_later_braces_in_the_prompt():
    assert expand_prompt("!{env A} then {x} and {{B}}", env={"A": "1", "B": "2"}) == "1 then {x} and 2"
