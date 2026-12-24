"""Drive a real `js` REPL in a pseudo-terminal, against a local server that
replays a recorded Anthropic SSE stream. Prints the chat's session.txt and
keeps the raw terminal bytes in screen.raw.

Use it to check what a change looks like on a real 24-bit full-screen
terminal without a human: startup banner, prompt, streamed markdown, the
status bar, exit. Every model request gets the same recorded reply.

Run from the repo root (the home is a fresh temporary directory, so no real
~/.js is read or written):

    uv run --extra test python defaults/lib/skills/js-repl-screen/examples/drive_repl_pty.py
    uv run --extra test python defaults/lib/skills/js-repl-screen/examples/drive_repl_pty.py \
        --rows 30 --cols 100 "/set TOOLS_DISPLAY 2" "hello"

Each argument is one line typed at the prompt. The driver waits one second
for local slash commands and waits for the fixture reply for prompts, including
absolute paths such as /usr/bin/python. `exit` is typed last.
"""

from __future__ import annotations

import argparse
import fcntl
import itertools
import json
import os
import pty
import queue
import re
import select
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path.cwd()
FIXTURE = REPO / "tests/fixtures/cpa_sonnet_stream.sse"
ESCAPES = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-Za-z]|\x1b[=>]")


def serve(stream: bytes, markers: queue.Queue[str]) -> ThreadingHTTPServer:
    before, stop, after = stream.rpartition(b"event: content_block_stop")
    if not stop:
        raise ValueError("fixture has no final content block")
    turns = itertools.count(1)

    class Replay(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            marker = f"JSREPLAY{next(turns)}END"
            markers.put(marker)
            event = {"type": "content_block_delta", "index": 1,
                     "delta": {"type": "text_delta", "text": "\n\n" + marker}}
            body = before + b"event: content_block_delta\ndata: " + json.dumps(event).encode() + b"\n\n" + stop + after
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Replay)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("lines", nargs="*", default=["replay"])
    parser.add_argument("--rows", type=int, default=40)
    parser.add_argument("--cols", type=int, default=120)
    args = parser.parse_args()

    markers = queue.Queue()
    server = serve(FIXTURE.read_bytes(), markers)
    home = Path(tempfile.mkdtemp(prefix="js-pty-"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("JS_")}
    env.update(HOME=str(home), TERM="xterm-256color", JS_PROVIDER="anthropic",
               JS_BASE_URL=f"http://127.0.0.1:{server.server_address[1]}",
               JS_API_KEY="fixture", JS_MODEL_CATALOG_AUTO_REFRESH="off")
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", args.rows, args.cols, 0, 0))
    child = subprocess.Popen(
        [sys.executable, "-m", "js", "--home", str(home / ".js"), "-m", "claude-sonnet-5-5"],
        stdin=slave, stdout=slave, stderr=slave, env=env, cwd=home, start_new_session=True)
    os.close(slave)
    drawn = bytearray()

    def pump(until: str | None = None, timeout: float = 30.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if until and until in ESCAPES.sub(b"", drawn).decode("utf-8", "replace"):
                return True
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    return False
                if not chunk:
                    return False
                drawn.extend(chunk)
            elif child.poll() is not None:
                return False
        return until is None

    try:
        print("prompt up:", pump(until="Model:", timeout=30))
        for line in args.lines:
            time.sleep(0.3)
            os.write(master, line.encode() + b"\r")
            # Slash input may finish locally or send a model request. Observe
            # the fixture server while draining the terminal during submission.
            deadline = time.monotonic() + (1 if line.startswith("/") else 60)
            marker = None
            while time.monotonic() < deadline:
                pump(timeout=0.1)
                try:
                    marker = markers.get_nowait()
                    break
                except queue.Empty:
                    if child.poll() is not None:
                        break
            if marker is None and line.startswith("/"):
                continue
            if marker is None or not pump(until=marker, timeout=60):
                raise TimeoutError(f"No complete fixture reply for {line!r}")
            print(f"answer to {line!r} on screen:", True)
        time.sleep(0.3)
        os.write(master, b"exit\r")
        pump(timeout=10)
        print("exit code:", child.wait(timeout=15))
    finally:
        if child.poll() is None:
            child.kill()
        os.close(master)
        server.shutdown()
    raw = home / "screen.raw"
    raw.write_bytes(drawn)
    print(f"raw terminal bytes: {len(drawn)} in {raw}")
    for text in sorted((home / ".js" / "var" / "sessions").rglob("session.txt")):
        print("==", text)
        print(text.read_text(encoding="utf-8"))
    print("home kept for inspection:", home)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
