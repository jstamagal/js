"""Resume picks its model and tells the model what changed.

An explicit -m beats the stamp; a stamp whose provider has no login falls back
to the configured model with one line; a model switch puts one note on the
next request; a resumed session whose last turn was cut off gets one note."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from repl_driver import stub_screen, turn_stub

from js import (
    cli,
    context_window,
    conversation,
    memory as M,
    model_metadata,
    routing,
    run_assembly,
    runtime,
    session_store,
    snippets,
)
from js.config import from_env
from js.memory import load_replay_messages
from js.session_catalog import first_metadata, last_stamp


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(model_metadata, "accepts_image_input", lambda *a, **k: False)
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 4096)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)


class Turns:
    """Stands in for a turn: records the model and the user message
    each turn ran with, and answers."""

    def __init__(self):
        self.models: list[str] = []
        self.users: list = []

    def __call__(self, cfg, system, messages, *a, **k):
        self.models.append(cfg.model)
        self.users.append(messages[-1]["content"])
        messages.append({"role": "assistant", "content": f"on {cfg.model}"})


def _prompt(monkeypatch, argv) -> Turns:
    turns = Turns()
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(turns))
    assert cli.main(argv) == 0
    return turns


def _repl(monkeypatch, argv, lines) -> Turns:
    turns = Turns()
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    stub_screen(monkeypatch, lines, wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(turns))
    assert cli.main([*argv]) == 0
    return turns


def _session(name: str, messages: list[dict], stamp: dict | None = None) -> Path:
    path = session_store.folder_for(Path.cwd()) / name / "session.jsonl"
    for message in messages:
        M.append_message(path, message, stamp=stamp)
    return path


def _switch_note(previous: str, current: str) -> str:
    provider = from_env().provider_id
    return snippets.render("model-changed", PREVIOUS=conversation.stamp_label(previous, provider),
                                           CURRENT=conversation.stamp_label(current, provider))


def _with_note(text: str, note: str) -> list[str]:
    """The words of a user message that carries ``text`` and ``note``,
    whichever comes first and whatever space stands between them."""
    return sorted([*text.split(), *note.split()])


def _words(contents: list) -> list[list[str]]:
    return [sorted(content.split()) for content in contents]


# --- -m beats the stamp ----------------------------------------------------------


@pytest.mark.parametrize("mode", ["-p", "repl"])
def test_an_explicit_model_beats_the_stamp_on_resume(monkeypatch, mode):
    _prompt(monkeypatch, ["--session", "s", "--model", "model-x", "-p", "one"])

    if mode == "-p":
        turns = _prompt(monkeypatch, ["--session", "s", "--model", "model-z", "-p", "two"])
    else:
        turns = _repl(monkeypatch, ["--session", "s", "--model", "model-z"], ["two"])

    assert turns.models == ["model-z"]


# --- a stamp without a login ----------------------------------------------------------


def _stamped_elsewhere() -> Path:
    return _session("elsewhere", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
                    stamp=M.stamp_for("gpt-elsewhere", "openai", None))


def test_a_prompt_resume_whose_stamp_has_no_login_runs_on_the_configured_model(monkeypatch, capsys):
    _stamped_elsewhere()
    configured = from_env().model

    turns = _prompt(monkeypatch, ["--session", "elsewhere", "-p", "again"])

    assert turns.models == [configured]
    told = capsys.readouterr().err
    assert told.count("openai/gpt-elsewhere") == 1 and configured in told


def test_a_repl_resume_whose_stamp_has_no_login_runs_on_the_configured_model(monkeypatch, capsys):
    _stamped_elsewhere()
    configured = from_env().model

    turns = _repl(monkeypatch, ["--session", "elsewhere"], ["again"])

    assert turns.models == [configured]
    out = capsys.readouterr()
    told = out.out + out.err
    assert told.count("openai/gpt-elsewhere") == 1 and configured in told


def test_a_stamp_on_a_logged_in_provider_is_resumed(monkeypatch):
    path = _stamped_elsewhere()
    monkeypatch.setattr(routing, "_saved_login", lambda provider: object() if provider == "openai" else None)

    assert run_assembly.unreachable_stamp(last_stamp(path), from_env()) is None


# --- the model-switch note ------------------------------------------------------------


def test_a_repl_model_switch_puts_one_note_on_the_next_request(monkeypatch):
    turns = _repl(monkeypatch, ["--model", "model-x"], ["one", "/model model-y", "two", "three"])

    assert turns.models == ["model-x", "model-y", "model-y"]
    assert _words(turns.users) == [["one"], _with_note("two", _switch_note('model-x', 'model-y')), ["three"]]


def test_a_repl_switch_back_before_the_next_request_adds_no_note(monkeypatch):
    turns = _repl(monkeypatch, ["--model", "model-x"], ["one", "/model model-y", "/model model-x", "two"])

    assert turns.users == ["one", "two"]


def test_an_async_repl_model_switch_puts_one_note_on_the_next_request(monkeypatch):
    import asyncio

    from repl_driver import run_async

    from js import supervisor

    users: list = []
    first_turn_started = asyncio.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        first_turn_started.set()
        users.append(messages[-1]["content"])
        messages.append({"role": "assistant", "content": f"on {cfg.model}"})

    async def script(on_line):
        await on_line("one")
        # A queued line takes the live model when its turn starts, so /model
        # waits until the first turn has ended.
        await first_turn_started.wait()
        for job in supervisor.get_current().jobs("turn"):
            await job.task
        await on_line("/model model-y")
        await on_line("two")
        await on_line("three")

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), script, model="model-x")

    assert _words(users) == [["one"], _with_note("two", _switch_note('model-x', 'model-y')), ["three"]]


def test_a_prompt_run_on_another_model_carries_the_note_once(monkeypatch):
    _prompt(monkeypatch, ["--session", "s", "--model", "model-x", "-p", "one"])

    switched = _prompt(monkeypatch, ["--session", "s", "--model", "model-y", "-p", "two"])
    stayed = _prompt(monkeypatch, ["--session", "s", "-p", "three"])

    assert _words(switched.users) == [_with_note("two", _switch_note('model-x', 'model-y'))]
    assert stayed.models == ["model-y"]
    assert stayed.users == ["three"]


# --- the cut-off note ------------------------------------------------------------------


CUT_OFF_ENDINGS = {
    "unanswered prompt": [{"role": "user", "content": "q"}],
    "tool result": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "x"},
    ],
    "dangling calls": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
    ],
    "incomplete answer": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "partial", "incomplete_reason": "cancelled"},
    ],
}


@pytest.mark.parametrize("ending", sorted(CUT_OFF_ENDINGS))
def test_a_turn_that_ended_without_a_finished_reply_is_cut_off(ending):
    assert M.turn_cut_off(CUT_OFF_ENDINGS[ending])


@pytest.mark.parametrize("messages", [
    [],
    [{"role": "user", "content": "q"}, {"role": "assistant", "content": "done"}],
    [{"role": "user", "content": "q"}, {"role": "assistant", "content": "done"},
     {"role": "user", "content": snippets.render('prompt-changed')}],
    [{"role": "user", "content": "<compaction-summary>\nall of it\n</compaction-summary>"}],
])
def test_a_finished_turn_is_not_cut_off(messages):
    assert not M.turn_cut_off(messages)


def test_a_prompt_resume_after_a_cut_off_turn_carries_the_note_once(monkeypatch):
    _session("cut", CUT_OFF_ENDINGS["incomplete answer"])

    first = _prompt(monkeypatch, ["--session", "cut", "-p", "go on"])
    second = _prompt(monkeypatch, ["--session", "cut", "-p", "and then"])

    assert _words(first.users) == [_with_note("go on", snippets.render('turn-cut-off'))]
    assert second.users == ["and then"]


def test_a_repl_resume_after_a_cut_off_turn_carries_the_note_once(monkeypatch):
    path = _session("cut", CUT_OFF_ENDINGS["tool result"])

    turns = _repl(monkeypatch, ["--session", "cut"], ["go on", "and then"])

    noted = _with_note("go on", snippets.render('turn-cut-off'))
    assert _words(turns.users) == [noted, ["and", "then"]]
    assert _words([load_replay_messages(path)[3]["content"]]) == [noted]


def test_a_resume_after_a_finished_turn_carries_no_note(monkeypatch):
    _session("done", [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}])

    turns = _repl(monkeypatch, ["--session", "done"], ["next"])

    assert turns.users == ["next"]


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
def test_a_repl_cut_off_note_survives_a_first_turn_that_was_discarded(monkeypatch, failure):
    path = _session("cut", CUT_OFF_ENDINGS["tool result"])
    users: list = []

    def turn(cfg, system, messages, *a, **k):
        users.append(messages[-1]["content"])
        if len(users) == 1:
            raise failure("stopped before any progress")
        messages.append({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    stub_screen(monkeypatch, ["go on", "again", "more"], wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(turn))
    assert cli.main(["--session", "cut"]) == 0

    noted = _with_note("again", snippets.render('turn-cut-off'))
    assert _words(users[1:]) == [noted, ["more"]]
    assert noted in _words([m["content"] for m in load_replay_messages(path)])


# --- the stamp the model-switch note compares with ------------------------------------


def _reply(text: str) -> dict:
    return {"role": "assistant", "content": text}


def test_the_reply_stamp_is_the_newest_stamped_reply(tmp_path):
    path = tmp_path / "s.jsonl"
    M.append_message(path, {"role": "user", "content": "q"})
    M.append_message(path, _reply("a"), stamp=M.stamp_for("x", "p", None))
    M.append_message(path, {"role": "user", "content": "q2"})
    # A reply larger than one read block still parses whole.
    M.append_message(path, _reply("b" * 200_000), stamp=M.stamp_for("y", "p", None))
    M.append_message(path, _reply("unstamped"))
    M.append_mark(path, "turn_interrupted")

    assert M.last_reply_stamp(path)["model"] == "y"


def test_a_rolled_back_reply_does_not_decide_the_stamp(tmp_path):
    path = tmp_path / "s.jsonl"
    kept = [{"role": "user", "content": "q"}, _reply("a")]
    M.append_message(path, kept[0])
    M.append_message(path, kept[1], stamp=M.stamp_for("x", "p", None))
    M.append_message(path, {"role": "user", "content": "q2"})
    M.append_message(path, _reply("b"), stamp=M.stamp_for("y", "p", None))

    M.persist_messages(path, kept)

    assert M.last_reply_stamp(path)["model"] == "x"


def test_a_reset_session_has_no_reply_stamp(tmp_path):
    path = tmp_path / "s.jsonl"
    M.append_message(path, _reply("a"), stamp=M.stamp_for("x", "p", None))
    M.append_mark(path, "session_reset")

    assert M.last_reply_stamp(path) is None
    assert M.last_reply_stamp(tmp_path / "missing.jsonl") is None


def test_an_async_repl_note_survives_a_turn_that_was_discarded(monkeypatch, tmp_path):
    import asyncio

    from repl_driver import run_async

    from js import supervisor

    target = tmp_path / "work" / "sub"
    target.mkdir()
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", runtime.T.STOCK_CONTEXT.cwd)
    users: list = []
    first_turn_started = asyncio.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        first_turn_started.set()
        users.append(messages[-1]["content"])
        if len(users) == 1:
            raise RuntimeError("stopped before any progress")
        messages.append({"role": "assistant", "content": "ok"})

    async def script(on_line):
        await on_line(f"/cd {target}")
        await on_line("one")
        await first_turn_started.wait()
        for job in supervisor.get_current().jobs("turn"):
            await job.task
        await on_line("two")

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), script)

    note = snippets.render('working-directory', PATH=target.resolve())
    assert _words(users) == [_with_note("one", note), _with_note("two", note)]


# --- what every mode does when it opens a session ---------------------------------------


@pytest.mark.parametrize("mode", ["-p", "repl"])
def test_a_changed_agent_prompt_is_told_once_in_the_next_message(monkeypatch, mode):
    """One user message carries the note: a strict-alternation template
    refuses two user messages in a row."""
    path = _session("kept", [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}])
    M.append_system_prompt(path, "THE PROMPT IT BEGAN WITH")
    M.record_prompt_seen(path, "an older prompt")
    run = {"-p": lambda text: _prompt(monkeypatch, ["--session", "kept", "-p", text]),
           "repl": lambda text: _repl(monkeypatch, ["--session", "kept"], [text])}[mode]

    assert _words(run("two").users) == [_with_note("two", snippets.render('prompt-changed'))]
    assert run("three").users == ["three"]
    roles = [message["role"] for message in load_replay_messages(path)]
    assert not any(a == b == "user" for a, b in zip(roles, roles[1:], strict=False))


def test_a_changed_agent_prompt_waits_for_a_repl_that_sent_nothing(monkeypatch):
    path = _session("kept", [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}])
    M.append_system_prompt(path, "THE PROMPT IT BEGAN WITH")
    M.record_prompt_seen(path, "an older prompt")

    assert _repl(monkeypatch, ["--session", "kept"], []).users == []
    sent = _prompt(monkeypatch, ["--session", "kept", "-p", "two"]).users
    assert _words(sent) == [_with_note("two", snippets.render('prompt-changed'))]


@pytest.mark.parametrize("mode", ["-p", "repl"])
def test_a_start_records_the_model_the_run_settled_on(monkeypatch, mode):
    """The agent's own model, not the configured default: a run killed before
    its first reply comes back on it."""
    directory = Path.cwd() / ".js" / "etc" / "agents" / "own"
    directory.mkdir(parents=True)
    (directory / "01-prompt.md").write_text("SYSTEM", encoding="utf-8")
    (directory / "agent.yaml").write_text("model: agent-model\ntools: []\n", encoding="utf-8")

    if mode == "-p":
        _prompt(monkeypatch, ["-a", "own", "--session", "s", "-p", "one"])
    else:
        _repl(monkeypatch, ["-a", "own", "--session", "s"], [])

    path = session_store.folder_for(Path.cwd()) / "s" / "session.jsonl"
    assert first_metadata(path)["model"] == "agent-model"


@pytest.mark.parametrize("mode", ["-p", "repl"])
def test_an_unsaved_run_reads_the_session_and_writes_nothing(monkeypatch, mode):
    path = _session("cut", CUT_OFF_ENDINGS["incomplete answer"], stamp=M.stamp_for("model-x", None, None))
    before = path.read_bytes()

    if mode == "-p":
        turns = _prompt(monkeypatch, ["-n", "--session", "cut", "-p", "go on"])
    else:
        turns = _repl(monkeypatch, ["-n", "--session", "cut"], ["go on"])

    assert turns.models == ["model-x"]
    assert _words(turns.users) == [_with_note("go on", snippets.render('turn-cut-off'))]
    assert path.read_bytes() == before
