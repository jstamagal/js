from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from js import logins, runtime, tool_calls, tool_errors, turn_dispatch
from js.logins import Login
from js.toolkit import web_search
from js.toolkit.core import ToolContext
from js.toolkit.registry import _registry_from_tools

_REPLY = {
    "status": "completed",
    "usage": {"num_server_side_tools_used": 3},
    "output": [
        {"type": "web_search_call", "status": "completed"},
        {"type": "message", "content": [{
            "type": "output_text",
            "text": "The latest rich release is v14.2.0.",
            "annotations": [
                {"type": "url_citation", "url": "https://github.com/Textualize/rich/releases"},
                {"type": "url_citation", "url": "https://github.com/Textualize/rich/releases"},
                {"type": "url_citation", "url": "https://pypi.org/project/rich/"},
            ],
        }]},
    ],
}


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


def _cpa(monkeypatch: pytest.MonkeyPatch, saved: dict[str, Login]) -> None:
    monkeypatch.setattr(web_search._logins, "load_logins", lambda: dict(saved))


def test_grok_search_posts_the_question_through_the_cpa_login(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _cpa(monkeypatch, {"cpa": Login("cpa", provider_base_url="http://proxy.test:8317", provider_api_key="cpa-key")})
    calls: list[tuple[Any, float]] = []

    def fake_urlopen(request: Any, timeout: float, _opened: Any) -> _Response:
        calls.append((request, timeout))
        return _Response(json.dumps(_REPLY).encode())

    monkeypatch.setattr(web_search, "urlopen", fake_urlopen)
    context = ToolContext(cwd=tmp_path, grok_search_model="grok-4.7")

    result = web_search.grok_search("latest rich release?", excluded_domains=["reddit.com"], context=context)

    (request, timeout), = calls
    assert request.full_url == "http://proxy.test:8317/v1/responses"
    assert request.get_header("Authorization") == "Bearer cpa-key"
    assert json.loads(request.data) == {
        "model": "grok-4.7",
        "input": "latest rich release?",
        "tools": [{"type": "web_search", "filters": {"excluded_domains": ["reddit.com"]}}, {"type": "x_search"}],
    }
    assert timeout == context.grok_search_timeout
    assert "v14.2.0" in result
    assert result.count("https://github.com/Textualize/rich/releases") == 1
    assert "https://pypi.org/project/rich/" in result
    assert web_search.missing_api_key("grok_search", context) is None


def test_grok_search_without_the_cpa_login_is_an_error_and_off_the_surface(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _cpa(monkeypatch, {})
    context = ToolContext(cwd=tmp_path, grok_search_model="grok-4.7")

    refused = web_search.grok_search("anything", context=context)
    assert refused.startswith("ERROR") and "cpa" in refused
    assert "cpa" in (web_search.missing_api_key("grok_search", context) or "")


def test_cliproxyapi_is_told_by_its_root_message(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([{"message": "CLI Proxy API Server", "endpoints": []}, {"message": "hello"}])
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: _Response(json.dumps(next(answers)).encode()))

    assert logins.cliproxyapi_problem("http://proxy.test:8317/v1") == ""
    assert "http://other.test" in logins.cliproxyapi_problem("http://other.test")


def test_cancelling_the_turn_aborts_a_grok_search_waiting_on_its_answer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    asked, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            asked.set()
            release.wait(30)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    _cpa(monkeypatch, {"cpa": Login("cpa", provider_base_url=f"http://127.0.0.1:{port}", provider_api_key="cpa-key")})
    context = ToolContext(cwd=tmp_path, grok_search_model="grok-4.7")
    progress = turn_dispatch.DispatchProgress()

    async def drive() -> float:
        task = asyncio.create_task(turn_dispatch.dispatch_batch(
            [tool_calls.PendingToolCall("1", "grok_search", [json.dumps({"question": "anything"})])],
            runtime.Telemetry(), 0, False, tool_errors.ToolErrorTracker(),
            _registry_from_tools(web_search.tools()), context, asyncio.get_running_loop(), progress,
        ))
        assert await asyncio.to_thread(asked.wait, 10), "grok_search never reached the server"
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - started

    try:
        assert asyncio.run(drive()) < 2
    finally:
        release.set()
        server.shutdown()
        server.server_close()
    [(_call, _args, result)] = progress.records.values()
    assert str(result).startswith("ERROR")
    assert context.stops.waiting_on() == []
