"""A shell command that outlives the wait comes back as a handle, not a corpse.

The wait window is how long the CALL blocks; it is not a deadline for the
command. A build that needs five minutes keeps running, the model gets what it
printed so far plus a handle, and comes back for the rest.
"""
from __future__ import annotations

import re
import time

from js.toolkit import ToolContext, outcome, shell as shell_module
from js.toolkit.core import for_model
from js.toolkit.shell import shell as _shell


def shell(*args, **kwargs):
    """The shell tool's result as the model receives it (`for_model`)."""
    return for_model(_shell(*args, **kwargs))


def _handle(result: str) -> str:
    """The job handle ``result`` gives the model to pass back."""
    found = re.search(r"\bhandle\W+(\w+)", result)
    assert found is not None, result[-2000:]
    return found[1]


def hold_first_wait_until_printed(monkeypatch, marker: bytes) -> None:
    """Hold a started command's first wait until ``marker`` is captured.

    The wait window then opens after the command has printed ``marker``, so
    "printed before the window closed" holds however slowly the shell starts.
    """
    real_start = shell_module.start_capped

    def start(*args, **kwargs):
        process = real_start(*args, **kwargs)
        real_wait = process.wait

        def wait(timeout):
            deadline = time.monotonic() + 30
            while marker not in (out := process.stream("stdout")).read(0, out.total):
                assert time.monotonic() < deadline, "the command never printed its marker"
                time.sleep(0.01)
            process.wait = real_wait
            return real_wait(timeout)

        process.wait = wait
        return process

    monkeypatch.setattr(shell_module, "start_capped", start)


def test_command_outliving_the_wait_returns_a_handle_with_output_so_far(tmp_path, monkeypatch):
    # The command blocks until the test opens the gate, so it cannot finish
    # inside the wait window.
    hold_first_wait_until_printed(monkeypatch, b"IMPORTANT_PROGRESS_LINE")
    gate = tmp_path / "gate"
    context = ToolContext(cwd=tmp_path)
    result = shell(
        "printf 'IMPORTANT_PROGRESS_LINE\\n'; "
        "while [ ! -e gate ]; do sleep 0.01; done; "
        "printf 'LATE_LINE\\n'; exit 7",
        timeout=1,
        context=context,
    )
    assert outcome.shell_exit(result) is None
    assert "IMPORTANT_PROGRESS_LINE" in result
    assert "LATE_LINE" not in result
    handle = _handle(result)

    gate.touch()
    finished = shell(action="wait", handle=handle, timeout=30, context=context)
    assert outcome.shell_exit(finished)[0] == 7
    assert "LATE_LINE" in finished
    # Already-delivered output is not repeated on the follow-up.
    assert "IMPORTANT_PROGRESS_LINE" not in finished


def test_poll_returns_new_output_without_blocking(tmp_path, monkeypatch):
    hold_first_wait_until_printed(monkeypatch, b"one")
    context = ToolContext(cwd=tmp_path)
    started = shell("printf 'one\\n'; sleep 30", timeout=1, context=context)
    handle = _handle(started)
    assert "one" in started

    polled = shell(action="poll", handle=handle, context=context)
    assert outcome.shell_exit(polled) is None
    assert "one" not in polled

    killed = shell(action="kill", handle=handle, context=context)
    assert killed.startswith(outcome.KILLED)
    assert outcome.shell_exit(killed)[0] == 128 + 9


def test_handle_defaults_to_the_latest_running_job(tmp_path):
    context = ToolContext(cwd=tmp_path)
    shell("sleep 30", timeout=1, context=context)
    killed = shell(action="kill", context=context)
    assert killed.startswith(outcome.KILLED)


def test_unknown_action_and_missing_command_are_errors(tmp_path):
    context = ToolContext(cwd=tmp_path)
    for call, named in (({"action": "dance"}, "dance"), ({}, "command"),
                        ({"action": "poll", "handle": "no-such"}, "no-such")):
        refused = shell(**call, context=context)
        assert refused.startswith("ERROR") and named in refused
