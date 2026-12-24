"""`js expand`: what it prints is what a run sends, every directive it met is
in the trace with what it did, and it saves nothing."""

from __future__ import annotations

import io
import json
import shutil
import sys

import pytest
from repl_driver import stub_screen, turn_stub
from turn_driver import reply

from js import cli, entry, paths, promptexpand, runtime

# The settings `-u openai+http://model@local.test/v1` gives a run.
ROUTE = ["--extra", "MODEL=model", "--extra", "PROVIDER=openai-completions",
         "--extra", "BASE_URL=http://local.test/v1", "--extra", "API_KEY=sk-dummy-key"]

PROMPT = """\
cwd=!{sh pwd}
dir=%%CURRENT_DIR%%
agent=%%CURRENT_SESSION_AGENT%% in %%CURRENT_AGENT_DIR%%
mode={{JS_MODE}}
missing=[!{file /nonexistent/expand-probe}]
"""


@pytest.fixture
def work(tmp_path, monkeypatch):
    directory = tmp_path / "work"
    directory.mkdir()
    monkeypatch.chdir(directory)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO()))
    return directory


@pytest.fixture
def agent(work):
    directory = paths.home() / "etc" / "agents" / "probe"
    directory.mkdir(parents=True)
    (directory / "01-prompt.md").write_text(PROMPT, encoding="utf-8")
    (directory / "02-env.md").write_text("env !{sh echo from-env}\n", encoding="utf-8")
    return directory


def _expand(capsys, *argv) -> tuple[int, str, str]:
    code = entry.main(["expand", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def _expanded(capsys, *argv) -> dict:
    code, out, err = _expand(capsys, "--json", *argv)
    assert code == 0, err
    return json.loads(out)


def _text(message) -> str:
    return "".join(getattr(part, "text", "") or "" for part in message.parts)


def _capture(monkeypatch) -> list[list]:
    """The messages of each model call a run makes; each call answers `ok`."""
    calls = []

    async def stream(**kw):
        calls.append(list(kw["messages"]))
        return reply(text="ok")
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    return calls


def test_the_system_prompt_is_the_one_a_prompt_run_sends(agent, monkeypatch, capsys):
    calls = _capture(monkeypatch)
    assert cli.main(["--agent", "probe", "-n", "-q", "-p", "hi", *ROUTE]) == 0
    capsys.readouterr()
    sent = calls[0][0]
    assert sent.role == "system"

    record = _expanded(capsys, "--agent", "probe", "--mode", "headless", *ROUTE)
    assert record["system"] == _text(sent)
    code, out, _err = _expand(capsys, "--agent", "probe", "--mode", "headless", *ROUTE)
    assert code == 0 and out == _text(sent)


@pytest.mark.parametrize("argv", [
    ["-m", "tiny-model"],
    ["--you-are", "a pirate", "--append-system-prompt", "after"],
    ["--chat"],
    ["--no-env", "--system-prompt", "replaced %%CURRENT_SESSION_AGENT%%"],
])
def test_options_and_model_assemble_what_a_prompt_run_sends(agent, monkeypatch, capsys, argv):
    """A model whose agent.yaml profile names another agent's prompt, and the
    prompt options, change what is sent; expand assembles the same."""
    (agent / "agent.yaml").write_text("tools: [shell:eager]\nmodels:\n  - match: [tiny]\n    prompt: tiny\n",
                                      encoding="utf-8")
    tiny = agent.parent / "tiny"
    tiny.mkdir()
    (tiny / "01-prompt.md").write_text("tiny persona in %%CURRENT_DIR%%", encoding="utf-8")
    calls = _capture(monkeypatch)
    assert cli.main(["--agent", "probe", "-n", "-q", "-p", "hi", *ROUTE, *argv]) == 0
    capsys.readouterr()
    sent = _text(calls[0][0])

    record = _expanded(capsys, "--agent", "probe", "--mode", "headless", *ROUTE, *argv)
    assert record["system"] == sent
    assert ("tiny persona" in sent) == (argv[0] == "-m")


def test_a_resumed_session_sends_the_prompt_it_recorded(agent, monkeypatch, capsys):
    calls = _capture(monkeypatch)
    assert cli.main(["--agent", "probe", "-s", "kept", "-q", "-p", "hi", *ROUTE]) == 0
    capsys.readouterr()
    recorded = _text(calls[0][0])
    (agent / "01-prompt.md").write_text("changed since", encoding="utf-8")

    record = _expanded(capsys, "--agent", "probe", "-s", "kept", "--mode", "headless", *ROUTE)
    assert record["system"] == recorded
    assert "changed since" not in record["system"]


def test_the_system_prompt_is_the_one_the_repl_sends(agent, monkeypatch, capsys):
    systems = []
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    stub_screen(monkeypatch, ["hi"], wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(lambda cfg, system, *a, **k: systems.append(system)))
    assert cli.main(["--agent", "probe", "-n", *ROUTE]) == 0
    capsys.readouterr()

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO()))
    record = _expanded(capsys, "--agent", "probe", *ROUTE)
    assert record["mode"] == "repl"
    assert record["system"] == systems[0]


def test_the_messages_are_the_turns_a_prompt_run_sends(agent, monkeypatch, capsys):
    (agent / "01-user.md").write_text("first !{sh echo one}", encoding="utf-8")
    (agent / "01-agent.md").write_text("seen by %%CURRENT_SESSION_AGENT%%", encoding="utf-8")
    (agent / "02-user.md").write_text("then %%PROMPT%%", encoding="utf-8")
    calls = _capture(monkeypatch)
    assert cli.main(["--agent", "probe", "-n", "-q", "-p", "hi", *ROUTE]) == 0
    capsys.readouterr()
    sent = [{"role": message.role, "content": _text(message)} for message in calls[0][1:]]

    record = _expanded(capsys, "--agent", "probe", "--messages", "-p", "hi", *ROUTE)
    assert record["mode"] == "headless"
    assert record["messages"] == sent
    assert sent[-1]["content"] == "then hi"


def test_the_prompt_is_its_own_turn_when_no_user_file_takes_it(agent, capsys):
    record = _expanded(capsys, "--agent", "probe", "--messages", "-p", "hello")
    assert record["messages"] == [{"role": "user", "content": "hello"}]


def test_a_control_word_sends_nothing_and_ends_the_exchanges(agent, capsys):
    (agent / "01-user.md").write_text("stop here\n%%HALT%%\n", encoding="utf-8")
    (agent / "02-user.md").write_text("never", encoding="utf-8")
    record = _expanded(capsys, "--agent", "probe", "--messages")
    turns = [section for section in record["sections"] if section["role"] == "user"]
    assert len(turns) == 1 and turns[0]["sent"] is False
    assert "messages" not in record


def test_each_part_names_its_file_and_together_they_are_what_is_sent(agent, capsys):
    rules = paths.home() / "JS.md"
    rules.write_text("home rules", encoding="utf-8")
    record = _expanded(capsys, "--agent", "probe", "--append-system-prompt", "appended")
    texts = {section["origin"]: section["text"] for section in record["sections"]}
    assert set(texts) == {str(rules), str(agent / "01-prompt.md"), str(agent / "02-env.md"), "--append-system-prompt"}
    assert "home rules" in texts[str(rules)]
    assert texts[str(agent / "02-env.md")] == "env from-env"
    assert "appended" in texts["--append-system-prompt"]
    # In the order it is sent, whatever blank lines stand between the parts.
    assert " ".join(texts.values()).split() == record["system"].split()


def test_a_file_is_expanded_as_its_agent_expands_it(agent, work, capsys):
    record = _expanded(capsys, "--agent", "probe")
    part = next(section for section in record["sections"] if section["origin"] == str(agent / "01-prompt.md"))

    code, out, _err = _expand(capsys, str(agent / "01-prompt.md"))
    assert code == 0
    assert out == part["text"]
    assert f"cwd={work}" in out and f"dir={work}" in out
    assert f"agent=probe in {agent}" in out
    assert "mode=repl" in out


def test_stdin_is_expanded_like_a_file(work, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("at !{sh pwd} as %%CURRENT_SESSION_AGENT%%"))
    code, out, _err = _expand(capsys)
    assert code == 0 and out == f"at {work} as defaultagent"
    monkeypatch.setattr(sys, "stdin", io.StringIO("{{EXPAND_PROBE}}"))
    monkeypatch.setenv("EXPAND_PROBE", "from the environment")
    code, out, _err = _expand(capsys, "-")
    assert code == 0 and out == "from the environment"


def _directives(capsys, work, text: str, *argv) -> dict[str, dict]:
    (work / "probe.md").write_text(text, encoding="utf-8")
    record = _expanded(capsys, str(work / "probe.md"), *argv)
    return {d["source"]: d for section in record["sections"] for d in section["directives"]}


def test_the_trace_says_what_each_directive_did(work, monkeypatch, capsys):
    monkeypatch.delenv("EXPAND_UNSET", raising=False)
    found = _directives(capsys, work, "\n".join([
        "!{sh echo out}",
        "!{file /nonexistent/expand-probe}",
        "!{sh echo bad >&2; exit 3}",
        "!{sh echo partial; exit 4}",
        "%%NO_SUCH_BUILTIN%%",
        "{{EXPAND_UNSET}}",
        "`!{sh echo kept}`",
        "!{sh echo %%NOT_ONE%%}",
        "!{nosuch thing}",
    ]))
    assert found["!{sh echo out}"]["status"] == promptexpand.OK
    assert found["!{sh echo out}"]["output"] == "out"
    missing = found["!{file /nonexistent/expand-probe}"]
    assert missing["status"] == promptexpand.MISSING and "/nonexistent/expand-probe" in missing["reason"]
    failed = found["!{sh echo bad >&2; exit 3}"]
    assert (failed["status"], failed["exit_code"], failed["stderr"], failed["output"]) == (
        promptexpand.FAILED, 3, "bad", "")
    exited = found["!{sh echo partial; exit 4}"]
    assert (exited["status"], exited["exit_code"], exited["output"]) == (promptexpand.EXITED, 4, "partial")
    assert found["%%NO_SUCH_BUILTIN%%"]["status"] == promptexpand.UNKNOWN
    assert found["%%NO_SUCH_BUILTIN%%"]["output"] == "%%NO_SUCH_BUILTIN%%"
    assert found["{{EXPAND_UNSET}}"]["status"] == promptexpand.UNSET
    assert found["`!{sh echo kept}`"]["status"] == promptexpand.LITERAL
    assert found["!{sh echo %%NOT_ONE%%}"]["unknown"] == ["%%NOT_ONE%%"]
    assert found["!{nosuch thing}"]["status"] == promptexpand.FAILED
    assert [found[source]["line"] for source in ("!{sh echo out}", "%%NO_SUCH_BUILTIN%%")] == [1, 5]
    assert all(d["seconds"] >= 0 for d in found.values())


@pytest.mark.parametrize("off", [["--im-a-pussy"], ["--extra", "INLINE_CODE=off"]])
def test_code_directives_follow_inline_code(work, capsys, off):
    found = _directives(capsys, work, "a=!{sh echo ran} b=!{env HOME}", *off)
    assert found["!{sh echo ran}"]["status"] == promptexpand.OFF
    assert found["!{sh echo ran}"]["output"] == ""
    assert found["!{env HOME}"]["status"] == promptexpand.OK


def test_a_plain_expansion_warns_as_a_run_does(work, capsys):
    (work / "probe.md").write_text("x !{sh exit 3} y", encoding="utf-8")
    code, out, err = _expand(capsys, str(work / "probe.md"))
    assert code == 0 and out == "x  y"
    assert err.strip()


def test_the_trace_view_names_each_file(agent, capsys):
    code, out, _err = _expand(capsys, "--agent", "probe", "--trace")
    assert code == 0
    assert str(agent.name) in out and "01-prompt.md" in out and "02-env.md" in out
    assert "/nonexistent/expand-probe" in out


def test_expand_saves_no_session(agent, capsys):
    _expanded(capsys, "--agent", "probe", "--messages")
    sessions = paths.home() / "var" / "sessions"
    assert not sessions.exists() or not any(sessions.rglob("session.jsonl"))


def test_an_unknown_agent_or_file_is_refused(work, capsys):
    code, _out, err = _expand(capsys, "--agent", "no-such-agent")
    assert code == 2 and err
    code, _out, err = _expand(capsys, "no-such-file.md")
    assert code == 2 and err


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="-C needs bubblewrap")
def test_under_c_code_runs_in_dir(tmp_path, work, capsys):
    jailed = tmp_path / "jailed"
    jailed.mkdir()
    (jailed / "probe.md").write_text("!{sh pwd} %%CURRENT_DIR%% !{env JS_JAIL} %%JAIL_DIR%%", encoding="utf-8")
    code, out, err = _expand(capsys, "-C", str(jailed), str(jailed / "probe.md"))
    assert code == 0, err
    assert out == f"{jailed} {jailed} {jailed} {jailed}"
