"""A `-p` run through `cli.main`: the exit code each ending gives, the
session_end handlers and the Continue line that follow every ending, what the
session holds, the stats file, and the JSON records of a run that saves
nothing or is interrupted."""

from __future__ import annotations

import io
import json
import sys
from dataclasses import replace
from unittest.mock import AsyncMock

import ai
import ai.types.usage
import pytest
from repl_driver import turn_stub
from test_agent_messages import _agent, _model
from turn_driver import js, reply

from js import (
    compaction,
    messages as msgs,
    model_metadata,
    run_opening,
    runtime,
    session_store,
    settings,
    snippets,
)
from js.memory import load_replay_messages

# The line's own words, whichever side of the command they stand on.
CONTINUE = max(msgs.CONTINUE_HINT.text(command="\0").split("\0"), key=len)


def _session(tmp_path, name: str):
    return session_store.folder_for(tmp_path) / name / "session.jsonl"


def _records(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines()]


def _answering(text: str):
    def turn(cfg, system, messages, telemetry, **kwargs):
        messages.append({"role": "assistant", "content": text})
    return turn


def _raising(failure: BaseException):
    def turn(cfg, system, messages, telemetry, **kwargs):
        raise failure
    return turn


def test_an_empty_prompt_exits_2_before_any_request(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {})
    requests = _model(monkeypatch, [])

    assert js(monkeypatch, "--session", "kept", "-p", "   ") == 2

    assert requests == []
    assert not _session(tmp_path, "kept").exists()
    assert CONTINUE not in capsys.readouterr().err


def test_an_attachment_that_is_not_there_exits_2_before_any_request(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {})
    requests = _model(monkeypatch, [])

    assert js(monkeypatch, "--session", "kept", "-f", str(tmp_path / "missing.txt"), "-p", "look") == 2

    assert requests == []
    assert [m for m in load_replay_messages(_session(tmp_path, "kept")) if m["role"] == "user"] == []
    assert CONTINUE in capsys.readouterr().err


@pytest.mark.parametrize("turn, code", [
    (_answering("done"), 0),
    (_answering(""), 1),
    (_raising(RuntimeError("provider down")), 1),
    (_raising(KeyboardInterrupt()), 130),
], ids=["answered", "no answer", "failed", "interrupted"])
def test_session_end_runs_and_the_continue_line_prints_however_the_run_ends(tmp_path, monkeypatch, capsys,
                                                                             turn, code):
    _agent(tmp_path, monkeypatch, {})
    (tmp_path / ".js" / "jsrc").write_text("on session_end stats\n", encoding="utf-8")
    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(turn))

    assert js(monkeypatch, "--session", "kept", "-p", "look") == code

    err = capsys.readouterr().err
    assert msgs.COST_NONE.text() in err
    assert err.count(CONTINUE) == 1


@pytest.mark.parametrize("flag", ["-q", "-n"])
def test_a_quiet_or_unsaved_run_prints_no_continue_line(tmp_path, monkeypatch, capsys, flag):
    _agent(tmp_path, monkeypatch, {})
    _model(monkeypatch, ["done"])

    assert js(monkeypatch, flag, "-p", "look") == 0

    captured = capsys.readouterr()
    assert captured.out == "done\n"
    assert CONTINUE not in captured.err


def test_a_run_whose_reader_has_gone_finishes_and_saves_its_chat(tmp_path, monkeypatch):
    """`js -p | head -1`: the pipe closes before the answer is out."""
    _agent(tmp_path, monkeypatch, {})
    _model(monkeypatch, ["one\ntwo"])

    class Gone(io.StringIO):
        def write(self, text):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(sys, "stdout", Gone())
    monkeypatch.setattr(sys, "stderr", Gone())
    assert js(monkeypatch, "--session", "kept", "-p", "look") == 0

    assert [m["content"] for m in load_replay_messages(_session(tmp_path, "kept"))] == ["look", "one\ntwo"]


def test_a_resumed_run_after_the_agent_prompt_changed_is_told_once(tmp_path, monkeypatch):
    directory = _agent(tmp_path, monkeypatch, {})
    requests = _model(monkeypatch, ["one", "two", "three"])
    session = _session(tmp_path, "kept")

    assert js(monkeypatch, "--session", "kept", "-p", "first") == 0
    (directory / "00-prompt.md").write_text("CHANGED", encoding="utf-8")
    assert js(monkeypatch, "--session", "kept", "-p", "second") == 0
    assert js(monkeypatch, "--session", "kept", "-p", "third") == 0

    notice = snippets.render("prompt-changed")
    users = [m["content"] for m in load_replay_messages(session) if m["role"] == "user"]
    assert (users[0], users[2:]) == ("first", ["third"])
    assert users[1].startswith("second") and users[1].count(notice) == 1
    # The session keeps the system prompt it started with.
    assert requests[2][0] == requests[0][0]


def test_a_stats_file_records_the_answered_turn(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {})
    _model(monkeypatch, ["done"])
    path = tmp_path / "stats.json"

    assert js(monkeypatch, "-n", "--stats-json", str(path), "-p", "question") == 0

    written = json.loads(path.read_text(encoding="utf-8"))
    assert (written["agent"], written["model"]) == ("voice", "offline-test-model")
    [row] = written["turns"]
    assert (row["prompt"], row["ok"], row["error"]) == ("question", True, None)


def _cut(text: str):
    """A reply the output cap cut short."""
    return replace(reply(text=text), finish_reason="incomplete:max_output_tokens",
                   incomplete_reason="max_output_tokens")


@pytest.mark.parametrize("replies, answer", [
    ([_cut("1 2 3 "), _cut("4 5 6 "), reply(text="7 8")], "1 2 3 4 5 6 7 8"),
    ([reply(("c1", "read", '{"path": "a.txt"}'), text="Reading. "), _cut("1 2 "), reply(text="3")], "1 2 3"),
    ([_cut("Reading. "), reply(("c1", "read", '{"path": "a.txt"}')), reply(text="done")], "done"),
], ids=["cut twice", "cut after a tool", "a tool after the cut"])
def test_an_answer_the_output_cap_cut_short_prints_whole(tmp_path, monkeypatch, capsys, replies, answer):
    _agent(tmp_path, monkeypatch, {"agent.yaml": "tools: [read]\n"})
    (tmp_path / "a.txt").write_text("text", encoding="utf-8")
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 1000)
    left = iter(replies)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kwargs: next(left))

    assert js(monkeypatch, "--max-out", "1000", "-p", "count") == 0
    assert capsys.readouterr().out == f"{answer}\n"


def test_a_json_run_that_saves_nothing_names_no_session(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {})
    _model(monkeypatch, ["done"])

    assert js(monkeypatch, "--json-stream", "-n", "-p", "look") == 0

    records = _records(capsys.readouterr().out)
    assert (records[0]["type"], records[0]["id"], records[0]["file"]) == ("start", None, None)
    assert (records[-1]["type"], records[-1]["session"], records[-1]["answer"]) == ("end", None, "done")


def test_an_interrupted_json_run_ends_with_an_error_then_exit_130(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {})
    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(_raising(KeyboardInterrupt())))

    assert js(monkeypatch, "--json-stream", "--session", "kept", "-p", "look") == 130

    records = _records(capsys.readouterr().out)
    assert records[0]["type"] == "start"
    assert [record["type"] for record in records[-2:]] == ["error", "end"]
    assert (records[-1]["ok"], records[-1]["exit_code"]) == (False, 130)


@pytest.mark.parametrize("stopped, code, error", [
    (KeyboardInterrupt(), 130, msgs.TURN_INTERRUPTED.text()),
    (settings.DefaultsError("settings.json: no MODEL"), 1, "settings.json: no MODEL"),
    (SystemExit(3), 3, None),
], ids=["interrupt", "message", "code"])
def test_a_json_run_stopped_before_its_turn_still_ends_its_stream(tmp_path, monkeypatch, capsys, stopped, code, error):
    _agent(tmp_path, monkeypatch, {})

    def opening(*_args, **_kwargs):
        raise stopped

    monkeypatch.setattr(run_opening, "open_run", opening)
    assert js(monkeypatch, "--json-stream", "-p", "look") == code

    records = _records(capsys.readouterr().out)
    assert [record["type"] for record in records] == ["start", "error", "end"]
    # A stop with no words of its own is said by its exit code.
    message = records[1]["message"]
    assert message == error if error else str(code) in message
    assert (records[2]["ok"], records[2]["exit_code"]) == (False, code)


def test_a_run_that_saves_nothing_does_not_compact(tmp_path, monkeypatch):
    _agent(tmp_path, monkeypatch, {})

    def stream(**kwargs):
        kwargs["on_text"]("done")
        return reply(text="done", usage=ai.types.usage.Usage(input_tokens=180_000, output_tokens=1))

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    compact = AsyncMock(return_value=msgs.COMPACTED.said(keep_from=1, total=2, model="fixture"))
    monkeypatch.setattr(compaction, "compact_now", compact)
    window = ["--extra", 'CONTEXT_SIZE_PER_MODEL={"offline-test-model": 200000}',
              "--extra", "COMPACTION_KEEP_RECENT_TOKENS=1", "--extra", "COMPACTION_MIN_SAVINGS_TOKENS=1"]

    assert js(monkeypatch, *window, "-n", "-p", "look") == 0
    assert compact.await_count == 0
    assert js(monkeypatch, *window, "--session", "kept", "-p", "look") == 0
    assert compact.await_count == 1
