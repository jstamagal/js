"""Drive a real REPL and benchmark process against a loopback model."""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue

import pexpect


def test_benchmark_window_keeps_the_original_chat_live(tmp_path):
    requests = Queue()
    release = threading.Event()

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = body["messages"]
            prompt = messages[-1]["content"]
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
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    home = tmp_path / "profile"
    work = tmp_path / "work"
    work.mkdir()
    for agent in ("defaultagent", "worker", "suite"):
        directory = home / "etc" / "agents" / agent
        directory.mkdir(parents=True)
        (directory / "agent.yaml").write_text("tools: []\n")
        (directory / "prompt.md").write_text(f"Fixture persona {agent}.")
    suite = home / "etc" / "agents" / "suite"
    (suite / "1-benchmark.md").write_text("CASE-ONE !{sh pwd}")
    (suite / "2-benchmark.md").write_text("CASE-TWO !{sh pwd}")

    def prompt():
        return requests.get(timeout=15)[-1]["content"]

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {key: value for key, value in os.environ.items() if not key.startswith("JS_")}
        env.update(HOME=str(tmp_path), JS_HOME=str(home), TERM="xterm-256color", NO_PROXY="127.0.0.1",
                   JS_PROVIDER="llama.cpp", JS_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
                   JS_API_KEY="fixture", JS_MODEL="offline", JS_MODEL_CATALOG_AUTO_REFRESH="off",
                   JS_WINDOW_CLOSE="never", JS_BENCH_FRESH_DIR="benchmark")
        with pexpect.spawn(sys.executable, ["-m", "js", "--session", "window-fixture"],
                           cwd=tmp_path, env=env, encoding="utf-8", dimensions=(48, 120), timeout=15) as repl:
            try:
                repl.sendline("original-history")
                assert "original-history" in prompt()
                repl.expect_exact("offline reply")

                repl.sendline(f"/cd {work}")
                repl.expect_exact("Working directory:")

                # Selecting in slot 1 moves the original chat to slot 2.
                repl.sendline("/agent worker")
                repl.expect_exact("the next line starts a new conversation")
                repl.sendline("worker-turn")
                assert "worker-turn" in prompt()
                repl.expect_exact("offline reply")
                repl.sendline("/agent suite")
                first = prompt()
                assert "CASE-ONE" in first and str(work) in first
                assert "1-benchmark" in first

                repl.sendline("/window new agent worker")
                repl.expect_exact("the next line starts a new conversation")
                repl.sendline("worker-during-suite")
                assert "worker-during-suite" in prompt()
                repl.expect_exact("offline reply")

                # The original chat can make requests while case one is blocked.
                repl.sendline("/window 2")
                repl.sendline("during-suite")
                main = requests.get(timeout=15)
                assert "during-suite" in main[-1]["content"]
                assert any("original-history" in str(message["content"]) for message in main[:-1])
                repl.expect_exact("offline reply")
                release.set()
                second = prompt()
                assert "CASE-TWO" in second and str(work) in second
                assert "2-benchmark" in second
                repl.sendline("/window 1")
                repl.expect_exact("exited with status 0")

                # Reuse the finished slot and interrupt a second run mid-case.
                release.clear()
                repl.sendline("/agent suite")
                assert "CASE-ONE" in prompt()
                repl.sendcontrol("c")
                repl.expect_exact("benchmark suite cancelled")
                repl.sendline("/window 2")
                repl.sendline("/cd")
                repl.expect_exact(str(work))
                repl.sendline("after-cancel")
                after = requests.get(timeout=15)
                assert "after-cancel" in after[-1]["content"]
                assert any("original-history" in str(message["content"]) for message in after[:-1])
                repl.expect_exact("offline reply")
                repl.sendline("exit")
                repl.expect(pexpect.EOF)
                repl.close()
                assert repl.exitstatus == 0
                assert requests.empty()
            finally:
                release.set()
                server.shutdown()
