from types import SimpleNamespace

import pytest

from js import loop_controller


@pytest.fixture
def child_status(monkeypatch):
    calls = []
    state = {"returncode": 0}
    monkeypatch.setattr(loop_controller.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def start(*args, **kwargs):
        calls.append((args, kwargs))
        assert len(calls) == 1
        return SimpleNamespace(returncode=state["returncode"], communicate=lambda **kwargs: None)

    monkeypatch.setattr(loop_controller.subprocess, "Popen", start)
    monkeypatch.setattr(loop_controller.time, "sleep", lambda delay: pytest.fail("unexpected retry"))
    return state, calls


@pytest.mark.parametrize(("status", "expected"), [(0, 0), (1, 1), (2, 2), (130, 130), (-2, 130), (-9, 137), (-15, 143)])
def test_child_status_uses_shell_signal_convention(child_status, status, expected):
    state, calls = child_status
    state["returncode"] = status
    assert loop_controller.run(["--loop", "1"], "1", bench=None, prompt="test") == expected
    assert len(calls) == 1


def test_direct_sigint_exit_stops_unlimited_loop_without_retry(child_status):
    state, _calls = child_status
    state["returncode"] = -2
    assert loop_controller.run(["--loop"], "", bench=None, prompt="test") == 130


def test_signal_status_preserved_when_deadline_prevents_retry(child_status, monkeypatch):
    state, _calls = child_status
    state["returncode"] = -15
    clock = iter([0.0, 0.0, 60.0])
    monkeypatch.setattr(loop_controller.time, "monotonic", lambda: next(clock))
    assert loop_controller.run(["--loop", "1m"], "1m", bench=None, prompt="test") == 143
