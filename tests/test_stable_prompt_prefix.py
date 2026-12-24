"""A session sends one system prompt for its whole life.

The caching that stable prefix enables is covered in test_prompt_cache_wire_shape
and test_prompt_cache_key_per_session."""

from __future__ import annotations

from repl_driver import stub_screen, turn_stub

from js import cli, memory, snippets
from js.memory import append_system_prompt, load_replay_messages, load_system_prompt


def test_recorded_system_prompt_round_trips(tmp_path):
    session = tmp_path / "session.jsonl"

    append_system_prompt(session, "SYSTEM ONE")

    assert load_system_prompt(session) == "SYSTEM ONE"


def test_no_recorded_system_prompt_reads_as_absent(tmp_path):
    session = tmp_path / "session.jsonl"
    memory.append_message(session, {"role": "user", "content": "hi"})

    assert load_system_prompt(session) is None


def test_a_multiline_prompt_survives_the_round_trip(tmp_path):
    session = tmp_path / "session.jsonl"
    system = 'line one\nline "two"\n\ttabbed\n'

    append_system_prompt(session, system)

    assert load_system_prompt(session) == system


def _repl(monkeypatch, tmp_path, argv, lines=()):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.delenv("JS_MODEL", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    seen: list[str] = []

    def record_turn(cfg, system, *a, **k):
        seen.append(system)

    stub_screen(monkeypatch, lines, wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(record_turn))
    assert cli.main([*argv]) == 0
    return seen


def _only_session(tmp_path):
    found = list((tmp_path / ".js" / "var" / "sessions").rglob("session.jsonl"))
    assert len(found) == 1, found
    return found[0]


def _agent_prompt(tmp_path, body):
    prompts = tmp_path / ".js" / "etc" / "agents" / "defaultagent"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "01-prompt.md").write_text(body, encoding="utf-8")


def test_a_resumed_session_sends_the_prompt_it_started_with(monkeypatch, tmp_path):
    _agent_prompt(tmp_path, "ORIGINAL PROMPT\n")
    first = _repl(monkeypatch, tmp_path, [], lines=["one"])

    # The agent prompt changes on disk between runs, as a live clock in it would.
    _agent_prompt(tmp_path, "REBUILT PROMPT\n")
    second = _repl(monkeypatch, tmp_path, ["--session", _only_session(tmp_path).parent.name], lines=["two"])

    assert "ORIGINAL PROMPT" in first[0]
    assert second[0] == first[0]


def _notices(session_file):
    return [
        m for m in load_replay_messages(session_file)
        if m.get("role") == "user" and snippets.render("prompt-changed") in str(m.get("content", ""))
    ]


def test_prompt_drift_is_reported_as_a_message_not_a_new_prefix(monkeypatch, tmp_path):
    _agent_prompt(tmp_path, "ORIGINAL PROMPT\n")
    _repl(monkeypatch, tmp_path, [], lines=["one"])
    session_file = _only_session(tmp_path)

    assert _notices(session_file) == []

    _agent_prompt(tmp_path, "REBUILT PROMPT\n")
    _repl(monkeypatch, tmp_path, ["--session", session_file.parent.name], lines=["two"])
    assert len(_notices(session_file)) == 1

    _repl(monkeypatch, tmp_path, ["--session", session_file.parent.name], lines=["three"])
    assert len(_notices(session_file)) == 1


def test_an_unchanged_prompt_reports_no_drift(monkeypatch, tmp_path):
    _agent_prompt(tmp_path, "STEADY PROMPT\n")
    _repl(monkeypatch, tmp_path, [], lines=["one"])
    session_file = _only_session(tmp_path)

    _repl(monkeypatch, tmp_path, ["--session", session_file.parent.name])

    assert _notices(session_file) == []


def test_expanded_output_that_differs_per_launch_is_not_a_prompt_change(monkeypatch, tmp_path):
    # A directive such as a clock expands differently on every launch while the
    # prompt files stay the same.
    _agent_prompt(tmp_path, "PROMPT AT {{JS_TEST_CLOCK}}\n")
    monkeypatch.setenv("JS_TEST_CLOCK", "10:00")
    first = _repl(monkeypatch, tmp_path, [], lines=["one"])
    session_file = _only_session(tmp_path)

    monkeypatch.setenv("JS_TEST_CLOCK", "10:05")
    second = _repl(monkeypatch, tmp_path, ["--session", session_file.parent.name], lines=["two"])

    assert "10:00" in first[0]
    assert second[0] == first[0]
    assert _notices(session_file) == []


def test_prompt_change_is_reported_once_across_resumes(tmp_path):
    session = tmp_path / "session.jsonl"

    # Birth: the recorded prompt is the on-disk prompt.
    assert memory.last_prompt_seen(session) is None
    assert memory.record_prompt_seen(session, "PROMPT ONE") is False

    # The prompt files change, then the session resumes.
    assert memory.record_prompt_seen(session, "PROMPT TWO") is True

    # Resumed again with no further edit.
    assert memory.record_prompt_seen(session, "PROMPT TWO") is False
    assert memory.last_prompt_seen(session) == memory.prompt_fingerprint("PROMPT TWO")


def test_the_prompt_change_notice_does_not_ask_for_a_restart():
    assert "restart" not in snippets.render('prompt-changed').lower()
