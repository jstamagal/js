"""Offline regressions for fetch's unsaved-response limits."""

from __future__ import annotations

import contextlib
import http.server
import sys
import threading
import time
from collections.abc import Iterator

import pytest

from js.toolkit import ToolContext, fetch


class _LimitHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
        if self.path == "/large.txt":
            size = fetch._DOWNLOAD_MAX_BYTES + 1
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            chunk = b"x" * (1024 * 1024)
            remaining = size
            while remaining:
                part = chunk[:remaining]
                self.wfile.write(part)
                remaining -= len(part)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        for _ in range(20):
            self.wfile.write(b"x")
            self.wfile.flush()
            time.sleep(0.1)

    def log_message(self, _format: str, *_args: object) -> None:
        pass


class _LimitServer(http.server.ThreadingHTTPServer):
    # fetch hangs up mid-body on purpose; server_close joins the handler
    # threads so their writes end inside the test that started them
    daemon_threads = False

    def handle_error(self, request, client_address) -> None:
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


@contextlib.contextmanager
def _server() -> Iterator[str]:
    server = _LimitServer(("127.0.0.1", 0), _LimitHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture(autouse=True)
def _use_urllib_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "resolve_binary", lambda _name: None)


def test_large_unsaved_text_names_inline_ceiling_and_save_workaround(tmp_path) -> None:
    with _server() as base_url:
        actual = fetch.fetch(
            f"{base_url}/large.txt",
            context=ToolContext(cwd=tmp_path, fetch_timeout_s=10),
        )

    assert actual == (
        f"ERROR: response exceeds {fetch._DOWNLOAD_MAX_BYTES} byte inline read limit; "
        "use save= to stream the full response to disk"
    )


def test_drip_feed_is_bounded_by_the_whole_request_budget(tmp_path) -> None:
    with _server() as base_url:
        started = time.monotonic()
        actual = fetch.fetch(
            f"{base_url}/drip",
            context=ToolContext(cwd=tmp_path, fetch_timeout_s=1, download_timeout_s=1),
        )
        elapsed = time.monotonic() - started

    host = base_url.removeprefix("http://")
    assert actual == f"ERROR: timed out: {host} was not done sending after 1 s (FETCH_TIMEOUT)"
    assert elapsed < 1.5