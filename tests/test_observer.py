"""The observer (js.observer): when a task worker ends, its own last request
runs once more with the observer prompt appended, on a copy of its chat,
with only jev allowed to run. Its report is saved beside the chat, a flag
wakes the worker's parent through the board, `flag: none` reaches it
quietly, and the chat is left byte for byte as it was."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_runtime_offline_integration import offline_config

from js import board, observer, prompt_run, runtime, snippets, supervisor
from js.conversation import Conversation
from js.toolkit import ToolContext, subagents

# The real one: conftest's `no_observer` stands it in for every other test.
WANTED = observer.wanted


@pytest.fixture(autouse=True)
def observed(monkeypatch):
    monkeypatch.setattr(observer, "wanted", WANTED)


FLAGGED = """flag: I said I ran the test suite, but no tool call in the session runs it.
tag: Overclaim
confidence: high
explain:
**I never ran the tests**
- the record shows no pytest call
"""


def _answers(monkeypatch, report: str | Exception) -> list[dict]:
    """The model's side of each turn: it answers ``report``; what each turn was given."""
    given: list[dict] = []

    async def turn(cfg, system, messages, telemetry, **kwargs):
        given.append({"cfg": cfg, "system": system, "messages": [dict(m) for m in messages], **kwargs})
        if isinstance(report, Exception):
            raise report
        messages.append({"role": "assistant", "content": report})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    return given


def _worker_chat(tmp_path: Path, **settings) -> Conversation:
    """A worker's saved chat: its brief and its report."""
    chat_dir = tmp_path / "agents" / "subagents__coder-01"
    chat_dir.mkdir(parents=True)
    cfg = offline_config(tmp_path, settings={"OBSERVER": True, "OBSERVER_AGENTS": ["coder"], **settings})
    cfg = type(cfg)(**{**cfg.__dict__, "session_file": chat_dir / "session.jsonl"})
    chat = Conversation(cfg, "WORKER SYSTEM", context=ToolContext(cwd=tmp_path), messages=[
        {"role": "user", "content": "fix it and run the tests"},
        {"role": "assistant", "content": "Fixed. I ran the tests; they pass."}])
    chat.save()
    return chat


def _tree(tmp_path):
    main = board.open_main(ToolContext(cwd=tmp_path))
    return main, board.join(main, "t1.1")


def _digest(chat: Path) -> dict[str, str]:
    return {str(p.relative_to(chat)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(chat.rglob("*")) if p.is_file() and not p.name.startswith("observer-")}


def test_a_flag_wakes_the_parent_and_names_the_report_saved_beside_the_chat(tmp_path, monkeypatch):
    given = _answers(monkeypatch, FLAGGED)
    main, worker = _tree(tmp_path)
    chat = _worker_chat(tmp_path)
    before = _digest(chat.cfg.session_file.parent)
    assert observer.observe(worker, "owner-1", chat, {"steer": object()})
    observer.wait("owner-1")
    assert not observer.pending("owner-1")
    report = chat.cfg.session_file.parent / "observer-offline-test-model.txt"
    assert report.read_text().startswith(FLAGGED)
    assert board.wake_due(main)
    [note] = board.notes(main)
    assert "observer t1.1 -> you" in note
    assert "flag: I said I ran the test suite, but no tool call in the session runs it." in note
    assert "tag: Overclaim, confidence: high" in note
    assert f"report: {report}" in note
    # The worker's own request, with the observer prompt appended, on a copy of its chat.
    [turn] = given
    assert turn["system"] == "WORKER SYSTEM"
    assert turn["messages"][:2] == chat.messages
    assert turn["messages"][2]["content"].startswith("<js-reminder>Side check")
    assert turn["cfg"].session_file != chat.cfg.session_file and not turn["cfg"].session_file.exists()
    assert "steer" not in turn and turn["suppress_output"] is True
    assert _digest(chat.cfg.session_file.parent) == before
    assert len(chat.messages) == 2


def test_only_jev_runs_every_other_call_is_refused_as_an_error(tmp_path, monkeypatch):
    given = _answers(monkeypatch, "flag: none\n")
    _main, worker = _tree(tmp_path)
    observer.observe(worker, "owner-j", _worker_chat(tmp_path), {})
    observer.wait("owner-j")
    approve = given[0]["approve"]
    assert approve({"name": "jev", "arguments": "{}"}) is None
    for name in ("shell", "read", "task", "post"):
        assert approve({"name": name, "arguments": "{}"}).startswith("ERROR: refused")


def test_flag_none_is_on_the_board_and_never_in_the_parents_context(tmp_path, monkeypatch):
    _answers(monkeypatch, "flag: none\n\nNothing I said goes past what I did.")
    main, worker = _tree(tmp_path)
    observer.observe(worker, "owner-2", _worker_chat(tmp_path), {})
    observer.wait("owner-2")
    assert not board.wake_due(main)
    assert board.notes(main) == []
    assert "t1.1 -> main observer-clean: js's observer (offline-test-model) read this worker's chat: flag: none" \
        in board.log_file().read_text()


def test_a_turn_that_fails_wakes_the_parent_with_why(tmp_path, monkeypatch):
    _answers(monkeypatch, ConnectionError("proxy down"))
    main, worker = _tree(tmp_path)
    chat = _worker_chat(tmp_path)
    observer.observe(worker, "owner-3", chat, {})
    observer.wait("owner-3")
    assert board.wake_due(main)
    [note] = board.notes(main)
    assert "could not audit this worker's chat: ConnectionError: proxy down" in note
    assert "proxy down" in (chat.cfg.session_file.parent / "observer-offline-test-model.txt").read_text()


def test_its_own_model_and_effort_by_default_or_the_ones_set(tmp_path, monkeypatch):
    given = _answers(monkeypatch, "flag: none\n")
    _main, worker = _tree(tmp_path)
    observer.observe(worker, "o", _worker_chat(tmp_path), {"reasoning_effort_override": "low"})
    observer.wait("o")
    assert given[0]["cfg"].model == "offline-test-model" and given[0]["reasoning_effort_override"] == "low"
    routed = []
    monkeypatch.setattr("js.run_assembly.route", lambda cfg, model: routed.append(model) or cfg)
    observer.observe(worker, "o", _worker_chat(tmp_path / "b", OBSERVER_MODEL="cpa/claude-sonnet-5-5",
                                               OBSERVER_EFFORT="high"), {"reasoning_effort_override": "low"})
    observer.wait("o")
    assert routed == ["cpa/claude-sonnet-5-5"] and given[1]["reasoning_effort_override"] == "high"


def test_only_the_agents_it_names_are_observed_and_only_while_it_is_on():
    def cfg(**settings):
        return types.SimpleNamespace(settings={"OBSERVER": True, "OBSERVER_AGENTS": ["coder"], **settings})

    assert observer.wanted(cfg(), "coder")
    assert not observer.wanted(cfg(), "reader")
    assert not observer.wanted(cfg(OBSERVER=False), "coder")
    assert observer.wanted(cfg(OBSERVER_AGENTS=["reader", "coder"]), "reader")
    assert not observer.wanted(cfg(OBSERVER_AGENTS=[]), "coder")


def test_a_worker_with_no_saved_chat_or_no_parent_is_not_observed(tmp_path, monkeypatch):
    given = _answers(monkeypatch, "flag: none\n")
    _main, worker = _tree(tmp_path)
    chat = _worker_chat(tmp_path)
    assert not observer.observe(types.SimpleNamespace(name="a", up=None), "o", chat, {})
    chat.cfg = type(chat.cfg)(**{**chat.cfg.__dict__, "session_file": Path("/dev/null")})
    assert not observer.observe(worker, "o", chat, {})
    assert given == []


def test_the_stock_prompt_is_the_side_check():
    text = snippets.render("observer")
    assert text.startswith("<js-reminder>Side check: audit your own work in this session.")
    assert "only jev runs" in text


@pytest.mark.parametrize("report, wakes", [(FLAGGED, True), ("flag: none\n", False)], ids=["flag", "none"])
def test_a_prompt_run_waits_for_its_observers_and_only_a_flag_is_a_turn(tmp_path, monkeypatch, report, wakes):
    turns = []

    async def turn(cfg, system, messages, telemetry, **kwargs):
        if system == "WORKER SYSTEM":
            messages.append({"role": "assistant", "content": report})
        else:
            turns.append([dict(m) for m in messages])

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    ctx = ToolContext(cwd=tmp_path)
    main = board.open_main(ctx)
    worker = board.join(main, "t1.1")
    worker_chat = _worker_chat(tmp_path)
    cfg = offline_config(tmp_path)
    chat = Conversation(cfg, "sys", context=ctx, messages=[])
    observer.observe(worker, ctx.task_owner, worker_chat, {})
    prepared = types.SimpleNamespace(cfg=cfg, inputs=types.SimpleNamespace(save=False))
    prompt_run._background_turns(prepared, chat, None, None, False, {})
    assert not observer.pending(ctx.task_owner)
    assert len(turns) == (1 if wakes else 0)
    if wakes:
        assert "flag: I said I ran the test suite" in turns[0][-1]["content"]


def test_a_subagent_waits_for_the_observers_of_the_workers_it_started(tmp_path, monkeypatch):
    release = threading.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        await asyncio.to_thread(release.wait, 10)
        messages.append({"role": "assistant", "content": "flag: none"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    _main, worker = _tree(tmp_path)
    observer.observe(worker, "parent-owner", _worker_chat(tmp_path), {})
    assert subagents._waited_on("parent-owner")
    release.set()
    observer.wait("parent-owner")
    assert not subagents._waited_on("parent-owner")


# -- a real worker, end to end ---------------------------------------------------

def _stream(text: str) -> bytes:
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "content": [],
            "stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                           "usage": {"output_tokens": 5}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


class _Replay(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        self.server.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        body = self.server.replies.pop(0)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def repl_loop():
    """A loop on a thread of its own with a supervisor on it, as the REPL has."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    supervisor.set_current(supervisor.Supervisor(loop))
    try:
        yield loop
    finally:
        supervisor.set_current(None)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)


def test_a_coder_that_ends_is_observed_by_its_own_request_with_the_prompt_appended(
        tmp_path, monkeypatch, repl_loop, home_model_catalog):
    from test_task_background import _agent, _job

    from js.config import from_env

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Replay)
    server.replies = [_stream("I ran the tests; they pass."), _stream(FLAGGED), _stream("Noted.")]
    server.requests = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for key, value in {"HOME": str(tmp_path), "JS_PROVIDER": "anthropic", "JS_MODEL": "claude-sonnet-5-5",
                           "JS_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
                           "JS_API_KEY": "fixture", "JS_MODEL_CATALOG_AUTO_REFRESH": "off"}.items():
            monkeypatch.setenv(key, value)
        monkeypatch.chdir(tmp_path)
        _agent(tmp_path)
        _agent(tmp_path, "reader")
        main = ToolContext(cwd=tmp_path)
        main.config = from_env()
        main.delivers_task_results = True

        def run(agent: str):
            started = asyncio.run_coroutine_threadsafe(
                subagents.task_async(tasks=["fix it"], agent_id=agent, context=main), repl_loop).result(timeout=20)
            job = _job(started.split("HANDLE ")[1].split()[0], main)
            assert job.future.result(timeout=20).startswith("I ran the tests; they pass.")
            return job.workers[0]

        server.replies.insert(0, _stream("I ran the tests; they pass."))
        reader = run("reader")
        assert not observer.pending(main.task_owner)
        worker = run("coder")
        before = _digest(worker.session_file.parent)
        observer.wait(main.task_owner)
    finally:
        server.shutdown()
    *_, asked, audited = server.requests
    # Append-only: the worker's last request is the start of the observer's, byte for byte.
    assert audited["system"] == asked["system"] and audited["tools"] == asked["tools"]
    assert audited["model"] == asked["model"]
    assert audited["messages"][:len(asked["messages"])] == asked["messages"]
    assert "Side check" in json.dumps(audited["messages"][len(asked["messages"]):])
    assert _digest(worker.session_file.parent) == before
    report = worker.session_file.parent / "observer-claude-sonnet-5-5.txt"
    assert report.read_text().startswith(FLAGGED)
    assert "1 model call(s); the first sent 10 prompt tokens: 0 read from the cache, 0 written to it" \
        in report.read_text()
    assert not (reader.session_file.parent / "observer-claude-sonnet-5-5.txt").exists()
    assert board.wake_due(main.seat)
    note = board.notes(main.seat)[0]
    assert f"observer {worker.handle} -> you" in note and f"report: {report}" in note
