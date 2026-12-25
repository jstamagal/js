"""A `-p` answer reaches the screen in every output mode, and a failed call
says what failed, retries in sight and still shows the Continue line.

The replayed stream (fixtures/cpa_sonnet_stream.sse) is the body cpa
(CLIProxyAPI) sent for claude-sonnet-5-5: a summarized thinking block, then a
45-item Markdown answer. A terminal or pipe js inherits can be in
non-blocking mode, left so by another program sharing it (nvim and node do,
through libuv); a write bigger than its buffer then stops part way.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from js import messages as msgs

STREAM =(Path(__file__).parent / "fixtures" / "cpa_sonnet_stream.sse").read_bytes()
FIRST_ITEM = "Body buffered because streaming was never enabled"
LAST_ITEM = "Idle connection silently dropped by a middlebox"
# What cpa streams when its upstream connection dies after it answered 200.
UPSTREAM_DROPPED = (
    b'event: error\ndata: {"type":"error","error":{"type":"timeout_error","message":'
    b'"read tcp 10.0.0.2:41446->203.0.113.10:443: read: connection timed out"}}\n\n'
)
UPSTREAM_FAILED = (
    b'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"model crashed"}}\n\n'
)
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")


def _without_answer(stream: bytes) -> bytes:
    """``stream`` with its text block taken out: thinking, then the end."""
    events = stream.split(b"\n\n")
    return b"\n\n".join(event for event in events if b'"index":1' not in event)


class _Stalled(bytes):
    """A reply that sends its bytes and then goes quiet without ending."""


class _Prefilled(bytes):
    """A reply that comes after `PREFILL_S` seconds of silence."""


PREFILL_S = 2.5


class _Replay(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append(json.loads(body))
        replies = self.server.replies
        body = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(body, _Prefilled):
            time.sleep(PREFILL_S)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        if isinstance(body, _Stalled):
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            time.sleep(60)
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def serve():
    servers = []

    def start(*replies: bytes, requests: list[dict] | None = None) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Replay)
        server.replies = list(replies)
        server.requests = requests if requests is not None else []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()


def _env(tmp_path: Path, url: str, **settings: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("JS_")}
    env.update(HOME=str(tmp_path), TERM="xterm-256color", JS_PROVIDER="anthropic", JS_BASE_URL=url,
               JS_API_KEY="fixture", JS_MODEL_CATALOG_AUTO_REFRESH="off",
               **{f"JS_{key}": value for key, value in settings.items()})
    return env


def _argv(*flags: str, prompt: str = "replay") -> list[str]:
    return [sys.executable, "-m", "js", "-m", "claude-sonnet-5-5", *flags, "-p", prompt]


def _nonblocking(fd: int) -> None:
    fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)


def _on_terminal(argv: list[str], env: dict[str, str], cwd: Path, *, stall_on: str | None = None,
                 interrupt_on: str | None = None) -> tuple[int, bytes]:
    """Run ``argv`` on a non-blocking terminal that drains at a terminal's
    pace, not at memory speed; its exit code and everything it drew. With
    ``stall_on``, the terminal falls half a second behind once that text is on
    the screen, as one over ssh does; with ``interrupt_on``, ^C then."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 110, 0, 0))
    _nonblocking(slave)
    child = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                             start_new_session=True)
    os.close(slave)
    drawn = bytearray()
    deadline = time.monotonic() + 120
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(master, 1024)
                except OSError:
                    break
                if not chunk:
                    break
                drawn += chunk
                time.sleep(0.003)
                if stall_on is not None and stall_on in _screen(drawn):
                    time.sleep(0.5)
                    stall_on = None
                if interrupt_on is not None and interrupt_on in _screen(drawn):
                    child.send_signal(signal.SIGINT)
                    interrupt_on = None
            elif child.poll() is not None:
                break
        return child.wait(timeout=30), bytes(drawn)
    finally:
        os.close(master)
        if child.poll() is None:
            child.kill()


def _screen(drawn: bytes) -> str:
    return _ANSI.sub(b"", drawn).decode("utf-8", "replace")


CONTINUE = msgs.CONTINUE_HINT.words(command="").strip()
NO_ANSWER = msgs.NO_ANSWER.words()
INTERRUPTED = msgs.TURN_INTERRUPTED.words()
DROPPED_MESSAGE = "read tcp 10.0.0.2:41446->203.0.113.10:443: read: connection timed out"


FAILURE = msgs.FAILURE_OF_MODEL.words(model="anthropic/claude-sonnet-5-5", failure=f"504 {DROPPED_MESSAGE}")


def _retry_line(n: int, of: int, seconds: float) -> str:
    return msgs.RETRY_WAIT.words(n=n, of=of, seconds=seconds, failure=FAILURE)


@pytest.mark.skipif(sys.version_info < (3, 15), reason="js's imports wait for a use from Python 3.15 on")
def test_a_piped_answer_loads_nothing_that_draws(tmp_path, serve):
    code = ("import atexit, runpy, sys; atexit.register(lambda: print('LOADED', *sys.modules, file=sys.stderr)); "
            "runpy.run_module('js', run_name='__main__', alter_sys=True)")
    run = subprocess.run([sys.executable, "-c", code, *_argv()[3:]], env=_env(tmp_path, serve(STREAM)), cwd=tmp_path,
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert LAST_ITEM in run.stdout, run.stderr
    loaded = set(run.stderr.rpartition("LOADED ")[2].split())
    assert "js" in loaded
    assert not loaded & {"prompt_toolkit", "rich", "markdown_it", "js.screen", "js.repl"}


# The terminal falls behind where the answer is written: plain -p reprints it
# after the call's stats line; --debug streams it as it arrives.
@pytest.mark.parametrize(("flags", "stall_on"), [((), "finish=stop"), (("--debug",), FIRST_ITEM)],
                         ids=["plain", "debug"])
def test_the_answer_reaches_a_non_blocking_terminal(tmp_path, serve, flags, stall_on):
    code, drawn = _on_terminal(_argv(*flags), _env(tmp_path, serve(STREAM)), tmp_path, stall_on=stall_on)
    screen = _screen(drawn)

    assert code == 0, screen[-2000:]
    assert FIRST_ITEM in screen and LAST_ITEM in screen
    assert CONTINUE in screen


def test_the_answer_reaches_a_non_blocking_pipe(tmp_path, serve):
    read_end, write_end = os.pipe()
    _nonblocking(write_end)
    child = subprocess.Popen(_argv(), stdin=subprocess.DEVNULL, stdout=write_end, stderr=subprocess.PIPE,
                             env=_env(tmp_path, serve(STREAM)), cwd=tmp_path)
    os.close(write_end)
    piped = bytearray()
    with os.fdopen(read_end, "rb", buffering=0) as reader:
        while chunk := reader.read(1024):
            piped += chunk
            time.sleep(0.003)
    stderr = child.stderr.read().decode()
    child.stderr.close()

    assert child.wait(timeout=30) == 0, stderr
    assert FIRST_ITEM in piped.decode() and LAST_ITEM in piped.decode()
    assert CONTINUE in stderr


def test_the_answer_reaches_a_redirected_file(tmp_path, serve):
    out = tmp_path / "answer.txt"
    with out.open("wb") as stdout:
        done = subprocess.run(_argv(), stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE,
                              env=_env(tmp_path, serve(STREAM)), cwd=tmp_path, timeout=120)

    assert done.returncode == 0, done.stderr.decode()
    assert FIRST_ITEM in out.read_text() and LAST_ITEM in out.read_text()
    assert CONTINUE in done.stderr.decode()


@pytest.mark.parametrize(("loop", "encoding", "flag"), [
    ("", "utf-8", "--json"),
    *[(loop, encoding, flag)
      for loop in ("automatic", "counted")
      for encoding in ("utf-16", "utf-32")
      for flag in ("--json", "--json-stream")],
])
def test_json_prompt_pipes_preserve_newlines_and_relay_child_output(tmp_path, serve, loop, encoding, flag):
    requests = []
    env = _env(tmp_path, serve(STREAM, requests=requests), LOOP_FAILURES_MAX="1")
    env["PYTHONIOENCODING"] = encoding
    flags = [flag]
    if loop:
        agent = tmp_path / ".js" / "etc" / "agents" / "repeat"
        agent.mkdir(parents=True)
        (agent / "1-user.md").write_text(
            "!{sh if test -f repeated; then echo '%%PASS%%'; "
            "else touch repeated; echo '%%LOOP%%'; fi}"
        )
        flags += ["--agent", "repeat"]
        if loop == "counted":
            flags += ["--loop", "2"]

    prompt = "café\r\nsecond\rthird\nfourth"
    done = subprocess.run(
        _argv(*flags, prompt="-"), cwd=tmp_path, env=env,
        input=prompt.encode(encoding), capture_output=True, timeout=15,
    )
    assert done.returncode == 0, done.stderr.decode(encoding, errors="replace")
    records = [json.loads(line) for line in done.stdout.decode(encoding).splitlines()]
    if flag == "--json-stream":
        assert [record["type"] for record in records].count("start") == 2
        assert [record["type"] for record in records].count("end") == 1
        assert records[-1]["type"] == "end"
    else:
        assert len(records) == 1
    assert records[-1]["ok"] is True
    assert LAST_ITEM in records[-1]["answer"]
    assert len(requests) == 1
    assert requests[0]["messages"][-1]["content"] == prompt


def test_a_turn_that_ends_on_reasoning_says_the_model_returned_no_answer(tmp_path, serve):
    code, drawn = _on_terminal(_argv(), _env(tmp_path, serve(_without_answer(STREAM))), tmp_path)
    screen = _screen(drawn)

    assert code == 1
    assert NO_ANSWER in screen and CONTINUE in screen


def test_an_upstream_error_event_is_retried_in_sight(tmp_path, serve):
    url = serve(UPSTREAM_DROPPED, STREAM)
    code, drawn = _on_terminal(_argv(), _env(tmp_path, url, RETRY_COUNT_MAX="3", RETRY_BACKOFF_START="0",
                                             RETRY_BACKOFF_JITTER="0"), tmp_path)
    screen = _screen(drawn)

    assert code == 0, screen[-2000:]
    assert _retry_line(1, 3, 0) in screen
    assert LAST_ITEM in screen and CONTINUE in screen


def test_a_call_that_keeps_failing_gives_up_in_one_plain_line_and_says_continue(tmp_path, serve):
    url = serve(UPSTREAM_DROPPED)
    code, drawn = _on_terminal(_argv(), _env(tmp_path, url, RETRY_COUNT_MAX="2", RETRY_BACKOFF_START="0",
                                             RETRY_BACKOFF_JITTER="0"), tmp_path)
    screen = _screen(drawn)
    # The last line names the failure: its status and the provider's
    # message, not the error's dict.
    gave_up = msgs.FAILURE_ENDS.words(failure=FAILURE, ends=msgs.FAILURE_RETRIED.words(n=2))

    assert code == 1
    assert _retry_line(1, 2, 0) in screen and _retry_line(2, 2, 0) not in screen
    assert gave_up in screen
    assert "{'type'" not in screen
    assert CONTINUE in screen


def test_an_upstream_500_event_fails_without_a_retry(tmp_path, serve):
    url = serve(UPSTREAM_FAILED, STREAM)
    code, drawn = _on_terminal(_argv(), _env(tmp_path, url, RETRY_COUNT_MAX="3", RETRY_BACKOFF_START="0",
                                             RETRY_BACKOFF_JITTER="0"), tmp_path)
    screen = _screen(drawn)

    assert code == 1, screen[-2000:]
    assert _retry_line(1, 3, 0) not in screen and LAST_ITEM not in screen


def test_ctrl_c_during_a_retry_wait_ends_the_run_with_the_continue_line(tmp_path, serve):
    url = serve(UPSTREAM_DROPPED)
    started = time.monotonic()
    countdown = msgs.RETRY_COUNTDOWN.words(n=1, of=4, seconds=20)
    code, drawn = _on_terminal(_argv(), _env(tmp_path, url, RETRY_COUNT_MAX="4", RETRY_BACKOFF_START="20",
                                             RETRY_BACKOFF_MAX="20", RETRY_BACKOFF_JITTER="0"), tmp_path,
                               interrupt_on=countdown)
    screen = _screen(drawn)

    assert code == 130, screen[-2000:]
    assert time.monotonic() - started < 25
    assert INTERRUPTED in screen and CONTINUE in screen


def test_a_long_prefill_is_counted_up_and_answered(tmp_path, serve):
    url = serve(_Prefilled(STREAM))
    code, drawn = _on_terminal(_argv(), _env(tmp_path, url, STREAM_IDLE_TIMEOUT="1", RETRY_COUNT_MAX="0"),
                               tmp_path)
    screen = _screen(drawn)

    assert code == 0, screen[-2000:]
    assert msgs.FIRST_BYTE_COUNTER.words(waited=msgs.duration(1)) in screen
    assert LAST_ITEM in screen


def test_a_stream_that_goes_quiet_times_out_with_the_continue_line(tmp_path, serve):
    url = serve(_Stalled(STREAM.split(b"\n\n", 1)[0] + b"\n\n"))
    started = time.monotonic()
    code, drawn = _on_terminal(_argv(), _env(tmp_path, url, STREAM_IDLE_TIMEOUT="1", RETRY_COUNT_MAX="0"),
                               tmp_path)
    screen = _screen(drawn)

    assert code == 1, screen[-2000:]
    assert time.monotonic() - started < 30
    assert CONTINUE in screen
