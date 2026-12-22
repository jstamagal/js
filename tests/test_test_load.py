"""What a test run costs the machine: how many processes it starts, and that
parallel runs take turns (tests/conftest.py)."""

import fcntl
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def conftest(pytestconfig):
    return pytestconfig.pluginmanager.get_plugin(str(ROOT / "tests" / "conftest.py"))


@pytest.mark.parametrize(("args", "threads", "workers"), [
    (["tests/test_picker.py"], 32, 0),
    (["tests/test_picker.py::test_a", "tests/test_picker.py::test_b"], 32, 0),
    ([f"tests/test_{n}.py" for n in range(8)], 32, 0),
    ([f"tests/test_{n}.py" for n in range(9)], 32, 8),
    ([str(ROOT)], 32, 8),
    (["tests"], 12, 3),
    (["tests"], 4, 2),
])
def test_a_few_files_run_in_one_process_and_the_suite_on_a_quarter_of_the_threads(
        conftest, monkeypatch, args, threads, workers):
    monkeypatch.setattr(os, "cpu_count", lambda: threads)
    assert conftest.pytest_xdist_auto_num_workers(SimpleNamespace(args=args)) == workers


def test_a_second_parallel_run_waits_for_the_first(conftest, tmp_path, monkeypatch):
    lock = tmp_path / "turn"
    first = conftest._wait_for_turn(lock)
    calls = []

    def flock(fd, how):
        calls.append(how)
        if how == fcntl.LOCK_EX:
            os.close(first)
        real(fd, how)

    real = fcntl.flock
    monkeypatch.setattr(fcntl, "flock", flock)
    second = conftest._wait_for_turn(lock)
    assert calls == [fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_EX]
    os.close(second)


def test_a_worktree_with_the_same_rust_uses_the_main_checkouts_build(conftest, tmp_path):
    main, tree = tmp_path / "main", tmp_path / "tree"

    def git(where, *args):
        subprocess.run(["git", "-C", str(where), "-c", "user.name=John Stamagal",
                        "-c", "user.email=jstamagal@gmail.com", *args], check=True, capture_output=True)

    (main / "rust").mkdir(parents=True)
    (main / "rust" / "lib.rs").write_text("one")
    git(main, "init", "-q")
    git(main, "add", ".")
    git(main, "commit", "-qm", "one")
    git(main, "worktree", "add", "-q", str(tree))
    assert conftest._rust_checkout(main) == main
    assert conftest._rust_checkout(tree) == main
    (tree / "rust" / "lib.rs").write_text("two")
    assert conftest._rust_checkout(tree) == tree
    git(tree, "commit", "-qam", "two")
    assert conftest._rust_checkout(tree) == tree
