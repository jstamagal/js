"""Herdr support: js reports its own agent state to the Herdr pane it runs in.

Herdr (https://herdr.dev) is a terminal workspace manager for coding agents.
Every process in a Herdr pane inherits ``HERDR_ENV=1``, ``HERDR_PANE_ID`` and
``HERDR_SOCKET_PATH``; an agent that reports to that socket gets its name and
``idle``/``working`` state in Herdr's sidebar and ``herdr agent list``,
Herdr's done notifications, ``herdr agent wait``/``prompt --wait``, and its
chat reopened in the same pane after a Herdr restart. The protocol is
Herdr's "Add Herdr support to your agent" page: ``pane.report_agent`` (state,
plus the resume command as ``resume_argv``), ``pane.release_agent`` on exit,
``pane.report_metadata`` for display-only tokens. One JSON request per line on
the Unix socket; each carries a ``seq`` that must rise across restarts, so it
is a nanosecond clock.

`attach` watches a run's event table: ``session_start`` reports idle, each
main-agent ``turn_start`` working, each ``turn_end`` idle with the resume
command, ``session_end`` releases the pane. Subagent turns reach the table
only through `events.RefusableOnly`, so they never report. Reports go out on
one daemon thread, newest state only, with a short timeout, so a slow or dead
Herdr never holds a turn up. A js started by a command inside a reporting js
(the shell tool, a test) inherits the pane's variables; the
``JS_HERDR_REPORTER`` mark keeps it from taking the pane over.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import threading
import time
from collections.abc import Callable, MutableMapping
from typing import Any

SOURCE = "js"
AGENT = "js"
# Set in this process's environment while it reports, to the pane it holds:
# a js started below it in the same pane stays silent.
REPORTER_MARK = "JS_HERDR_REPORTER"
SOCKET_TIMEOUT = 0.5
# How long session_end waits for the release to reach Herdr.
RELEASE_WAIT = 1.0
# Herdr's limits on resume_argv: past them, or with an apostrophe or a
# control character in an argument, it refuses the whole report.
_RESUME_ARGS_MAX = 64
_RESUME_BYTES_MAX = 8 * 1024
_TOKEN_TTL_MS = 86_400_000
_TOKEN_CHARACTERS_MAX = 80


def pane_env(environ: MutableMapping[str, str] | None = None) -> tuple[str, str] | None:
    """(pane id, socket path) when this process runs in a Herdr pane no other
    js in it already reports for; None otherwise."""
    env = os.environ if environ is None else environ
    if env.get("HERDR_ENV") != "1":
        return None
    pane, sock = env.get("HERDR_PANE_ID", ""), env.get("HERDR_SOCKET_PATH", "")
    if not pane or not sock or env.get(REPORTER_MARK) == pane:
        return None
    return pane, sock


def resume_argv(command: str | None) -> list[str] | None:
    """``command`` as the argv Herdr takes for a resume; None when Herdr
    would refuse it, and with it the report it rides on."""
    if not command:
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv or "/" in argv[0] or len(argv) > _RESUME_ARGS_MAX:
        return None
    if sum(len(arg.encode()) for arg in argv) > _RESUME_BYTES_MAX:
        return None
    if any("'" in arg or any(ord(ch) < 32 or ord(ch) == 127 for ch in arg) for arg in argv):
        return None
    return argv


class Reporter:
    """One pane's reports, sent in order on a daemon thread.

    A queued state report is replaced by a newer one, so Herdr hears only the
    latest; metadata and the release are never dropped. Nothing is sent after
    the release."""

    def __init__(self, pane_id: str, socket_path: str,
                 send: Callable[[str, dict], None] | None = None) -> None:
        self.pane_id = pane_id
        self.socket_path = socket_path
        self._send = send or self._send_socket
        self._lock = threading.Condition()
        self._queue: list[tuple[str, dict]] = []
        self._busy = False
        self._seq = 0
        self._thread: threading.Thread | None = None
        self.released = False

    def _next_seq(self) -> int:
        self._seq = max(self._seq + 1, time.time_ns())
        return self._seq

    def _send_socket(self, method: str, params: dict) -> None:
        request = {"id": f"{SOURCE}:{params['seq']}", "method": method, "params": params}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(SOCKET_TIMEOUT)
            client.connect(self.socket_path)
            client.sendall((json.dumps(request) + "\n").encode())
            try:
                client.recv(4096)
            except OSError:
                pass

    def _put(self, method: str, params: dict) -> None:
        with self._lock:
            if self.released:
                return
            params = {"pane_id": self.pane_id, "source": SOURCE, **params, "seq": self._next_seq()}
            if method == "pane.report_agent":
                self._queue = [item for item in self._queue if item[0] != method]
            self._queue.append((method, params))
            if method == "pane.release_agent":
                self.released = True
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._drain, name="js-herdr", daemon=True)
                self._thread.start()
            self._lock.notify_all()

    def _drain(self) -> None:
        while True:
            with self._lock:
                while not self._queue:
                    self._busy = False
                    self._lock.notify_all()
                    if self.released:
                        return
                    self._lock.wait()
                method, params = self._queue.pop(0)
                self._busy = True
            try:
                self._send(method, params)
            except Exception:  # noqa: BLE001 - Herdr being away never stops js
                pass

    def flush(self, timeout: float) -> None:
        """Wait up to ``timeout`` seconds for what is queued to be sent."""
        deadline = time.monotonic() + timeout
        with self._lock:
            while (self._queue or self._busy) and (left := deadline - time.monotonic()) > 0:
                self._lock.wait(timeout=left)

    def state(self, state: str, *, resume: list[str] | None = None,
              chat: tuple[str, str] | None = None) -> None:
        """Report ``state``, with the command that reopens the chat and the
        chat's (name, session file) when there is one."""
        params: dict[str, Any] = {"agent": AGENT, "state": state}
        if chat:
            params["agent_session_id"], params["agent_session_path"] = chat
        if resume:
            params["resume_argv"] = resume
        self._put("pane.report_agent", params)

    def tokens(self, tokens: dict[str, str | None]) -> None:
        """Display-only tokens, shown as ``$name`` in Herdr's agent rows; a
        None value clears its token."""
        clean = {name: (str(value)[:_TOKEN_CHARACTERS_MAX] if value else None)
                 for name, value in tokens.items()}
        self._put("pane.report_metadata", {"agent": AGENT, "applies_to_source": SOURCE,
                                           "tokens": clean, "ttl_ms": _TOKEN_TTL_MS})

    def release(self) -> None:
        self._put("pane.release_agent", {"agent": AGENT})
        self.flush(RELEASE_WAIT)


def attach(hooks: Any, *, resume: Callable[[], str | None] | None = None,
           tokens: Callable[[], dict[str, str | None]] | None = None,
           chat: Callable[[], tuple[str, str] | None] | None = None,
           environ: MutableMapping[str, str] | None = None,
           send: Callable[[str, dict], None] | None = None) -> Reporter | None:
    """Report the run whose events ``hooks`` (an `events.EventHooks`) carries
    to the Herdr pane this process runs in. None outside Herdr, when another
    js in this pane already reports, or with the `HERDR_REPORT` setting off.

    ``resume`` gives the command that reopens the chat (`repl.resume_command`)
    and ``chat`` the chat's (name, session file), both read with each state
    report; ``tokens`` the display
    tokens, read at the session's start and each turn's start."""
    from . import settings

    found = pane_env(environ)
    if found is None or not settings.live_value("HERDR_REPORT"):
        return None
    reporter = Reporter(*found, send=send)
    env = os.environ if environ is None else environ
    env[REPORTER_MARK] = reporter.pane_id
    shown: dict[str, str | None] = {}

    def report_tokens() -> None:
        nonlocal shown
        if tokens is None:
            return
        try:
            now = {name: value for name, value in tokens().items() if value}
        except Exception:  # noqa: BLE001 - a display token never stops a turn
            return
        if now != shown:
            reporter.tokens({**{name: None for name in shown if name not in now}, **now})
            shown = now

    def report(state: str) -> None:
        argv = where = None
        try:
            argv = resume_argv(resume()) if resume is not None else None
            where = chat() if chat is not None else None
        except Exception:  # noqa: BLE001 - a resume Herdr lacks only costs the restore
            pass
        reporter.state(state, resume=argv, chat=where)

    def observe(event: str, payload: dict) -> None:
        if event == "session_start":
            report("idle")
            report_tokens()
        elif event == "turn_start":
            report("working")
            report_tokens()
        elif event == "turn_end":
            report("idle")
        elif event == "session_end":
            stop()
            reporter.release()
            if env.get(REPORTER_MARK) == reporter.pane_id:
                env.pop(REPORTER_MARK, None)

    stop = hooks.observe(observe)
    return reporter
