"""The agent board (js.board): the main agent and each subagent have a seat
on one bus; a worker's board opens with its brief and model, its posts and
questions reach its parent, git and the file watch post for it, and the
owner follows every board in one log and reaches any seat with `js say`."""

from __future__ import annotations

import asyncio
import gc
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


def _tree(tmp_path, *, live: bool = False):
    main = board.open_main(ToolContext(cwd=tmp_path))
    return main, board.join(main, "t1.1", live=live)


def _logged(main, worker, kind: str | None = None):
    """What ``worker`` posted, delivered or not: its board as the room's log has it."""
    from js import swarm

    msgs = [swarm.Msg.loads(line) for line in main.room.log.read_text().splitlines()]
    return [m for m in msgs if m.sender == worker.name and (kind is None or m.kind == kind)]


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
    # The brief and the start line are for the board alone: they wake no one
    # and never reach the parent's context.
    assert not board.wake_due(main)
    board.post(worker, "found the cause")
    assert board.wake_due(main)
    [note] = board.notes(main)
    assert "found the cause" in note and "runs on cpa/model" not in note and "exact brief" not in note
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
    main, worker = _tree(tmp_path, live=True)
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
    said = "\n".join(m.body for m in _logged(main, worker, board.GIT))
    assert '"first change" on main in' in said and "committed" in said
    assert "pushed" in said and "to origin/main" in said
    assert '"from python"' in said
    # Only the push is handed to the parent; the commits are for the board alone.
    [push] = main.inbox.drain()
    assert push.body.startswith("pushed ") and "to origin/main" in push.body
    # The owner's own git, without the worker's environment, posts nothing.
    _git(repo, "commit", "-q", "--allow-empty", "-m", "owner's")
    assert main.inbox.drain() == []
    assert "owner's" not in "\n".join(m.body for m in _logged(main, worker))


def test_a_change_outside_a_workers_folder_is_posted_shell_edits_included(tmp_path):
    main, worker = _tree(tmp_path, live=True)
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
    assert lines[0].startswith("4 changes outside its folder, first: ")
    assert sorted(lines[1:]) == sorted([
        "wrote ~/outside/deep/agent.yaml", "wrote ~/outside/notes.md", "removed ~/outside/gone.txt",
        "wrote ~/outside/made.txt"])
    # What it made and what it wrote in its own folder are for the board alone.
    [mine] = [m for m in _logged(main, worker, board.CHANGED) if m.seq != msg.seq]
    assert sorted(mine.body.splitlines()[1:]) == ["made ~/outside/new/", "wrote ~/own/mine.txt"]
    assert main.inbox.drain() == []


def test_a_burst_of_20000_writes_posts_only_the_final_changes_quickly(tmp_path):
    main, worker = _tree(tmp_path, live=True)
    own = tmp_path / "own"
    own.mkdir()
    (own / "mine").touch()
    (tmp_path / "outside").touch()
    watched = board_watch._Watched(worker, [own])
    lines = [f"remove\t{tmp_path}/outside\n"]
    for i in range(5000):
        repeated = "target/cache" if i % 10 else "mine"
        lines.extend([f"write\t{own}/target/{i}\n", f"write\t/tmp/build/{i}\n",
                      f"write\t{own}/{repeated}\n", f"write\t{tmp_path}/outside\n"])
    board_watch.log_of(worker).write_text("".join(lines))

    start = time.monotonic()
    # This thread's CPU time: threads other tests left running in this
    # process, and other processes on a loaded box, do not count. Nor does a
    # garbage collection of what earlier tests in this process left behind.
    gc.collect()
    gc.disable()
    try:
        cpu = time.thread_time()
        assert board_watch._take(watched, start)
        board_watch.post_changes(watched)
        elapsed = time.thread_time() - cpu
    finally:
        gc.enable()
    assert [msg.body for msg in _logged(main, worker, board.CHANGED)] == [
        "outside its folder: wrote ~/outside", "in its own places: wrote ~/own/mine"]
    assert elapsed < 0.2


def test_a_workers_file_tool_change_outside_its_folder_is_posted(tmp_path):
    main, worker = _tree(tmp_path, live=True)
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


def test_a_normal_workers_outside_changes_and_pushes_stay_on_the_board(tmp_path):
    main, worker = _tree(tmp_path)
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "remote", "add", "origin", str(remote))
    env = {**os.environ, **board.git_env(worker)}
    _git(repo, "commit", "-q", "--allow-empty", "-m", "first", env=env)
    _git(repo, "push", "-q", "--no-verify", "origin", "main", env=env)
    context = ToolContext(cwd=tmp_path / "own")
    context.seat = worker
    board_watch.watch(worker, context)
    try:
        target = tmp_path / "elsewhere.txt"
        context.snapshot(target)
        target.write_text("written by a file tool\n")
        _until(lambda: _logged(main, worker, board.CHANGED), "a changed line on the board")
    finally:
        board_watch.unwatch(worker)
    # Nothing of it reaches the parent on its own; the result's digest names it.
    assert main.inbox.drain() == []
    assert any(m.body.startswith("pushed ") for m in _logged(main, worker, board.GIT))
    said = board.digest(worker)
    assert "wrote ~/elsewhere.txt" in said and "pushed " in said
    # Its own posts are still handed over.
    board.post(worker, "found the bug")
    assert [m.body for m in main.inbox.drain()] == ["found the bug"]


def _worker_runs(worker, context, script: str) -> None:
    """``script`` as ``worker``'s shell command, from watch to the end of its run."""
    board_watch.watch(worker, context)
    try:
        env = {**os.environ, **board.tool_env(worker)}
        assert "LD_PRELOAD" in env, "the shim was built"
        subprocess.run(["bash", "-c", script], cwd=context.cwd, env=env, check=True, capture_output=True)
    finally:
        board_watch.unwatch(worker)


def _chat_context(cwd: Path, session: Path, seat) -> ToolContext:
    from types import SimpleNamespace

    context = ToolContext(cwd=cwd)
    context.config = SimpleNamespace(session_file=str(session), agent_id="subagents/coder")
    context.seat = seat
    return context


def test_a_resumed_worker_keeps_the_folder_its_earlier_run_made(tmp_path):
    main, worker = _tree(tmp_path, live=True)
    session = tmp_path / "chat" / "session.jsonl"
    session.parent.mkdir()
    (tmp_path / "foreign.txt").write_text("the owner's\n")
    # Its first run, working from the home directory, makes a folder of its own.
    _worker_runs(worker, _chat_context(tmp_path, session, worker), "mkdir ~/proj && echo one > ~/proj/a.txt")
    main.inbox.drain()
    # The resumed chat is another run, on a seat of its own: its writes in that
    # folder, build output included, are still its own; the owner's file is not.
    again = board.join(main, "t2.1", live=True)
    _worker_runs(again, _chat_context(tmp_path, session, again),
                 "echo two > ~/proj/b.txt && mkdir -p ~/proj/pkg.egg-info/sub && echo x > ~/proj/pkg.egg-info/PKG-INFO"
                 " && echo mine > ~/foreign.txt")
    [msg] = main.inbox.drain()
    assert msg.body == "outside its folder: wrote ~/foreign.txt"
    [mine] = [m for m in _logged(main, again, board.CHANGED) if m.seq != msg.seq]
    assert sorted(mine.body.splitlines()[1:]) == ["made ~/proj/pkg.egg-info/", "wrote ~/proj/b.txt"]


def test_a_workers_git_repository_and_the_worktrees_it_adds_are_its_own(tmp_path):
    main, worker = _tree(tmp_path, live=True)
    session = tmp_path / "chat" / "session.jsonl"
    session.parent.mkdir()
    repo, other = tmp_path / "repo", tmp_path / "other"
    for each in (repo, other):
        _git(tmp_path, "init", "-q", "-b", "main", str(each))
        (each / "README").write_text("a\n")
        _git(each, "add", "README")
        _git(each, "commit", "-q", "-m", "first")
    (repo / "sub").mkdir()
    # A worktree into a folder that was there already: git makes no directory for it.
    (tmp_path / "wt").mkdir()
    context = _chat_context(repo / "sub", session, worker)
    _worker_runs(worker, context, "mkdir -p ../pkg.egg-info && echo x > ../pkg.egg-info/PKG-INFO && echo b >> ../README"
                                  " && git -c user.name=t -c user.email=t@t worktree add -q -b wt ~/wt"
                                  " && mkdir ~/wt/results && echo r > ~/wt/results/r.txt && echo c > ~/wt/README"
                                  " && echo d > ~/other/README")
    [msg] = main.inbox.drain()
    assert msg.body == "outside its folder: wrote ~/other/README"
    assert (session.parent / "own-folders").read_text() == f"{tmp_path / 'wt'}\n"
    # Adding the worktree made its branch and moved nothing.
    said = [m.body for m in _logged(main, worker, board.GIT)]
    assert len(said) == 1 and said[0].startswith("made branch wt at ")
    # A later run of the chat, from the home directory, still has the worktree.
    again = board.join(main, "t2.1", live=True)
    _worker_runs(again, _chat_context(tmp_path, session, again), "echo e > ~/wt/README && echo f > ~/repo/README")
    [msg] = main.inbox.drain()
    assert msg.body == "outside its folder: wrote ~/repo/README"


def test_a_folder_a_worker_makes_in_js_configuration_stays_the_owners(tmp_path):
    from js import paths

    main, worker = _tree(tmp_path, live=True)
    agents = paths.home() / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    _worker_runs(worker, _chat_context(tmp_path, tmp_path / "chat" / "session.jsonl", worker),
                 f"mkdir {agents / 'new'} && echo x > {agents / 'new' / 'agent.yaml'}")
    [msg] = main.inbox.drain()
    assert msg.body == f"outside its folder: made {str(agents / 'new').replace(str(tmp_path), '~')}/"


def test_a_workers_result_carries_a_digest_of_its_board(tmp_path):
    main, worker = _tree(tmp_path)
    board.opening(worker, "the brief", "cpa/model", "high")
    board.post(worker, 'committed 1234abcd "fix" on wt in ~/wt', board.GIT, deliver=False)
    board.post(worker, "3 changes in its own places, first: wrote ~/wt/a\nwrote ~/wt/a\nwrote ~/wt/b\nmade ~/wt/c/",
               board.CHANGED, deliver=False)
    board.post(worker, "outside its folder: wrote ~/.bashrc", board.CHANGED)
    lines = [f"wrote ~/x{n}" for n in range(8)]
    board.post(worker, "\n".join([f"10 changes outside its folder, first: {lines[0]}", *lines, "and 2 more"]),
               board.CHANGED)
    board.post(worker, "picked up native:browser_probe, which it did not start with", board.TOOL, deliver=False)
    board.post(board.join(main, "t1.2"), "outside its folder: wrote ~/not-this-one", board.CHANGED)
    assert board.digest(worker) == "\n".join([
        "t1.1's board: ran on cpa/model, effort high.",
        "git:",
        '  committed 1234abcd "fix" on wt in ~/wt',
        "changed outside its folder:",
        "  wrote ~/.bashrc", *[f"  {line}" for line in lines[:5]], "  and 5 more",
        "picked up: native:browser_probe"])
    assert board.digest(board.join(main, "t9.9")) == ""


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
    # For the board alone, once.
    assert main.inbox.drain() == []
    [msg] = _logged(main, worker)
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
