"""`/exec CMD`: run a shell command for the command layer.

Its stdout reaches the model once, as a js-reminder on the next user message.
Run as an `on` handler, the command reads the event on stdin as one JSON
object, and under a tool_call handler an exit status of 2 refuses the call:
the refusal line is what the model reads as the call's result.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import selectors
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import events, jail, settings as _settings
from .capped_process import _signal_tree, utf8_end
from .control_sequences import clean

# The exit status that refuses a refusable event (Claude Code's blocking status).
REFUSE_STATUS = 2
# A tool_call handler that exits 3 rewrites the call: its stdout is the
# JSON object of arguments the call runs with instead.
REWRITE_STATUS = 3


@dataclass(frozen=True)
class ExecOutcome:
    returncode: int | None  # None when the command was killed at the timeout
    stdout: str
    stderr: str


# After the shell exits, output from anything it left running in the
# background is read for this long before the pipes are let go.
DRAIN_S = 0.2
_POLL_S = 0.05


def _clip(data: bytes, cap: int) -> str:
    """The first ``cap`` bytes (all when ``cap`` is 0), cut back to a whole
    UTF-8 character so a clip never ends in U+FFFD."""
    if cap > 0 and len(data) > cap:
        data = data[:cap]
        data = data[:utf8_end(data)]
    return bytes(data).decode("utf-8", errors="replace")


def run(command: str, *, cwd: str, timeout: float, cap: int,
        stdin_text: str = "", env: dict[str, str] | None = None, jail_for: object = None,
        stop: threading.Event | None = None) -> ExecOutcome:
    """Run ``command`` under HOOK_SHELL_PROGRAM, falling back to ``$SHELL``
    or ``/bin/sh``, in its own
    session, ``stdin_text`` on stdin, and return by ``timeout`` seconds
    (0 is no limit). At the timeout all it runs is killed, and so it is once
    ``stop`` is set, which raises InterruptedError. Once the shell
    exits, what it left in the background keeps running and its output stops
    being read after DRAIN_S. Each stream keeps its first ``cap`` bytes; 0
    keeps all. With ``jail_for``, whose jail settings apply, it runs in the
    jail as a tool's command does (`jail.wrap`)."""
    shell = _settings.live_value("HOOK_SHELL_PROGRAM") or os.environ.get("SHELL") or "/bin/sh"
    stdin_bytes = stdin_text.encode("utf-8", errors="replace")
    argv = [shell, "-c", command]
    if jail_for is not None:
        argv = jail.wrap(argv, jail_for, cwd=cwd, env=env, extra_ro=(Path(shell),))
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    try:
        return _drive(proc, stdin_bytes, timeout=timeout, cap=cap,
                      stop=stop or threading.Event())
    except BaseException:
        # Ctrl-C never reaches the child (its own session), so an exception or
        # cancellation here must not leave it running.
        _kill(proc)
        raise


def _kill(proc: subprocess.Popen) -> None:
    _signal_tree(proc)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        with contextlib.suppress(OSError):
            stream.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(5)


def _drive(proc: subprocess.Popen, stdin_bytes: bytes, *, timeout: float, cap: int,
           stop: threading.Event) -> ExecOutcome:
    deadline = time.monotonic() + timeout if timeout > 0 else None
    captured = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    pending = memoryview(stdin_bytes)
    selector = selectors.DefaultSelector()
    try:
        for stream in captured:
            selector.register(stream, selectors.EVENT_READ)
        if pending:
            os.set_blocking(proc.stdin.fileno(), False)
            selector.register(proc.stdin, selectors.EVENT_WRITE)
        else:
            proc.stdin.close()
        timed_out = False
        exited_at: float | None = None
        while selector.get_map():
            if stop.is_set():
                raise InterruptedError
            now = time.monotonic()
            if exited_at is None and proc.poll() is not None:
                exited_at = now
            if deadline is not None and now >= deadline and exited_at is None:
                timed_out = True
                break
            if exited_at is not None and now >= exited_at + DRAIN_S:
                break
            for key, _mask in selector.select(_POLL_S):
                stream = key.fileobj
                if stream is proc.stdin:
                    try:
                        pending = pending[os.write(stream.fileno(), pending[:65536]):]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        selector.unregister(stream)
                        stream.close()
                    continue
                data = os.read(stream.fileno(), 65536)
                if not data:
                    selector.unregister(stream)
                    continue
                kept = captured[stream]
                if cap <= 0 or len(kept) < cap:
                    kept += data
    finally:
        selector.close()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()
    if not timed_out and exited_at is None:
        # Every stream closed but the shell still runs: wait out the rest.
        while proc.poll() is None and not timed_out:
            if stop.is_set():
                raise InterruptedError
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(_POLL_S)
            timed_out = proc.returncode is None and deadline is not None and time.monotonic() >= deadline
    if timed_out:
        _kill(proc)
    return ExecOutcome(None if timed_out else proc.wait(),
                       _clip(captured[proc.stdout], cap), _clip(captured[proc.stderr], cap))


def event_json(call: events.HandlerCall) -> str:
    """The event a handler answers, as the JSON object its command reads. The
    real event name wins over a payload key of the same name."""
    return json.dumps({**call.emission.payload, "event": call.emission.event},
                      ensure_ascii=False, default=str)


_CLOSING_TAG = re.compile(r"</\s*js-reminder\s*>", re.IGNORECASE)


def reminder(stdout: str) -> str | None:
    """The js-reminder carrying ``stdout``; None for blank output. A closing
    tag inside the output is defused, so third-party text cannot end the frame
    early and read as a plain user message."""
    text = _CLOSING_TAG.sub("<\\/js-reminder>", stdout.strip())
    return f"<js-reminder>{text}</js-reminder>" if text else None


def _error(text: str) -> str:
    return text if text.startswith("ERROR") else f"ERROR: {text}"


def first_line(output: str) -> str:
    """The first non-blank line of a command's output, "" without one."""
    return next(filter(None, (clean(line).strip() for line in output.splitlines())), "")


def refusal(outcome: ExecOutcome, tool: str) -> str:
    """The one ERROR line a refused call returns: the first non-blank line of
    stderr, else of stdout."""
    return _error(first_line(outcome.stderr) or first_line(outcome.stdout) or f"an on tool_call handler refused {tool}.")


def refuse_unfinished(call: events.HandlerCall | None, reason: str) -> bool:
    """Refuse a gated event when its handler could not complete."""
    if call is None or call.emission.event not in events.REFUSABLE_EVENTS:
        return False
    call.refusal = _error(str(reason).strip())
    return True


def apply_refusal(call: events.HandlerCall | None, outcome: ExecOutcome) -> bool:
    """Record a blocking handler outcome on a refusable event."""
    if (call is None or outcome.returncode != REFUSE_STATUS
            or call.emission.event not in events.REFUSABLE_EVENTS):
        return False
    call.refusal = refusal(outcome, str(call.emission.payload.get("name") or "the call"))
    return True


def apply_rewrite(call: events.HandlerCall | None, outcome: ExecOutcome) -> bool:
    """Record a tool_call handler's argument rewrite: exit 3 with a JSON
    object on stdout. A rewrite that is not a JSON object refuses the call,
    so a broken handler never lets the original arguments through."""
    if (call is None or outcome.returncode != REWRITE_STATUS
            or call.emission.event not in events.REFUSABLE_EVENTS):
        return False
    tool = str(call.emission.payload.get("name") or "the call")
    try:
        arguments = json.loads(outcome.stdout)
        if not isinstance(arguments, dict):
            call.refusal = f"ERROR: an on tool_call handler rewrote {tool} to a non-object: {type(arguments).__name__}"
            return True
        call.arguments = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, RecursionError) as exc:
        call.refusal = f"ERROR: an on tool_call handler rewrote {tool} to invalid JSON: {exc}"
    return True
