"""A session that continues in a different mode from its last turn (-p versus
the REPL) tells the model once, on the next user message."""

from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from repl_driver import run_async, stub_screen, turn_stub
from test_repl_harness import make_cfg

from js import cli, conversation, memory, snippets
from js.memory import load_replay_messages

SESSION = "modeswitch"


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("JS_DEFAULT_AGENT", "JS_SESSION", "JS_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    async def no_compaction(*_a, **_k):
        return None

    monkeypatch.setattr(conversation, "maybe_auto_compact_async", no_compaction)
    sent: list[str] = []

    def run_turn_stub(cfg, system, messages, *_a, **_k):
        sent.append(str(messages[-1]["content"]))
        messages.append({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))
    return sent


def _one_shot(text):
    assert cli.main(["--session", SESSION, "-p", text]) == 0


def _repl(monkeypatch, lines):
    stub_screen(monkeypatch, lines, wait=True)
    cli.main(["--session", SESSION])


def _session_file(tmp_path):
    found = list((tmp_path / ".js" / "var" / "sessions").rglob(f"{SESSION}/session.jsonl"))
    assert len(found) == 1, found
    return found[0]


def _notice(tmp_path, *turns):
    """The reminder note_mode_switch attaches to a turn in turns[-1] after
    turns in the others, in a scratch session."""
    session = Path(tempfile.mkdtemp(dir=tmp_path)) / "scratch.jsonl"
    for mode in turns[:-1]:
        memory.record_turn_mode(session, mode)
    cfg = SimpleNamespace(session_file=session)
    return conversation.note_mode_switch(cfg, {"role": "user", "content": ""}, turns[-1])["content"]


def _without(sent, notice):
    """The user's own text in a message that carries ``notice`` once."""
    assert notice and sent.count(notice) == 1
    return sent.replace(notice, "").strip()


def _reminders(tmp_path, notice):
    return [m for m in load_replay_messages(_session_file(tmp_path)) if notice in str(m.get("content", ""))]


def test_one_shot_then_repl_carries_the_interactive_reminder_once(monkeypatch, tmp_path, home):
    _one_shot("first")
    _repl(monkeypatch, ["second", "third"])

    notice = _notice(tmp_path, "-p", "repl")
    assert home[0] == "first"
    assert _without(home[1], notice) == "second"
    assert home[2] == "third"
    assert len(_reminders(tmp_path, notice)) == 1


def test_repl_then_one_shot_carries_the_one_shot_reminder(monkeypatch, tmp_path, home):
    _repl(monkeypatch, ["first"])
    _one_shot("second")

    assert home[0] == "first" and len(home) == 2
    assert _without(home[1], _notice(tmp_path, "repl", "-p")) == "second"


def test_a_one_shot_after_chat_after_a_one_shot_says_the_session_began_as_a_one_shot(monkeypatch, tmp_path, home):
    _one_shot("first")
    _repl(monkeypatch, ["second"])
    _one_shot("third")

    note = _notice(tmp_path, "-p", "repl", "-p")
    assert _without(home[2], note) == "third"
    assert note != _notice(tmp_path, "repl", "-p")
    assert memory.first_turn_mode(_session_file(tmp_path)) == "-p"


def test_unchanged_mode_carries_no_reminder(monkeypatch, tmp_path, home):
    _one_shot("first")
    _one_shot("second")
    _repl(monkeypatch, ["third"])
    _repl(monkeypatch, ["fourth"])

    assert home[1] == "second"
    assert home[3] == "fourth"
    assert _reminders(tmp_path, snippets.render("mode-presence-prompt")) == []


def test_a_repl_launch_with_no_turn_does_not_change_the_mode(monkeypatch, tmp_path, home):
    _one_shot("first")
    _repl(monkeypatch, [])
    _one_shot("second")

    assert home == ["first", "second"]


def test_async_repl_after_one_shot_carries_the_reminder(monkeypatch, tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    memory.record_turn_mode(cfg.session_file, "-p")
    sent: list[str] = []

    async def run_turn_async_stub(cfg, system, messages, *_a, **_k):
        sent.append(str(messages[-1]["content"]))
        messages.append({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", run_turn_async_stub)

    run_async(monkeypatch, cfg, ["hello", "again"])

    assert _without(sent[0], _notice(tmp_path, "-p", "repl")) == "hello"
    assert sent[1:] == ["again"]


def test_record_turn_mode_reports_only_a_change(tmp_path):
    session = tmp_path / "s.jsonl"

    assert memory.record_turn_mode(session, "-p") is None
    assert memory.record_turn_mode(session, "-p") is None
    assert memory.record_turn_mode(session, "repl") == "-p"
    assert memory.record_turn_mode(session, "repl") is None
    assert memory.record_turn_mode(session, "-p") == "repl"
