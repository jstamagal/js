"""`js bump-deps`: the monthly dependency bump, on a real git checkout and a
bare remote, with fake `uv` and `just` that move a toy lock and pass or fail
as told; and `js schedule bump-deps`, the monthly job that runs it."""

from __future__ import annotations

import datetime as dt
import fcntl
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from js import bump_deps, cli, messages as msgs, paths, schedule_cli

PYPROJECT = """[project]
name = "js"
version = "0.2.7"
dependencies = [
    "rich>=1.0",
    "httpx>=0.29.0",
    # kept as it is: not moved by the lock
    "pyyaml>=6.0",
]

[project.optional-dependencies]
test = ["pytest>=9.0; sys_platform != 'android'"]
"""

OLD = {"rich": "1.0", "httpx": "0.29.0", "pyyaml": "6.0.5", "pytest": "9.0.1"}
NEW = {"rich": "2.0", "httpx": "0.30.1", "pyyaml": "6.0.5", "pytest": "9.0.1"}

FAKE_UV = r"""#!PYTHON
import os, sys, tomllib
from pathlib import Path
state = Path(os.environ["FAKE_STATE"])
with (state / "uv.calls").open("a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")
lock = Path("uv.lock")
def versions(path):
    return {p["name"]: p["version"] for p in tomllib.loads(path.read_text())["package"]}
def write(found):
    lock.write_text("".join(f'[[package]]\nname = "{n}"\nversion = "{v}"\n\n' for n, v in found.items()))
args = sys.argv[1:]
new = versions(state / "new.lock")
if args[:2] == ["lock", "--upgrade"]:
    if os.environ.get("FAKE_LOCK_FAILS"):
        print("error: No solution found: because rich>=2 requires markdown-it-py<3")
        sys.exit(1)
    write(new)
elif args[:2] == ["lock", "--upgrade-package"]:
    found = versions(lock)
    found[args[2]] = new[args[2]]
    write(found)
elif args[:1] == ["run"]:
    broken = os.environ.get("FAKE_BREAKS")
    if broken and "pytest" in args and versions(lock).get(broken) == new.get(broken):
        print("1 failed")
        sys.exit(1)
"""

FAKE_JUST = r"""#!PYTHON
import os, sys, tomllib
from pathlib import Path
state = Path(os.environ["FAKE_STATE"])
with (state / "just.calls").open("a") as log:
    log.write(os.getcwd() + " " + " ".join(sys.argv[1:]) + "\n")
broken = os.environ.get("FAKE_BREAKS")
if sys.argv[1] == "test-all" and broken:
    locked = {p["name"]: p["version"] for p in tomllib.loads(Path("uv.lock").read_text())["package"]}
    new = {p["name"]: p["version"] for p in tomllib.loads((state / "new.lock").read_text())["package"]}
    if locked.get(broken) == new.get(broken):
        print("FAILED tests/test_render.py::test_rich_table - AssertionError: assert 2 == 1")
        print("FAILED tests/test_render.py::test_rich_markup[x] - AttributeError")
        print("=== 2 failed, 98 passed in 3.1s ===")
        print("   FAILED tests/test_render.py::test_rich_table")
        sys.exit(1)
"""


def _lock(found: dict[str, str]) -> str:
    return "".join(f'[[package]]\nname = "{n}"\nversion = "{v}"\n\n' for n, v in found.items())


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A checkout on main pushed to a bare remote, fake uv and just first on
    PATH, and a threads file."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "new.lock").write_text(_lock(NEW))
    fake = tmp_path / "fakebin"
    fake.mkdir()
    for name, body in (("uv", FAKE_UV), ("just", FAKE_JUST)):
        (fake / name).write_text(body.replace("PYTHON", sys.executable, 1))
        (fake / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_STATE", str(state))
    for key, value in (("GIT_AUTHOR_NAME", "T"), ("GIT_AUTHOR_EMAIL", "t@x"),
                       ("GIT_COMMITTER_NAME", "T"), ("GIT_COMMITTER_EMAIL", "t@x"),
                       ("GIT_CONFIG_NOSYSTEM", "1"), ("GIT_CEILING_DIRECTORIES", str(tmp_path))):
        monkeypatch.setenv(key, value)
    for key in ("FAKE_BREAKS", "FAKE_LOCK_FAILS", "INVOCATION_ID"):
        monkeypatch.delenv(key, raising=False)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    repo = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "pyproject.toml").write_text(PYPROJECT)
    (repo / "uv.lock").write_text(_lock(OLD))
    (repo / "AGENTS.md").write_text("rules\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "start")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    threads = tmp_path / "threads.md"
    threads.write_text("# Threads\n\n```\nopen things\n```")
    return {"repo": repo, "remote": remote, "state": state, "threads": threads, "base": _git(repo, "rev-parse", "main")}


def _bump(world, *args: str) -> int:
    return cli.main(["bump-deps", "--repo", str(world["repo"]),
                     "--extra", f"BUMP_DEPS_THREADS_FILE={world['threads']}", *args])


def _left(world) -> tuple[list[str], list[Path]]:
    """The bump branches and worktrees left behind."""
    branches = [b for b in _git(world["repo"], "branch", "--format=%(refname:short)").splitlines() if b != "main"]
    return branches, sorted(paths.work_dir().glob("bump-deps-*")) if paths.work_dir().exists() else []


def test_a_green_bump_lands_on_main_and_is_pushed(world, capsys):
    before = world["threads"].read_text()
    assert _bump(world) == 0
    out = capsys.readouterr().out
    repo = world["repo"]
    head = _git(repo, "rev-parse", "main")
    assert head != world["base"]
    assert _git(world["remote"], "rev-parse", "main") == head
    assert _git(repo, "rev-parse", "main~1") == world["base"]
    pyproject = (repo / "pyproject.toml").read_text()
    assert 'version = "0.2.8"' in pyproject
    assert '"rich>=2.0"' in pyproject and '"httpx>=0.30.1"' in pyproject
    assert '"pyyaml>=6.0"' in pyproject and "\"pytest>=9.0; sys_platform != 'android'\"" in pyproject
    assert (repo / "uv.lock").read_text() == _lock(NEW)
    message = _git(repo, "log", "-1", "--format=%B")
    assert message.startswith(msgs.BUMP_COMMIT_SUBJECT.text() + "\n\n")
    assert msgs.BUMP_CHANGE.text(name="rich", old="1.0", new="2.0") in message
    assert "httpx>=0.30.1" in message and "0.2.8" in message
    assert _git(repo, "show", "--name-only", "--format=", "main").splitlines() == ["pyproject.toml", "uv.lock"]
    just = (world["state"] / "just.calls").read_text()
    assert " lint\n" in just and " test-all --force\n" in just and "install" not in just
    assert msgs.BUMP_INSTALL_SKIPPED.words(repo=repo) in out
    assert _left(world) == ([], [])
    assert world["threads"].read_text() == before


def test_just_install_runs_when_the_launcher_runs_the_checkout(world):
    launcher = paths.user_home() / ".local" / "bin" / "js"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(f"#!/bin/sh\n{bump_deps.LAUNCHER_MARKER}{world['repo']}.\n")
    assert _bump(world) == 0
    assert f"{world['repo']} install\n" in (world["state"] / "just.calls").read_text()


def test_a_failing_test_lands_nothing_and_names_the_package(world, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_BREAKS", "rich")
    before = world["threads"].read_text()
    assert _bump(world) == 1
    assert _git(world["repo"], "rev-parse", "main") == world["base"]
    assert _git(world["remote"], "rev-parse", "main") == world["base"]
    assert (world["repo"] / "uv.lock").read_text() == _lock(OLD)
    after = world["threads"].read_text()
    assert after.startswith(before + "\n")
    [line] = after[len(before) + 1:].splitlines()
    assert dt.date.today().isoformat() in line
    tests = ["tests/test_render.py::test_rich_table", "tests/test_render.py::test_rich_markup[x]"]
    assert all(test in line for test in tests)
    rich = msgs.BUMP_CHANGE.text(name="rich", old="1.0", new="2.0")
    what = msgs.BUMP_TESTS_FAIL.text(culprits=msgs.BUMP_WITH.text(packages=rich), tests=bump_deps.listed(tests))
    assert what in line
    assert "httpx" not in line
    calls = (world["state"] / "uv.calls").read_text()
    assert "lock --upgrade-package httpx" in calls and "lock --upgrade-package rich" in calls
    assert _left(world) == ([], [])
    assert msgs.BUMP_FAILED.words(what=what) in capsys.readouterr().out


def test_a_failure_on_main_too_is_said_so(world, monkeypatch):
    monkeypatch.setenv("FAKE_BREAKS", "rich")
    # main's lock already has the rich that breaks; the bump moves httpx
    (world["repo"] / "uv.lock").write_text(_lock({**OLD, "rich": "2.0"}))
    _git(world["repo"], "commit", "-qam", "rich 2.0")
    assert _bump(world) == 1
    assert msgs.BUMP_ON_MAIN.text() in world["threads"].read_text()


def test_a_lock_that_does_not_resolve_is_said_and_nothing_lands(world, monkeypatch):
    monkeypatch.setenv("FAKE_LOCK_FAILS", "1")
    assert _bump(world) == 1
    said = "error: No solution found: because rich>=2 requires markdown-it-py<3"
    assert msgs.BUMP_STEP_FAILED.text(step="uv lock --upgrade", error=said) in world["threads"].read_text()
    assert _git(world["repo"], "rev-parse", "main") == world["base"]
    assert _left(world) == ([], [])


def test_nothing_outdated_says_so_and_changes_nothing(world, capsys):
    (world["state"] / "new.lock").write_text(_lock(OLD))
    assert _bump(world) == 0
    assert msgs.BUMP_NOTHING.words() in capsys.readouterr().out
    assert _git(world["repo"], "rev-parse", "main") == world["base"]
    assert not (world["state"] / "just.calls").exists()
    assert _left(world) == ([], [])


def test_a_dry_run_leaves_main_alone(world, capsys):
    assert _bump(world, "--dry-run") == 0
    assert "0.2.8" in capsys.readouterr().out  # the version that passed
    assert _git(world["repo"], "rev-parse", "main") == world["base"]
    assert _git(world["remote"], "rev-parse", "main") == world["base"]
    assert _left(world) == ([], [])


def test_uncommitted_dependency_edits_in_the_checkout_land_nothing(world):
    (world["repo"] / "pyproject.toml").write_text(PYPROJECT + "# mine\n")
    (world["repo"] / "AGENTS.md").write_text("the owner's edit\n")
    assert _bump(world) == 1
    assert msgs.BUMP_DIRTY.text(repo=world["repo"], files="pyproject.toml") in world["threads"].read_text()
    assert _git(world["repo"], "rev-parse", "main") == world["base"]
    assert (world["repo"] / "AGENTS.md").read_text() == "the owner's edit\n"


def test_other_uncommitted_work_in_the_checkout_is_kept(world):
    (world["repo"] / "AGENTS.md").write_text("the owner's edit\n")
    assert _bump(world) == 0
    assert (world["repo"] / "AGENTS.md").read_text() == "the owner's edit\n"
    assert _git(world["repo"], "status", "--porcelain") == "M AGENTS.md"


def test_a_failed_push_puts_main_back(world):
    _git(world["repo"], "remote", "set-url", "origin", str(world["remote"].parent / "gone.git"))
    assert _bump(world) == 1
    assert _git(world["repo"], "rev-parse", "main") == world["base"]
    assert (world["repo"] / "uv.lock").read_text() == _lock(OLD)
    said = world["threads"].read_text()
    assert "gone.git" in said and world["base"][:7] in said  # git's error, and where main is again


def test_main_moving_during_the_run_starts_it_over(world, monkeypatch):
    real = bump_deps.land
    moved = []

    def land(repo, base, commit):
        if not moved:
            (repo / "NOTES").write_text("x\n")
            _git(repo, "add", "NOTES")
            _git(repo, "commit", "-qm", "another coder")
            moved.append(_git(repo, "rev-parse", "HEAD"))
        return real(repo, base, commit)

    monkeypatch.setattr(bump_deps, "land", land)
    assert _bump(world) == 0
    assert _git(world["repo"], "rev-parse", "main~1") == moved[0]
    assert (world["state"] / "just.calls").read_text().count(" test-all --force") == 2


def test_a_second_run_while_one_is_going_does_nothing(world, capsys):
    held = (world["repo"] / ".git" / bump_deps.LOCK_FILE).open("a+")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert _bump(world) == 0
    finally:
        held.close()
    assert msgs.BUMP_ALREADY_RUNNING.words(pid="?", repo=world["repo"]) in capsys.readouterr().out
    assert not (world["state"] / "uv.calls").exists()
    assert _git(world["repo"], "rev-parse", "main") == world["base"]


def test_a_killed_run_s_worktree_is_removed_by_the_next(world):
    stray = paths.work_dir() / "bump-deps-20260101-030000"
    _git(world["repo"], "worktree", "add", "-q", "-b", "bump-deps-20260101-030000", str(stray))
    _git(world["repo"], "branch", "keep-me")
    assert _bump(world) == 0
    assert not stray.exists()
    assert _left(world) == (["keep-me"], [])


def test_the_threads_file_s_directory_is_made(world, monkeypatch):
    monkeypatch.setenv("FAKE_LOCK_FAILS", "1")
    world = {**world, "threads": world["threads"].parent / "new dir" / "threads.md"}
    assert _bump(world) == 1
    assert "No solution found" in world["threads"].read_text()


def test_a_linked_worktree_is_refused(world):
    linked = world["repo"].parent / "linked"
    _git(world["repo"], "worktree", "add", "-q", "-b", "other", str(linked))
    world = {**world, "repo": linked}
    assert _bump(world) == 1
    assert msgs.BUMP_LINKED_WORKTREE.text(path=linked) in world["threads"].read_text()


def test_raise_floors_and_version():
    text, raised = bump_deps.raise_floors(PYPROJECT, {"rich": "2.0", "pytest": "9.1", "pyyaml": "6.0"})
    assert raised == ["rich>=2.0", "pytest>=9.1"]
    assert "\"pytest>=9.1; sys_platform != 'android'\"" in text
    assert bump_deps.bump_version(text)[1] == "0.2.8"
    with pytest.raises(bump_deps.BumpFailed):
        bump_deps.bump_version("[project]\n")


def test_what_failed_is_read_from_the_output():
    [finding] = bump_deps.lint_findings("js/a.py:3:8: F401 [*] `os` imported but unused\nFound 1 error.\n")
    assert {"F401", "js/a.py", "3"} <= set(re.split(r"[\s:]+", finding))
    assert bump_deps.error_of("Resolving\n  × No solution found when resolving dependencies:\n"
                              "  ╰─▶ Because a>2 needs b<1, a>2 is unusable.\n") == \
        "No solution found when resolving dependencies: Because a>2 needs b<1, a>2 is unusable."


# --- js schedule bump-deps ------------------------------------------------

@pytest.fixture
def scheduling(tmp_path, monkeypatch):
    fake = tmp_path / "fakebin"
    fake.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("")
    tools = tmp_path / "cargo bin"
    tools.mkdir()
    monkeypatch.setenv("PATH", f"{venv / 'bin'}:{fake}:{tools}")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path))
    js = Path.home() / ".local" / "bin" / "js"
    js.parent.mkdir(parents=True)
    js.write_text(f"#!/bin/sh\n{schedule_cli.LAUNCHER_MARKER.decode()} in /src.\n")
    monkeypatch.setattr(bump_deps, "checkout", lambda repo=None: tmp_path)
    return {"bin": fake, "tools": tools, "venv": venv / "bin", "js": js}


def _script(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


def test_the_monthly_timer(scheduling, capsys):
    _script(scheduling["bin"] / "systemctl", 'printf "%s\\n" "$*" >> "$FAKE_STATE/systemctl.log"')
    assert cli.main(["schedule", "bump-deps"]) == 0
    out = capsys.readouterr().out
    units = Path.home() / ".config" / "systemd" / "user"
    # the job's output is the service's, not the timer's
    assert msgs.SCHEDULE_DONE_SYSTEMD.words(
        job="bump-deps", every=msgs.SCHEDULE_MONTHLY.text(), at=schedule_cli.MONTHLY_AT,
        unit="js-bump-deps.timer", service="js-bump-deps", directory=units) in out
    timer = (units / "js-bump-deps.timer").read_text()
    service = (units / "js-bump-deps.service").read_text()
    assert f"OnCalendar=*-*-1 {schedule_cli.MONTHLY_AT}:00" in timer
    assert f"ExecStart={scheduling['js']} bump-deps\n" in service
    assert str(scheduling["tools"]) in service and str(scheduling["venv"]) not in service
    assert [job.name for job, _ in schedule_cli.systemd_jobs()] == ["bump-deps"]
    assert cli.main(["schedule", "rotate"]) == 0
    rotate = (units / "js-rotate.service").read_text()
    assert f"OnCalendar=*-*-* {schedule_cli.DEFAULT_AT}:00" in (units / "js-rotate.timer").read_text()
    assert str(scheduling["tools"]) not in rotate
    assert cli.main(["schedule", "--remove", "bump-deps"]) == 0
    assert not (units / "js-bump-deps.timer").exists()


def test_the_monthly_cron_line_is_listed_with_its_next_run(scheduling, capsys):
    store = Path(os.environ["FAKE_STATE"]) / "crontab"
    _script(scheduling["bin"] / "crontab", f"""
case "$1" in
  -l) if [ -f "{store}" ]; then /bin/cat "{store}"; else echo "no crontab for x" >&2; exit 1; fi ;;
  -) /bin/cat > "{store}" ;;
esac""")
    assert cli.main(["schedule", "bump-deps", "--at", "02:30"]) == 0
    line = store.read_text()
    assert line.startswith("30 2 1 * * ") and line.rstrip().endswith(" bump-deps " + str(paths.default_home().resolve()))
    capsys.readouterr()
    assert cli.main(["schedule"]) == 0
    out = capsys.readouterr().out
    assert "bump-deps" in out and schedule_cli._next_run(2, 30, 1) in out
    assert cli.main(["schedule", "--remove", "bump-deps"]) == 0
    assert store.read_text() == ""


def test_bump_deps_is_not_scheduled_without_a_checkout(scheduling, monkeypatch, capsys):
    _script(scheduling["bin"] / "systemctl", "exit 0")

    def none(repo=None):
        raise bump_deps.BumpFailed("/x is not the top of a git checkout")

    monkeypatch.setattr(bump_deps, "checkout", none)
    assert cli.main(["schedule", "bump-deps"]) == 1
    said = msgs.SCHEDULE_NO_CHECKOUT.text(error="/x is not the top of a git checkout")
    assert said in capsys.readouterr().err
    assert not (Path.home() / ".config" / "systemd" / "user" / "js-bump-deps.timer").exists()


@pytest.mark.parametrize(("now", "day", "expected"), [
    ("2027-01-01 02:00", 1, "2027-01-01 03:00"),
    ("2027-01-01 04:00", 1, "2027-02-01 03:00"),
    ("2027-12-15 04:00", 1, "2028-01-01 03:00"),
    ("2027-02-01 04:00", 31, "2027-03-31 03:00"),
    ("2027-01-10 04:00", None, "2027-01-11 03:00"),
])
def test_next_run(now, day, expected):
    at = dt.datetime.strptime(now, "%Y-%m-%d %H:%M").astimezone()
    # However a time is written: as a daily job's is, a minute before it runs.
    just_before = dt.datetime.strptime(expected, "%Y-%m-%d %H:%M").replace(tzinfo=at.tzinfo) - dt.timedelta(minutes=1)
    assert schedule_cli._next_run(3, 0, day, now=at) == schedule_cli._next_run(3, 0, now=just_before)
