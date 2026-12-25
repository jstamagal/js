"""jswarm's watcher (`jswarm -W MODEL`, js.swarm_watcher): one look each time
the swarm goes quiet, a verdict that ends the run or posts the next step,
and one slices.md entry per look. The watcher's model is stubbed."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import re
import signal
import subprocess
from pathlib import Path

import ai
import pytest

from js import paths, routing, swarm, swarm_run, swarm_watcher
from js.model_client import ModelStreamResult, ModelToolCall

JSWARM = Path(__file__).resolve().parent.parent / "tools" / "jswarm"


def _jswarm():
    loader = importlib.machinery.SourceFileLoader("jswarm_tool", str(JSWARM))
    spec = importlib.util.spec_from_loader("jswarm_tool", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _call(name: str, **args) -> ModelStreamResult:
    message = ai.assistant_message("")
    return ModelStreamResult(text="", tool_calls=[ModelToolCall(id="c1", name=name, arguments=json.dumps(args))],
                             reasoning="", usage=None, finish_reason="tool_calls", assistant_message=message)


def _text(text: str) -> ModelStreamResult:
    return ModelStreamResult(text=text, tool_calls=[], reasoning="", usage=None, finish_reason="stop",
                             assistant_message=ai.assistant_message(text))


class Model:
    """The watcher's model: each call answers the next of ``replies`` and
    keeps what it was called with."""

    def __init__(self, monkeypatch, *replies: ModelStreamResult) -> None:
        self.replies = list(replies)
        self.sent: list[list] = []
        self.calls: list[dict] = []
        monkeypatch.setattr(swarm_watcher.model_client, "stream_model", self)

    def __call__(self, **kwargs):
        self.sent.append(kwargs["messages"])
        self.calls.append(kwargs)
        assert {t.name for t in kwargs["tools"]} == {"done", "next", "goal"}
        return self.replies.pop(0)

    def shown(self, call: int) -> str:
        """The digest call number ``call`` was shown."""
        return "".join(part.text for part in self.sent[call][1].parts)

    def system(self, call: int) -> str:
        return "".join(part.text for part in self.sent[call][0].parts)


@pytest.fixture
def run(tmp_path, monkeypatch):
    """A quiet two-agent swarm in a git repository, under jswarm with a watcher."""
    jswarm = _jswarm()
    monkeypatch.setattr(jswarm, "QUIET_S", 0.0)
    work = tmp_path / "work"
    work.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["commit", "-q", "--allow-empty", "-m", "made before the run"]):
        subprocess.run(["git", "-C", str(work), *args], check=True)
    chat = tmp_path / "swarm-run"
    chat.mkdir()
    spec = {"root": str(chat / "bus"), "jail": str(work), "agents": [{"name": "a1"}, {"name": "a2"}],
            "task": "write hello.py", "start_head": swarm_watcher.head(work)}
    (chat / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    args = argparse.Namespace(watcher="stub/model", minutes=None, debug=False)
    s = jswarm.Swarm(args, spec, chat)
    s.watcher_route = routing.ModelRoute("model", "stub", None, None)
    s.watcher_agent = swarm_watcher.agent(s.watcher_route, {}, work)
    s.log = open(chat / "events.jsonl", "a", encoding="utf-8")
    s.began = 0.0
    seats = [swarm.Agent(s.room.root / name) for name in ("a1", "a2")]
    for agent in seats:
        s.event({"type": "agent_start", "agent": agent.name})
    log = s.log
    yield s
    log.close()


def _sleep_all(s, finish: bool = True) -> None:
    """a1 finishes every task left open (``finish``), then every agent ends its
    turn and sleeps with an empty inbox."""
    for cell in s.room.cells():
        if finish and cell.status != "done":
            s.room.take_cell(cell.id, "a1")
            s.room.finish_cell(cell.id, "a1", "did it")
    for name in ("a1", "a2"):
        swarm.Inbox(s.room, name).drain()
        (s.room.root / name / "asleep").write_text("", encoding="utf-8")
        s.event({"type": "text", "agent": name, "delta": f"{name} finished its part"})
        s.event({"type": "sleep", "agent": name})


def _stops(s) -> list[str]:
    return [m.kind for name in ("a1", "a2") for m in swarm.Inbox(s.room, name).drain() if m.kind == "stop"]


def _slices(s) -> str:
    return (s.chat / swarm_watcher.SLICES_FILE).read_text(encoding="utf-8")


def _has_line(shown: str, *facts: str) -> bool:
    """Whether one line of ``shown`` holds every one of ``facts``."""
    return any(all(fact in line for fact in facts) for line in shown.splitlines())


def _watcher_events(s) -> list[dict]:
    s.log.flush()
    events = [json.loads(line) for line in (s.chat / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    return [e for e in events if e["type"] == "watcher"]


def test_the_key_of_a_url_does_not_go_to_a_server_the_settings_beside_it_name():
    seat = _jswarm().seat_model
    url = ("url", "http://m:sk-abcdefgh@one.test/v1")
    model, opts = seat(url, ["limits.x=1"])
    assert (model, opts["BASE_URL"], opts["API_KEY"], opts["limits.x"]) == (None, "http://one.test/v1", "sk-abcdefgh", "1")
    assert "API_KEY" not in seat(url, ["BASE_URL=http://two.test/v1"])[1]


def test_quiet_and_done_ends_the_run(run, monkeypatch):
    model = Model(monkeypatch, _call("done", evidence="hello.py prints hi; test passes"))
    _sleep_all(run)
    run.watch(None)

    assert run.stopped_at is not None
    assert _stops(run) == ["stop", "stop"]
    assert len(model.sent) == 1
    assert "write hello.py" in model.shown(0) and "a1 finished its part" in model.shown(0)
    log = _slices(run)
    assert "done" in log and "hello.py prints hi; test passes" in log
    assert [e["verdict"] for e in _watcher_events(run)] == ["done"]


def test_quiet_and_next_posts_the_prompt_and_the_swarm_runs_another_round(run, monkeypatch):
    model = Model(monkeypatch, _call("next", prompt="Run the test and quote its output."),
                  _call("done", evidence="output quoted"))
    _sleep_all(run)
    run.watch(None)

    assert run.stopped_at is None
    [cell] = run.room.cells()
    assert (cell.by, cell.body) == ("jswarm", "Run the test and quote its output.")
    # The posted task wakes the agents: the swarm is not quiet until they sleep again.
    assert all(swarm.Inbox(run.room, name).pending() for name in ("a1", "a2"))
    run.watch(None)
    assert len(model.sent) == 1

    _sleep_all(run)
    run.watch(None)
    assert run.stopped_at is not None
    assert len(model.sent) == 2
    # The second look is given the log of the first in place of its digest.
    assert "Run the test and quote its output." in model.shown(1)
    assert swarm_watcher.looks_so_far(run.chat / swarm_watcher.SLICES_FILE) == 2
    assert [e["verdict"] for e in _watcher_events(run)] == ["next", "done"]


def test_goal_changes_the_goal_the_next_look_is_shown(run, monkeypatch):
    model = Model(monkeypatch, _call("goal", new_goal="hello.py prints hello", prompt="Make it print hello."),
                  _call("done", evidence="it does"))
    digest, shown = swarm_watcher.digest, []
    # The log names the new goal too: each look's digest is read without it.
    monkeypatch.setattr(swarm_watcher, "digest", lambda **kw: shown.append(digest(**kw | {"slices": ""})) or digest(**kw))
    _sleep_all(run)
    run.watch(None)
    assert "hello.py prints hello" in run.room.cells()[0].body
    assert "hello.py prints hello" not in model.shown(0)

    _sleep_all(run)
    run.watch(None)
    assert len(model.sent) == 2 and "hello.py prints hello" in shown[1]
    assert json.loads((run.chat / "spec.json").read_text())["goal"] == "hello.py prints hello"


def test_no_verdict_gets_one_reminder_then_is_taken_as_done(run, monkeypatch):
    model = Model(monkeypatch, _text("Looks fine to me."), _text("Still fine."))
    _sleep_all(run)
    run.watch(None)

    assert len(model.sent) == 2
    reminder = model.sent[1][-1]
    assert reminder.role == "user" and "".join(p.text for p in reminder.parts) == swarm_watcher.REMINDER
    assert run.stopped_at is not None
    [event] = _watcher_events(run)
    assert (event["verdict"], bool(event["note"])) == ("done", True)


def test_a_verdict_after_the_reminder_counts(run, monkeypatch):
    model = Model(monkeypatch, _text("thinking"), _call("next", prompt="Add the test."))
    _sleep_all(run)
    run.watch(None)

    assert len(model.sent) == 2
    assert run.stopped_at is None and run.room.cells()[0].body == "Add the test."


def test_slices_grow_one_entry_per_look(run, monkeypatch):
    Model(monkeypatch, *[_call("next", prompt=f"step {i}") for i in range(3)], _call("done", evidence="ok"))
    before = ""
    for look, (verdict, text) in enumerate([("next", "step 0"), ("next", "step 1"), ("next", "step 2"),
                                            ("done", "ok")], 1):
        _sleep_all(run)
        run.watch(None)
        log = _slices(run)
        assert swarm_watcher.looks_so_far(run.chat / swarm_watcher.SLICES_FILE) == look
        assert log.startswith(before)
        entry = log[len(before):]
        assert verdict in entry and text in entry and str(look) in re.findall(r"\d+", entry)
        before = log


def test_the_stock_agent_is_sent_as_its_file_reads(run, monkeypatch):
    model = Model(monkeypatch, _call("done", evidence="ok"))
    _sleep_all(run)
    run.watch(None)
    stock = paths.stock_agents_dir() / "util" / "swarm-watcher" / "01-prompt.md"
    assert model.system(0) == stock.read_text(encoding="utf-8")


def test_the_homes_copy_replaces_the_stock_agent(run, monkeypatch):
    own = paths.global_agents_dir() / "util" / "swarm-watcher"
    own.mkdir(parents=True)
    (own / "01-prompt.md").write_text("MY WATCHER, %%CURRENT_SESSION_AGENT%%\n", encoding="utf-8")
    (own / "agent.yaml").write_text("reasoning: high\nmax_tokens: 900\n", encoding="utf-8")
    run.watcher_agent = swarm_watcher.agent(run.watcher_route, {}, Path(run.spec["jail"]))
    model = Model(monkeypatch, _call("done", evidence="ok"))
    _sleep_all(run)
    run.watch(None)
    assert model.system(0) == "MY WATCHER, util/swarm-watcher\n"
    assert (model.calls[0]["reasoning_effort"], model.calls[0]["max_output_tokens"]) == ("high", 900)


def test_a_watcher_in_the_swarms_directory_is_ignored_and_the_homes_wins(run):
    work = Path(run.spec["jail"])
    stock = run.watcher_agent.system

    def write(root: Path, text: str) -> None:
        directory = root / "util" / "swarm-watcher"
        directory.mkdir(parents=True)
        (directory / "01-prompt.md").write_text(text, encoding="utf-8")

    write(work / ".js" / "etc" / "agents", "THE SWARM'S OWN")
    (work / ".isolate").touch()
    assert swarm_watcher.agent(run.watcher_route, {}, work).system == stock
    write(paths.global_agents_dir(), "THE HOME'S")
    assert swarm_watcher.agent(run.watcher_route, {}, work).system == "THE HOME'S\n"


def test_the_swarms_directorys_settings_reach_its_agents_and_not_the_watcher(tmp_path, monkeypatch):
    work = tmp_path / "work"
    (work / ".js").mkdir(parents=True)
    (work / ".isolate").touch()
    (work / ".js" / "settings.json").write_text(json.dumps({
        "BASE_URL": "http://swarm.test/v1", "EFFORT": "high",
        "TOOL_PROFILES": [{"match": "*", "prompt": "slim"}]}), encoding="utf-8")
    paths.home().mkdir(exist_ok=True)
    paths.global_settings_file().write_text(json.dumps({
        "BASE_URL": "http://home.test/v1", "EFFORT": "low"}), encoding="utf-8")
    jswarm, made = _jswarm(), []
    monkeypatch.setattr(jswarm.Swarm, "run", lambda self: made.append(self) or 0)
    monkeypatch.setattr("sys.argv", ["jswarm", "-n", "1", "-W", "judge", "-C", str(work), "-p", "write hello.py"])
    assert jswarm.main() == 0
    [s] = made
    assert (s.watcher_route.base_url, s.watcher_values["EFFORT"]) == ("http://home.test/v1", "low")
    stock = paths.stock_agents_dir() / "util" / "swarm-watcher" / "01-prompt.md"
    assert s.watcher_agent.system == stock.read_text(encoding="utf-8")

    seat = swarm_run._agent_config(swarm_run.AgentSpec(name="a1", opener="", model="m", cwd=str(work)),
                                   save_session=False)
    assert (seat.settings["BASE_URL"], seat.settings["EFFORT"]) == ("http://swarm.test/v1", "high")


def test_a_prompt_file_is_sent_as_it_stands_and_read_again_at_every_look(run, monkeypatch, tmp_path):
    run.watcher_prompt = tmp_path / "given.md"
    run.watcher_prompt.write_text("GIVEN %%CURRENT_SESSION_AGENT%%", encoding="utf-8")
    model = Model(monkeypatch, _call("next", prompt="go on"), _call("done", evidence="ok"))
    _sleep_all(run)
    run.watch(None)
    run.watcher_prompt.write_text("CHANGED", encoding="utf-8")
    _sleep_all(run)
    run.watch(None)
    assert [model.system(0), model.system(1)] == ["GIVEN %%CURRENT_SESSION_AGENT%%", "CHANGED"]


def test_the_digest_shows_the_board_and_the_commits_since_the_start(run, monkeypatch):
    work = Path(run.spec["jail"])
    (work / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "hello.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "add hello"], check=True)
    (work / "stray.txt").write_text("x", encoding="utf-8")
    cell = run.room.post_cell("a1", "write hello.py")
    run.room.take_cell(cell.id, "a1")
    run.room.finish_cell(cell.id, "a1", "hello.py at the top")
    model = Model(monkeypatch, _call("done", evidence="ok"))
    _sleep_all(run)
    run.watch(None)

    shown = model.shown(0)
    assert _has_line(shown, "#1", "done", "a1", "write hello.py") and "hello.py at the top" in shown
    assert "add hello" in shown and "made before the run" not in shown
    assert "?? stray.txt" in shown


def test_a_big_board_is_cut_and_the_git_evidence_is_still_shown(run):
    work = Path(run.spec["jail"])
    (work / "stray.txt").write_text("x", encoding="utf-8")
    for n in range(200):
        cell = run.room.post_cell("a1", f"task {n}: " + "write the part of the program that " * 4)
        run.room.take_cell(cell.id, "a1")
        run.room.finish_cell(cell.id, "a1", "done it " * 30)
    shown = swarm_watcher.digest(look=1, task="t" * 5000, goal="g" * 5000, slices="s" * 9000,
                                 cells=run.room.cells(), claims=run.room.claims(),
                                 finals={f"a{n}": "f" * 900 for n in range(8)}, work=work, since="")
    assert "?? stray.txt" in shown and swarm_watcher.changes(work, "") in shown
    assert len(shown) <= swarm_watcher.DIGEST_MAX + 100
    # The board has its own cap: what the workers said last is shown after it.
    shown = swarm_watcher.digest(look=1, task="t", goal="g", slices="", cells=run.room.cells(),
                                 claims=run.room.claims(), finals={"a1": "my last words"}, work=work, since="")
    assert "task 0: " in shown and "my last words" in shown


def test_a_long_part_is_cut_with_a_marker():
    head = swarm_watcher.cut("x" * 50, 10)
    assert head.startswith("x" * 10) and "x" * 11 not in head and "40" in head
    tail = swarm_watcher.cut("ab" * 25, 10, tail=True)
    assert tail.endswith("ab" * 5) and "ab" * 6 not in tail and "40" in tail


def test_without_a_watcher_a_quiet_swarm_stops_as_before(run, monkeypatch):
    run.args.watcher = None
    model = Model(monkeypatch)
    _sleep_all(run)
    run.watch(None)
    assert run.stopped_at is not None and model.sent == []
    assert not (run.chat / "slices.md").exists()



def test_an_asleep_holder_is_nudged_by_name_then_its_task_is_released(run, monkeypatch):
    model = Model(monkeypatch, _call("done", evidence="ok"))
    cell = run.room.post_cell("a1", "write hello.py")
    run.room.take_cell(cell.id, "a2")
    for _ in range(run.watch.__globals__["NUDGES_MAX"]):
        _sleep_all(run, finish=False)
        run.watch(None)
        to_a2 = swarm.Inbox(run.room, "a2").peek()
        assert [m.kind for m in to_a2] == ["steer"] and "#1" in to_a2[0].body and to_a2[0].to == "a2"
        assert not swarm.Inbox(run.room, "a1").pending()
        assert run.room.cell(cell.id).holder == "a2" and model.sent == []
    _sleep_all(run, finish=False)
    run.watch(None)
    # Still held after the nudges: released, and the watcher sees it open.
    assert run.room.cell(cell.id).status == "open"
    assert _has_line(model.shown(0), "#1", "open", "write hello.py")


def test_the_watcher_sees_how_long_a_taken_task_has_been_held(run, monkeypatch):
    cell = run.room.post_cell("a1", "write hello.py")
    run.room.take_cell(cell.id, "a2")
    claims = json.loads((run.room.root / "claims.json").read_text())
    claims[cell.key]["since"] -= 14 * 60
    (run.room.root / "claims.json").write_text(json.dumps(claims))
    shown = swarm_watcher.digest(look=1, task="t", goal="t", slices="", cells=run.room.cells(),
                                 claims=run.room.claims(), finals={}, work=Path(run.spec["jail"]), since="")
    assert _has_line(shown, "taken", "a2", "14", "write hello.py")


def test_a_sigint_sent_to_jswarm_alone_ends_its_runner(run, monkeypatch):
    def interrupted(_proc):
        monkeypatch.setattr(run, "watch", lambda _proc: None)
        raise KeyboardInterrupt

    started = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda _argv, **options: started(["sleep", "20"], **options))
    monkeypatch.setattr(run, "watch", interrupted)
    assert run.run() == -signal.SIGINT
