"""js reports its agent state to the Herdr pane it runs in (`js.herdr`)."""

from __future__ import annotations

import json
import socket
import threading

import pytest

from js import events, herdr, settings


def _env(tmp_path, **extra):
    return {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_SOCKET_PATH": str(tmp_path / "s.sock"), **extra}


class _Recorder:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()

    def __call__(self, method, params):
        self.entered.set()
        self.gate.wait(5)
        self.sent.append((method, params))


def test_pane_env_needs_every_variable_and_no_reporter_above(tmp_path):
    env = _env(tmp_path)
    assert herdr.pane_env(env) == ("w1:p1", env["HERDR_SOCKET_PATH"])
    assert herdr.pane_env({**env, "HERDR_ENV": "0"}) is None
    assert herdr.pane_env({k: v for k, v in env.items() if k != "HERDR_PANE_ID"}) is None
    assert herdr.pane_env({**env, herdr.REPORTER_MARK: "w1:p1"}) is None
    # A mark for another pane is a js in another pane: this one reports.
    assert herdr.pane_env({**env, herdr.REPORTER_MARK: "w2:p9"}) is not None


@pytest.mark.parametrize("command, argv", [
    ("js --agent coder --session repl-1", ["js", "--agent", "coder", "--session", "repl-1"]),
    ("js --session 'a b'", ["js", "--session", "a b"]),
    ("/usr/bin/js --session x", None),
    ("js --session \"it's\"", None),
    ("js --session 'a\nb'", None),
    (None, None),
    ("", None),
])
def test_resume_argv_keeps_only_what_herdr_accepts(command, argv):
    assert herdr.resume_argv(command) == argv


def test_a_session_reports_idle_working_idle_and_releases(tmp_path):
    env = _env(tmp_path)
    hooks = events.EventHooks()
    sent = _Recorder()
    reporter = herdr.attach(hooks, environ=env, send=sent,
                            resume=lambda: "js --session repl-1",
                            chat=lambda: ("repl-1", "/x/repl-1/session.jsonl"),
                            tokens=lambda: {"model": "m1", "agent": "default"})
    assert reporter is not None
    assert env[herdr.REPORTER_MARK] == "w1:p1"
    for event in ("session_start", "turn_start", "tool_call", "turn_end"):
        hooks.emit(event)
        reporter.flush(5)
    hooks.emit("session_end")
    methods = [(m, p.get("state")) for m, p in sent.sent]
    assert methods == [
        ("pane.report_agent", "idle"), ("pane.report_metadata", None),
        ("pane.report_agent", "working"),
        ("pane.report_agent", "idle"),
        ("pane.release_agent", None),
    ]
    seqs = [p["seq"] for _, p in sent.sent]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert all(p["pane_id"] == "w1:p1" and p["source"] == "js" and p["agent"] == "js" for _, p in sent.sent)
    assert sent.sent[0][1]["resume_argv"] == ["js", "--session", "repl-1"]
    assert (sent.sent[0][1]["agent_session_id"], sent.sent[0][1]["agent_session_path"]) == (
        "repl-1", "/x/repl-1/session.jsonl")
    assert sent.sent[1][1]["tokens"] == {"model": "m1", "agent": "default"}
    # Released: the mark is gone and nothing more is sent.
    assert herdr.REPORTER_MARK not in env
    hooks.emit("turn_start")
    reporter.flush(1)
    assert len(sent.sent) == 5


def test_only_the_newest_queued_state_is_sent(tmp_path):
    sent = _Recorder()
    reporter = herdr.Reporter("w1:p1", "unused", send=sent)
    sent.gate.clear()
    reporter.state("working")
    assert sent.entered.wait(5)  # in flight while the gate is shut
    for state in ("idle", "working", "idle"):
        reporter.state(state)
    reporter.tokens({"model": "m"})
    sent.gate.set()
    reporter.flush(5)
    assert [(m, p.get("state")) for m, p in sent.sent] == [
        ("pane.report_agent", "working"), ("pane.report_agent", "idle"), ("pane.report_metadata", None)]


def test_a_changed_token_set_clears_the_dropped_ones(tmp_path):
    hooks = events.EventHooks()
    sent = _Recorder()
    shown = {"model": "m1", "agent": "a"}
    reporter = herdr.attach(hooks, environ=_env(tmp_path), send=sent, tokens=lambda: dict(shown))
    hooks.emit("session_start")
    hooks.emit("turn_start")  # unchanged: no metadata report
    shown.pop("agent")
    shown["model"] = "m2"
    hooks.emit("turn_start")
    reporter.flush(5)
    metadata = [p["tokens"] for m, p in sent.sent if m == "pane.report_metadata"]
    assert metadata == [{"model": "m1", "agent": "a"}, {"agent": None, "model": "m2"}]


def test_no_report_outside_herdr_when_nested_or_switched_off(tmp_path, monkeypatch):
    hooks = events.EventHooks()
    assert herdr.attach(hooks, environ={}) is None
    assert herdr.attach(hooks, environ=_env(tmp_path, **{herdr.REPORTER_MARK: "w1:p1"})) is None
    monkeypatch.setattr(settings, "live_value", lambda key, *a, **k: False if key == "HERDR_REPORT" else None)
    assert herdr.attach(hooks, environ=_env(tmp_path)) is None


def test_an_observer_that_raises_does_not_stop_the_hooks():
    hooks = events.EventHooks()
    seen = []

    def boom(event, payload):
        raise RuntimeError("x")

    hooks.observe(boom)
    stop = hooks.observe(lambda event, payload: seen.append((event, payload)))
    hooks.emit("turn_end", reason="stop")
    stop()
    hooks.emit("turn_end", reason="stop")
    assert seen == [("turn_end", {"reason": "stop"})]


def test_reports_reach_the_socket_as_json_lines(tmp_path):
    path = tmp_path / "h.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen()
    lines: list[dict] = []

    def serve():
        for _ in range(2):
            conn, _ = server.accept()
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    data += conn.recv(4096)
                lines.append(json.loads(data))
                conn.sendall(b'{"ok":true}\n')

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    reporter = herdr.Reporter("w1:p1", str(path))
    reporter.state("working")
    reporter.release()
    thread.join(5)
    server.close()
    assert [line["method"] for line in lines] == ["pane.report_agent", "pane.release_agent"]
    assert lines[0]["params"]["state"] == "working" and lines[0]["id"].startswith("js:")


def test_a_dead_socket_costs_nothing(tmp_path):
    reporter = herdr.Reporter("w1:p1", str(tmp_path / "nobody.sock"))
    reporter.state("working")
    reporter.release()  # returns once the failed sends are done
    assert reporter.released
