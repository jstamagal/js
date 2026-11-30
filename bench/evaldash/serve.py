"""Eval dashboard server: follows a run directory and serves the page.

    uv run python bench/evaldash/serve.py RUN_DIR [--port 8790] [--host 127.0.0.1]
    uv run python bench/evaldash/serve.py            # a sample run, written live into results/

It only reads what the eval terminal and the rig write (`adapter.py` knows
their formats). It lowers its own priority to nice 19 and, with `--cpus`,
keeps to the CPUs given, so it can stay off the cores a run measures on.

Routes:
    /                 the dashboard
    /events           server-sent events: every normalized event, then new ones
    /api/events       every normalized event so far, as JSON (replay, export)
    /api/info         the run directory, whether it ended, the video if made
    /files/<path>     a file inside the run directory (screenshots)
    /video.mp4        the run's exported video (`export.py` writes it)
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from evaldash import adapter  # noqa: E402

STATIC = HERE / "static"
RESULTS = HERE / "results"
VIDEO_FILE = "dashboard.mp4"
DEFAULT_PORT = 8790
POLL_S = 0.1
KEEPALIVE_S = 15.0


class Follower:
    """Reads what has been appended to a run's files since the last poll."""

    def __init__(self, run: adapter.Run) -> None:
        self.run = run
        self.offsets: dict[Path, int] = {}
        self.partial: dict[Path, bytes] = {}
        self.end_t: float | None = None

    def poll(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        updated_cells: set[str] = set()
        for path, cell in adapter.discover(self.run.run_dir):
            offset = self.offsets.get(path, 0)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size < offset:  # truncated or replaced: read it again
                offset = 0
                self.partial.pop(path, None)
            if size == offset:
                continue
            try:
                with path.open("rb") as fh:
                    fh.seek(offset)
                    data = fh.read(size - offset)
            except OSError:
                continue
            self.offsets[path] = offset + len(data)
            data = self.partial.pop(path, b"") + data
            *lines, rest = data.split(b"\n")
            if rest:
                self.partial[path] = rest
            for line in lines:
                events.extend(self.run.feed_line(cell, line.decode("utf-8", errors="replace")))
                if cell is not None and cell in self.run.timelines:
                    updated_cells.add(cell)
        for event in events:
            if event["type"] == "end":
                self.end_t = event["t"]
                updated_cells.update(self.run.timelines)
        if self.end_t is not None:
            for cell in sorted(updated_cells):
                events.extend(self.run.timelines[cell].finish(self.end_t))
        return sorted(events, key=lambda event: event["t"])


class EventLog:
    """Every normalized event of the run, in arrival order; readers wait on it."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.ended = False
        self.cond = threading.Condition()

    def extend(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        with self.cond:
            self.events.extend(events)
            if any(e["type"] == "end" for e in events):
                self.ended = True
            self.cond.notify_all()

    def since(self, index: int, timeout: float) -> list[dict[str, Any]]:
        with self.cond:
            if len(self.events) <= index:
                self.cond.wait(timeout)
            return self.events[index:]


def read_run(run_dir: Path, slow_ms: float = 50.0) -> list[dict[str, Any]]:
    """Every event of a run as it stands now."""
    return Follower(adapter.Run(run_dir, slow_ms)).poll()


class Dashboard:
    """One run directory, its follower thread and its event log."""

    def __init__(self, run_dir: Path, slow_ms: float = 50.0, follow: bool = True) -> None:
        self.run_dir = run_dir.resolve()
        self.slow_ms = slow_ms
        self.log = EventLog()
        self.follower = Follower(adapter.Run(self.run_dir, slow_ms))
        self.stop = threading.Event()
        self.log.extend(self.follower.poll())
        self.thread = None
        if follow:
            self.thread = threading.Thread(target=self._follow, name="evaldash-follow", daemon=True)
            self.thread.start()

    def _follow(self) -> None:
        while not self.stop.wait(POLL_S):
            self.log.extend(self.follower.poll())

    def info(self) -> dict[str, Any]:
        video = self.run_dir / VIDEO_FILE
        return {
            "run_dir": str(self.run_dir), "slow_ms": self.slow_ms, "ended": self.log.ended,
            "events": len(self.log.events), "bad_lines": self.follower.run.bad_lines,
            "video": "/video.mp4" if video.exists() else None,
        }


def make_handler(dash: Dashboard) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "evaldash"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            if path in ("/", "/index.html"):
                self._file(STATIC / "index.html")
            elif path.startswith("/static/"):
                self._confined(STATIC, path[len("/static/"):])
            elif path == "/events":
                self._sse(url)
            elif path == "/api/events":
                with dash.log.cond:
                    events = list(dash.log.events)
                self._json({"info": dash.info(), "events": events})
            elif path == "/api/info":
                self._json(dash.info())
            elif path.startswith("/files/"):
                self._confined(dash.run_dir, path[len("/files/"):])
            elif path == "/video.mp4":
                self._file(dash.run_dir / VIDEO_FILE)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def _json(self, obj: Any) -> None:
            body = json.dumps(obj, separators=(",", ":")).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _confined(self, root: Path, rel: str) -> None:
            target = (root / unquote(rel)).resolve()
            if not target.is_relative_to(root.resolve()):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._file(target)

        def _file(self, target: Path) -> None:
            if not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            size = target.stat().st_size
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            start, end = 0, size - 1
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if match and (match[1] or match[2]):
                if match[1]:
                    start = int(match[1])
                    end = min(int(match[2]), size - 1) if match[2] else size - 1
                else:
                    start = max(0, size - int(match[2]))
                if start > end or start >= size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with target.open("rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(left, 1 << 16))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def _sse(self, url: Any) -> None:
            query = parse_qs(url.query)
            index = int(self.headers.get("Last-Event-ID") or query.get("from", ["0"])[0] or 0)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            last_write = time.monotonic()
            try:
                while not dash.stop.is_set():
                    events = dash.log.since(index, KEEPALIVE_S)
                    if events:
                        index += len(events)
                        payload = json.dumps(events, separators=(",", ":"))
                        self.wfile.write(f"id: {index}\ndata: {payload}\n\n".encode())
                        self.wfile.flush()
                        last_write = time.monotonic()
                    elif time.monotonic() - last_write >= KEEPALIVE_S:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_write = time.monotonic()
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def make_server(dash: Dashboard, host: str, port: int) -> ThreadingHTTPServer:
    """Bind `port`, or the next free one of the ten after it (0 picks any)."""
    last: OSError | None = None
    for candidate in [port] if port == 0 else range(port, port + 10):
        try:
            server = ThreadingHTTPServer((host, candidate), make_handler(dash))
        except OSError as exc:
            last = exc
            continue
        server.daemon_threads = True
        return server
    raise SystemExit(f"evaldash: no free port from {port}: {last}")


def url_of(server: ThreadingHTTPServer, host: str) -> str:
    shown = "127.0.0.1" if host in ("", "0.0.0.0") else host
    return f"http://{shown}:{server.server_address[1]}/"


def lower_priority(cpus: str | None) -> None:
    try:
        os.nice(19 - os.nice(0))
    except OSError:
        pass
    if cpus:
        os.sched_setaffinity(0, parse_cpus(cpus))


def parse_cpus(spec: str) -> set[int]:
    """`"0-3,8"` -> {0, 1, 2, 3, 8}, as taskset spells a CPU list."""
    out: set[int] = set()
    for part in spec.split(","):
        lo, _, hi = part.strip().partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run_dir", nargs="?", type=Path,
                    help="the run directory to follow; none writes a sample run live and follows it")
    ap.add_argument("--demo-speed", type=float, default=1.0, help="the sample run's speed")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--slow-ms", type=float, default=50.0, help="a key slower than this is flagged")
    ap.add_argument("--cpus", help="CPU list to keep to, as taskset spells it: 0-3,8")
    args = ap.parse_args(argv)
    lower_priority(args.cpus)

    run_dir = args.run_dir
    if run_dir is None:
        from evaldash import sample

        run_dir = RESULTS / time.strftime("sample-%Y%m%d-%H%M%S")
        threading.Thread(
            target=sample.write_live, args=(run_dir, args.demo_speed), daemon=True).start()
    elif not run_dir.is_dir():
        ap.error(f"not a directory: {run_dir}")

    dash = Dashboard(run_dir, args.slow_ms)
    server = make_server(dash, args.host, args.port)
    print(f"evaldash: {url_of(server, args.host)}  following {dash.run_dir}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        dash.stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
