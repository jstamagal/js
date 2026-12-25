"""What a test run costs the machine: how many processes it starts, and that
parallel runs take turns (tests/conftest.py)."""

import fcntl
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def conftest(pytestconfig):
    return pytestconfig.pluginmanager.get_plugin(str(ROOT / "tests" / "conftest.py"))


@pytest.mark.parametrize(("args", "parallel"), [
    (["tests/test_picker.py"], False),
    ([f"tests/test_picker.py::test_{n}" for n in range(100)], False),
    ([str(ROOT)], True),
    (["tests"], True),
])
def test_one_file_runs_in_one_process_and_the_suite_in_several(conftest, monkeypatch, args, parallel):
    monkeypatch.setattr(os, "cpu_count", lambda: 32)
    workers = conftest.pytest_xdist_auto_num_workers(SimpleNamespace(args=args))
    # A run on every thread once starved the machine.
    assert 1 < workers <= 16 if parallel else workers == 0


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
    assert fcntl.LOCK_EX in calls
    os.close(second)
