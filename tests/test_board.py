"""The agent board (js.board): the main agent and each subagent have a seat
on one bus; a worker's board opens with its brief and model, its posts and
questions reach its parent, git and the file watch post for it, and the
owner follows every board in one log and reaches any seat with `js say`."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from js import board, board_cli, board_watch
from js.toolkit import ToolContext


def _tree(tmp_path):
    main = board.open_main(ToolContext(cwd=tmp_path))
    return main, board.join(main, "t1.1")


def _until(check, what: str, timeout: float = 10):
    deadline = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < deadline, what
        time.sleep(0.05)
    return found


def test_a_board_opens_with_the_brief_and_its_posts_reach_the_parent(tmp_path):
    main, worker = _tree(tmp_path)
    board.opening(worker, "the exact brief\nits second line", "cpa/model", "high")
    log = board.log_file().read_text()
    assert f"{main.room.root.name} t1.1 -> main brief: the exact brief\n    its second line\n" in log
    assert "t1.1 -> main start: runs on cpa/model, effort high" in log
    # The start line rides along with what comes next; alone it wakes no one.
    assert not board.wake_due(main)
    board.post(worker, "found the cause")
    assert board.wake_due(main)
    [note] = board.notes(main)
    assert "runs on cpa/model" in note and "found the cause" in note and "exact brief" not in note
    assert board.notes(main) == []


def test_a_question_waits_for_its_answer_without_a_model_call(tmp_path):
    main, worker = _tree(tmp_path)

    async def scene():
        asking = asyncio.ensure_future(board.ask(worker, "postgres or sqlite?"))
        await asyncio.sleep(0.5)
        assert not asking.done()
        [note] = board.notes(main)
        assert "postgres or sqlite?" in note and 'task action="send"' in note
        main.room.send(main.name, worker.name, "postgres")
        return await asyncio.wait_for(asking, 5)

    [answer] = asyncio.run(scene())
    assert answer.body == "postgres" and answer.sender == "main"


def test_a_question_to_a_parent_that_ended_comes_back_unanswered(tmp_path):
    main, worker = _tree(tmp_path)
    middle = board.join(main, "t1.2")
    below = board.join(middle, "t2.1")
    board.leave(middle)
    assert asyncio.run(asyncio.wait_for(board.ask(below, "anyone?"), 5)) is None


def test_the_owners_own_launch_reports_to_the_owner_not_the_main_agent(tmp_path):
    main, _worker = _tree(tmp_path)
    launched = board.join(board.OwnerSeat(main.room), "t2.1")
    board.post(launched, "hello owner")
    assert board.notes(main) == []
    assert "t2.1 -> owner post: hello owner" in board.log_file().read_text()


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, env=env).stdout


def test_git_posts_a_workers_commits_and_pushes_from_any_command(tmp_path):
    main, worker = _tree(tmp_path)
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "remote", "add", "origin", str(remote))
    env = {**os.environ, **board.git_env(worker)}
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt", env=env)
    _git(repo, "commit", "-q", "-m", "first change", env=env)
    _git(repo, "push", "-q", "--no-verify", "origin", "main", env=env)
    # git run from a program the worker started gets the same hooks.
    subprocess.run([sys.executable, "-c", "import subprocess; subprocess.run(['git', '-c', 'user.name=t', '-c', "
                    "'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'from python'], check=True)"],
                   cwd=repo, env=env, check=True)
    said = "\n".join(m.body for m in main.inbox.drain())
    assert '"first change" on main in' in said and "committed" in said
    assert "pushed" in said and "to origin/main" in said
    assert '"from python"' in said
    # The owner's own git, without the worker's environment, posts nothing.
    _git(repo, "commit", "-q", "--allow-empty", "-m", "owner's")
    assert main.inbox.drain() == []


def test_a_change_outside_a_workers_folder_is_posted_shell_edits_included(tmp_path):
    main, worker = _tree(tmp_path)
    own, outside = tmp_path / "own", tmp_path / "outside"
    own.mkdir()
    (outside / "deep").mkdir(parents=True)
    (outside / "deep" / "agent.yaml").write_text("model: a\n")
    (outside / "notes.md").write_text("old\n")
    (outside / "gone.txt").write_text("old\n")
    (outside / "read-only.txt").write_text("old\n")
    os.utime(outside / "read-only.txt", (1, 1))
    context = ToolContext(cwd=own)
    context.seat = worker
    board_watch.watch(worker, context)
    env = {**os.environ, **board.tool_env(worker)}
    assert "LD_PRELOAD" in env, "the shim was built"
    scratch = Path(tempfile.mkdtemp(dir="/tmp")) / "scratch"
    # Not the worker's programs: the owner's own edit is no one's business here.
    (outside / "notes.md").write_text("the owner's\n")
    try:
        script = (f"sed -i s/a/b/ {outside / 'deep' / 'agent.yaml'}; echo hi > {outside / 'notes.md'}; "
                  f"rm {outside / 'gone.txt'}; mkdir -p {outside / 'new' / 'inner'}; echo x > {outside / 'new' / 'f'}; "
                  f"echo mine > {own / 'mine.txt'}; echo scratch > {scratch}; "
                  f"exec 3<>{outside / 'read-only.txt'}; "
                  f"python3 -c \"open({str(outside / 'made.txt')!r}, 'w').write('x')\"")
        subprocess.run(["bash", "-c", script], env=env, check=True)
        [msg] = _until(lambda: main.inbox.drain(), "a changed line")
    finally:
        board_watch.unwatch(worker)
        shutil.rmtree(scratch.parent, ignore_errors=True)
    assert msg.kind == board.CHANGED and msg.sender == "t1.1"
    lines = msg.body.splitlines()
    assert lines[0].startswith("5 changes outside its folder, first: ")
    assert sorted(lines[1:]) == sorted([
        "wrote ~/outside/deep/agent.yaml", "wrote ~/outside/notes.md", "removed ~/outside/gone.txt",
        "made ~/outside/new/", "wrote ~/outside/made.txt"])


def test_a_workers_file_tool_change_outside_its_folder_is_posted(tmp_path):
    main, worker = _tree(tmp_path)
    context = ToolContext(cwd=tmp_path / "own")
    context.seat = worker
    board_watch.watch(worker, context)
    try:
        target = tmp_path / "elsewhere.txt"
        context.snapshot(target)
        target.write_text("written by a file tool\n")
        [msg] = _until(lambda: main.inbox.drain(), "a changed line")
    finally:
        board_watch.unwatch(worker)
    assert msg.body == "outside its folder: wrote ~/elsewhere.txt"


def test_js_say_reaches_the_main_agent_or_a_worker_of_the_newest_run(tmp_path, capsys):
    main, worker = _tree(tmp_path)
    assert board_cli.say_main(["add", "a", "test"]) == 0
    assert board_cli.say_main(["t1.1", "stop", "after", "this"]) == 0
    assert board_cli.say_main(["t9.9", "hello"]) == 1
    [to_main] = main.inbox.drain()
    [to_worker] = worker.inbox.drain()
    assert (to_main.sender, to_main.body) == ("owner", "add a test")
    assert to_worker.body == "stop after this"
    assert "t9.9 is not on the board" in capsys.readouterr().err


def test_js_board_prints_one_board_or_all_of_them(tmp_path):
    main, worker = _tree(tmp_path)
    other = board.join(main, "t1.2")
    board.post(worker, "from one")
    board.post(other, "from two\nand more")
    out = io.StringIO()
    board_cli.follow(board.log_file(), "t1.2", 40, False, out)
    assert "from two\n    and more" in out.getvalue() and "from one" not in out.getvalue()
    out = io.StringIO()
    board_cli.follow(board.log_file(), main.room.root.name[:6], 40, False, out)
    assert "from one" in out.getvalue() and "from two" in out.getvalue()



def test_a_tool_a_worker_loads_that_it_did_not_start_with_is_posted_once(tmp_path):
    main, worker = _tree(tmp_path)
    messages: list[dict] = []
    pickups = board.Pickups(worker, messages, "tool_discovery")

    def loads(call_id: str, load: str, result: str) -> None:
        messages.append({"role": "assistant", "tool_calls": [
            {"id": call_id, "function": {"name": "tool_discovery", "arguments": f'{{"load": "{load}"}}'}}]})
        messages.append({"role": "tool", "tool_call_id": call_id, "content": result})

    loads("a", "native:browser_probe", "loaded")
    loads("b", "native:nope", "ERROR: no such tool")
    pickups()
    loads("c", "native:browser_probe", "loaded")
    pickups()
    [msg] = main.inbox.drain()
    assert (msg.kind, msg.body) == ("tool", "picked up native:browser_probe, which it did not start with")


def test_a_swarm_agents_subagents_sit_on_the_swarms_bus_under_its_name(tmp_path):
    from js import swarm

    kivu = swarm.Agent(tmp_path / "bus" / "kivu")
    kivu.prefix = "kivu."
    board.log_file().parent.mkdir(parents=True, exist_ok=True)
    kivu.room.set_echo(board.log_file())
    worker = board.join(kivu, "t1.1")
    assert (worker.name, worker.up) == ("kivu.t1.1", "kivu")
    below = board.join(worker, "t2.1")
    assert below.name == "kivu.t2.1"
    board.post(worker, "on the swarm's bus")
    assert [m.body for m in kivu.inbox.drain()] == ["on the swarm's bus"]
    assert "bus kivu.t1.1 -> kivu post: on the swarm's bus" in board.log_file().read_text()
