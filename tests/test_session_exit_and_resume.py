"""Leaving a session and coming back: the exit hint, --last, and /quit with a
closing note."""

from __future__ import annotations

import shlex

import pytest
from repl_driver import run_async, stub_screen, turn_stub

from js import cli, logins
from js.config import from_env
from js.memory import load_replay_messages, turn_cut_off


def _reply(cfg, system, messages, *a, **k):
    messages.append({"role": "assistant", "content": "ok"})


def _repl(monkeypatch, tmp_path, argv, lines=(), run_turn=lambda *a, **k: None):
    """Launch `js *argv` over *lines*; it exits on EOF."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.delenv("JS_MODEL", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    stub_screen(monkeypatch, lines, wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn))
    return cli.main([*argv])


def _session(monkeypatch, tmp_path, lines, **state_kwargs):
    """Run the REPL over *lines* on a fresh session; return its state and config."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(lambda *a, **k: None))
    cfg = from_env()
    return run_async(monkeypatch, cfg, lines, wait=True, **state_kwargs), cfg


def _only_session(tmp_path):
    found = list((tmp_path / ".js" / "var" / "sessions").rglob("session.jsonl"))
    assert len(found) == 1, found
    return found[0]


def _resume_args(output: str) -> list[str]:
    line = next(line for line in reversed(output.splitlines()) if "js -" in line)
    return shlex.split(line[line.index("js -"):])


def test_exit_prints_a_runnable_resume_command(monkeypatch, tmp_path, capsys):
    assert _repl(monkeypatch, tmp_path, ["--model", "cliapiproxy/claude-opus-5"], ["hello"], run_turn=_reply) == 0

    args = _resume_args(capsys.readouterr().out)
    assert args[0] == "js" and len(args) == 5
    assert dict(zip(args[1::2], args[2::2])) == {
        "--model": "cliapiproxy/claude-opus-5", "--session": _only_session(tmp_path).parent.name}


def test_leaving_the_repl_prints_the_resume_command(monkeypatch, tmp_path, capsys):
    assert _repl(monkeypatch, tmp_path, ["--session", "kept"], ["hello"], run_turn=_reply) == 0

    args = _resume_args(capsys.readouterr().out)
    assert args[args.index("--session") + 1] == "kept"


@pytest.mark.parametrize("model", ["deepseek/x", "openrouter/google/x"], ids=["login", "environment key"])
@pytest.mark.parametrize("after", [[], ["more"]], ids=["unused", "used"])
def test_the_resume_command_comes_back_on_the_model_switched_to(monkeypatch, tmp_path, capsys, model, after):
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "login-store")
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="saved-key"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-key")
    assert _repl(monkeypatch, tmp_path, ["--model", "cliapiproxy/claude-opus-5"],
                 ["hello", f"/model {model}", *after], run_turn=_reply) == 0
    args = _resume_args(capsys.readouterr().out)
    ran = []

    def record(cfg, system, messages, *a, **k):
        ran.append((cfg.provider_id, cfg.model))
        _reply(cfg, system, messages)

    assert _repl(monkeypatch, tmp_path, args[1:], ["again"], run_turn=record) == 0
    assert ran == [tuple(model.split("/", 1))]


def test_the_resume_command_keeps_the_run_options(monkeypatch, tmp_path, capsys):
    assert _repl(monkeypatch, tmp_path, ["--no-tools", "--session", "kept"], ["hello"], run_turn=_reply) == 0

    assert "--no-tools" in _resume_args(capsys.readouterr().out)


def test_last_resumes_the_previous_session(monkeypatch, tmp_path):
    _repl(monkeypatch, tmp_path, [], lines=["first run"], run_turn=_reply)
    session_file = _only_session(tmp_path)
    resumed: list = []

    def record(cfg, system, messages, *a, **k):
        resumed.append([m["content"] for m in messages])

    stub_screen(monkeypatch, ["second run"], wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(record))
    assert cli.main(["--last"]) == 0

    assert _only_session(tmp_path) == session_file
    assert resumed == [["first run", "ok", "second run"]]


def test_last_passes_over_a_chat_left_empty_and_goes_on_with_any_agent(monkeypatch, tmp_path):
    _repl(monkeypatch, tmp_path, [], lines=["first run"], run_turn=_reply)
    first = _only_session(tmp_path)
    _repl(monkeypatch, tmp_path, ["-a", "slim"], lines=["another agent's"], run_turn=_reply)
    [theirs] = {*first.parents[1].glob("*/session.jsonl")} - {first}
    _repl(monkeypatch, tmp_path, [])
    _repl(monkeypatch, tmp_path, ["--last"], lines=["second run"], run_turn=_reply)
    assert [m["content"] for m in load_replay_messages(theirs)] == ["another agent's", "ok", "second run", "ok"]

    _repl(monkeypatch, tmp_path, ["-a", "defaultagent", "--last"], lines=["third run"], run_turn=_reply)
    assert [m["content"] for m in load_replay_messages(first)] == ["first run", "ok", "third run", "ok"]


def test_last_reports_when_there_is_nothing_to_resume(monkeypatch, tmp_path):
    assert _repl(monkeypatch, tmp_path, ["--last"]) == 2


def test_last_refuses_to_fight_an_explicit_session(monkeypatch, tmp_path):
    assert _repl(monkeypatch, tmp_path, ["--last", "--session", "somewhere"]) == 2


def test_quit_with_a_note_records_it_for_the_next_turn(monkeypatch, tmp_path):
    _session(monkeypatch, tmp_path, ["/quit back in an hour"])

    messages = load_replay_messages(_only_session(tmp_path))
    assert [m["role"] for m in messages] == ["user"]
    assert "back in an hour" in messages[0]["content"]
    # js's own note, not a question of the user's left without its answer.
    assert not turn_cut_off(messages)
    assert messages[0]["author"] == "js"


def test_a_closing_note_never_leaves_two_user_messages_in_a_row(monkeypatch, tmp_path):
    # Strict-alternation providers reject back-to-back user turns outright.
    _session(monkeypatch, tmp_path, ["a question", "/quit heading out"])

    messages = load_replay_messages(_only_session(tmp_path))
    roles = [m["role"] for m in messages]
    assert not any(a == b == "user" for a, b in zip(roles, roles[1:]))
    assert "heading out" in messages[-1]["content"]


def test_bare_quit_leaves_no_note(monkeypatch, tmp_path):
    _session(monkeypatch, tmp_path, ["a question", "/quit"])

    messages = load_replay_messages(_only_session(tmp_path))
    assert [m["content"] for m in messages] == ["a question"]
