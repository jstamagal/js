"""Drive a real REPL and benchmark process against a loopback model."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue

import pexpect
import psutil
import pyte
import pytest
from jail_probe import needs_bwrap

from js import jail, memory, messages as msgs, paths, repl_workspace_commands, session_catalog


class Drawn:
    """The REPL's screen as a terminal shows it. js redraws only the cells
    that change, so a line it shows need not reach the pty as one run of
    bytes ("offline reply" over "offline rely" writes one "p"); matching the
    byte stream failed whenever the frame before happened to share letters."""

    def __init__(self, repl, rows: int, columns: int) -> None:
        self.repl = repl
        self.screen = pyte.Screen(columns, rows)
        self.stream = pyte.Stream(self.screen)

    def _shows(self, text: str) -> bool:
        """Whether ``text``, wrapped or not, is on the screen in rows of
        which one was drawn since the last wait."""
        cells = [(char, row) for row, line in enumerate(self.screen.display) for char in line if not char.isspace()]
        shown, wanted = "".join(char for char, _ in cells), "".join(text.split())
        at = shown.find(wanted)
        while at >= 0:
            if self.screen.dirty.intersection(row for _, row in cells[at:at + len(wanted)]):
                return True
            at = shown.find(wanted, at + 1)
        return False

    def wait(self, text: str, timeout: float = 15) -> None:
        """Until the screen shows ``text``, drawn since the last wait."""
        deadline = time.monotonic() + timeout
        while not self._shows(text):
            if time.monotonic() > deadline:
                raise AssertionError(f"{text!r} was not drawn; the screen:\n" + "\n".join(self.screen.display))
            with contextlib.suppress(pexpect.TIMEOUT):
                self.stream.feed(self.repl.read_nonblocking(65536, timeout=0.2))
        self.screen.dirty.clear()


@pytest.mark.parametrize("jailed", [False, pytest.param(True, marks=needs_bwrap)])
def test_benchmark_window_keeps_the_original_chat_live(tmp_path, jailed):
    seen = []
    requests = Queue()
    release = threading.Event()

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = body["messages"]
            prompt = messages[-1]["content"]
            seen.append((body, self.headers.get("Authorization")))
            requests.put(messages)
            if "CASE-ONE" in prompt:
                release.wait(timeout=20)
            frames = [
                {"index": 0, "delta": {"role": "assistant", "content": "offline reply"}, "finish_reason": None},
                {"index": 0, "delta": {}, "finish_reason": "stop"},
            ]
            chunks = [
                {"id": "offline", "object": "chat.completion.chunk", "created": 1,
                 "model": "offline", "choices": [frame]}
                for frame in frames
            ]
            payload = ("".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(payload)

        def log_message(self, *args):
            pass

    home = tmp_path / "profile"
    work = tmp_path / "work"
    work.mkdir()
    shadow = work / "js"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise AssertionError('workspace shadowed the benchmark worker')")
    for agent in ("defaultagent", "worker"):
        directory = home / "etc" / "agents" / agent
        directory.mkdir(parents=True)
        (directory / "agent.yaml").write_text("tools: []\n")
        (directory / "prompt.md").write_text(f"Fixture persona {agent}.")
    start = tmp_path / "start"
    start.mkdir()
    for root in (start, work):
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        local = root / ".js" / "etc" / "agents" / "suite"
        local.mkdir(parents=True)
        (local / "agent.yaml").write_text("tools: []\nmodel: persona-default\n")
        (local / "prompt.md").write_text(f"Persona from {root.name}.")
    suite = start / ".js" / "etc" / "agents" / "suite"
    (suite / "1-benchmark.md").write_text("---\nmax_tokens: 15\n---\nCASE-ONE !{sh pwd}")
    (suite / "2-benchmark.md").write_text("CASE-TWO !{sh pwd}")

    (work / ".js" / "etc" / "agents" / "suite" / "benchmark.md").write_text(
        f"TYPED !{{sh cat {tmp_path}/outside || echo hidden}}")
    (tmp_path / "outside").write_text("seen")

    def prompt():
        return requests.get(timeout=15)[-1]["content"]

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {key: value for key, value in os.environ.items() if not key.startswith("JS_")}
        env.update(HOME=str(tmp_path), JS_HOME=str(home), TERM="xterm-256color", NO_PROXY="127.0.0.1",
                   JS_PROVIDER="llama.cpp", JS_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
                   JS_MODEL="offline", JS_MODEL_CATALOG_AUTO_REFRESH="off",
                   JS_WINDOW_CLOSE="never", JS_BENCH_FRESH_DIR="benchmark")
        key = "sk-synthetic-inline" if jailed else "synthetic-generic"
        argv = ["-m", "js", "--session", "window-fixture", "-m", "explicit-model", "--max-out", "91"]
        if jailed:
            argv += ["-C", str(start), "-u", f"http://endpoint-model:{key}@127.0.0.1:{server.server_port}/v1"]
        else:
            env["JS_API_KEY"] = key
        with pexpect.spawn(sys.executable, argv,
                           cwd=start, env=env, encoding="utf-8", dimensions=(48, 120), timeout=15) as repl:
            drawn = Drawn(repl, 48, 120)
            try:
                repl.sendline("original-history")
                assert "original-history" in prompt()
                drawn.wait("offline reply")

                if jailed:
                    repl.sendline(f"/jail add {work}:rw")
                    access = repl_workspace_commands._access(jail.Bind(work, rw=True))
                    drawn.wait(msgs.ADD_DONE.words(path=work, access=access))
                repl.sendline(f"/cd {work}")
                drawn.wait(msgs.CD_DONE.words(path=work))

                # Selecting in slot 1 moves the original chat to slot 2.
                repl.sendline("/agent worker")
                drawn.wait(msgs.WINDOW_AGENT_SET.words(number=1, agent="worker"))
                repl.sendline("worker-turn")
                assert "worker-turn" in prompt()
                drawn.wait("offline reply")
                repl.sendline("/agent suite")
                first = prompt()
                assert "CASE-ONE" in first and str(work) in first
                assert "1-benchmark" in first
                body, authorization = seen[-1]
                assert body["model"] == "explicit-model"
                assert (body.get("max_completion_tokens") or body.get("max_tokens")) == 91
                assert authorization == f"Bearer {key}"
                assert "Persona from start." in body["messages"][0]["content"]
                child = next(proc for proc in psutil.Process(repl.pid).children()
                             if "js.repl_child" in proc.cmdline())
                assert key not in " ".join(child.cmdline())
                assert key not in child.environ().values()

                repl.sendline("/window new agent worker")
                drawn.wait(msgs.WINDOW_AGENT_SET.words(number=3, agent="worker"))
                repl.sendline("worker-during-suite")
                assert "worker-during-suite" in prompt()
                drawn.wait("offline reply")

                # The original chat can make requests while case one is blocked.
                repl.sendline("/window 2")
                repl.sendline("during-suite")
                main = requests.get(timeout=15)
                assert "during-suite" in main[-1]["content"]
                assert any("original-history" in str(message["content"]) for message in main[:-1])
                drawn.wait("offline reply")
                release.set()
                second = prompt()
                assert "CASE-TWO" in second and str(work) in second
                assert "2-benchmark" in second
                repl.sendline("/window 1")
                drawn.wait(msgs.WINDOW_BENCH_EXIT.words(agent="suite", code=0))

                # Reuse the finished slot and interrupt a second run mid-case.
                release.clear()
                repl.sendline("/agent suite")
                assert "CASE-ONE" in prompt()
                if jailed:
                    stopped = next(proc for proc in psutil.Process(repl.pid).children()
                                   if "js.repl_child" in proc.cmdline())
                    jail_root = home / paths.jail_private_root().relative_to(paths.home())
                    private = list(jail_root.glob(f"{stopped.pid}-*"))
                    assert private
                    stopped.suspend()
                repl.sendcontrol("c")
                drawn.wait(msgs.WINDOW_BENCH_CANCELLED.words(agent="suite"))
                if jailed:
                    assert not any(directory.exists() for directory in private)
                    assert list(jail_root.glob(f"{repl.pid}-*"))
                assert psutil.Process(repl.pid).cwd() == str(work)
                repl.sendline("/window 2")
                repl.sendline("after-cancel")
                after = requests.get(timeout=15)
                assert "after-cancel" in after[-1]["content"]
                assert any("original-history" in str(message["content"]) for message in after[:-1])
                drawn.wait("offline reply")

                # A command that starts a run has the chat's model of now, its cap, its key and its jail.
                repl.sendline("/set MODEL switched")
                drawn.wait("switched")
                repl.sendline("/bench suite -q")
                typed = prompt()
                assert "TYPED" in typed and ("hidden" in typed, "seen" in typed) == (jailed, not jailed)
                body, authorization = seen[-1]
                assert body["model"] == "switched"
                assert (body.get("max_completion_tokens") or body.get("max_tokens")) == 91
                assert authorization == f"Bearer {key}"
                drawn.wait("wall")
                repl.sendline(f"/bench suite -q -u http://other@127.0.0.1:{server.server_port}/other/v1")
                assert "TYPED" in prompt()
                assert seen[-1][0]["model"] == "other"
                assert key not in seen[-1][1]
                drawn.wait("wall")
                repl.sendline("exit")
                repl.expect(pexpect.EOF)
                repl.close()
                assert repl.exitstatus == 0
                assert requests.empty()
            finally:
                release.set()
        release.clear()
        # A REPL that is killed takes the run it started with it.
        with pexpect.spawn(sys.executable, argv, cwd=start, env=env, encoding="utf-8",
                           dimensions=(48, 120), timeout=15) as repl:
            try:
                repl.sendline("/agent suite")
                assert "CASE-ONE" in prompt()
                started = psutil.Process(repl.pid).children(recursive=True)
                assert any("js.repl_child" in proc.cmdline() for proc in started)
                repl.kill(signal.SIGKILL)
                assert not psutil.wait_procs(started, timeout=10)[1]
            finally:
                release.set()
                server.shutdown()
    sessions = list(home.rglob(paths.SESSION_FILE))
    assert sessions
    assert all(key not in session.read_text() for session in sessions)
    if jailed:
        benchmark_sessions = [session for session in sessions
                              if session_catalog.first_metadata(session).get("mode") == "bench"]
        assert benchmark_sessions
        for session in benchmark_sessions:
            assert session_catalog.first_metadata(session)["cwd"] == str(start)
            workspace = memory.last_workspace(session)
            assert workspace["root"] == str(start)
            assert workspace["binds"] == [f"{work}:rw"]


def test_a_suite_from_a_no_save_repl_saves_no_chat(tmp_path):
    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            frames = [
                {"index": 0, "delta": {"role": "assistant", "content": "offline reply"}, "finish_reason": None},
                {"index": 0, "delta": {}, "finish_reason": "stop"},
            ]
            chunks = [{"id": "offline", "object": "chat.completion.chunk", "created": 1,
                       "model": "offline", "choices": [frame]} for frame in frames]
            payload = ("".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(payload)

        def log_message(self, *args):
            pass

    home = tmp_path / "profile"
    default = home / "etc" / "agents" / "defaultagent"
    default.mkdir(parents=True)
    (default / "agent.yaml").write_text("tools: []\n")
    (default / "prompt.md").write_text("Fixture persona.")
    start = tmp_path / "start"
    start.mkdir()
    subprocess.run(["git", "init", "-q", str(start)], check=True)
    suite = start / ".js" / "etc" / "agents" / "suite"
    suite.mkdir(parents=True)
    (suite / "agent.yaml").write_text("tools: []\n")
    (suite / "prompt.md").write_text("Suite persona.")
    (suite / "1-benchmark.md").write_text("CASE-ONE")

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {key: value for key, value in os.environ.items() if not key.startswith("JS_")}
        env.update(HOME=str(tmp_path), JS_HOME=str(home), TERM="xterm-256color", NO_PROXY="127.0.0.1",
                   JS_PROVIDER="llama.cpp", JS_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
                   JS_MODEL="offline", JS_MODEL_CATALOG_AUTO_REFRESH="off", JS_WINDOW_CLOSE="never",
                   JS_API_KEY="synthetic")
        try:
            with pexpect.spawn(sys.executable, ["-m", "js", "--no-save"], cwd=start, env=env,
                               encoding="utf-8", dimensions=(48, 120), timeout=15) as repl:
                drawn = Drawn(repl, 48, 120)
                repl.sendline("/agent suite")
                drawn.wait(msgs.WINDOW_BENCH_EXIT.words(agent="suite", code=0))
                repl.sendline("exit")
                repl.expect(pexpect.EOF)
        finally:
            server.shutdown()
    assert list(home.rglob(paths.SESSION_FILE)) == []
