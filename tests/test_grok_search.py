from __future__ import annotations

import asyncio
import functools
import io
import json
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from task_loop import until

from js import model_roles, runtime, tool_calls, tool_errors, turn_dispatch
from js.config import Config
from js.logins import Login
from js.toolkit import web_search
from js.toolkit.core import ToolContext
from js.toolkit.registry import _registry_from_tools

_LISTED = "grok-4.7"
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


def _logins(monkeypatch: pytest.MonkeyPatch, **servers: str) -> None:
    """Saved logins by name, each with its server's URL, and no lookup made yet."""
    saved = {name: Login(name, shape_provider_id="openai-completions", provider_base_url=url, provider_api_key=f"{name}-key")
             for name, url in servers.items()}
    monkeypatch.setattr(web_search._logins, "load_logins", lambda: dict(saved))
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.setattr(web_search, "_grok_lookup", functools.cache(web_search.GrokLookup))


def _servers(monkeypatch: pytest.MonkeyPatch, lists: dict[str, list[str]], answers: dict[str, Any]) -> list[Any]:
    """The hosts of ``lists`` with the models each lists and what each
    ``answers`` a search with (an int: that HTTP error); returns the searches."""
    _logins(monkeypatch, **{host: f"http://{host}.test" for host in lists})
    searches: list[Any] = []

    def fake_urlopen(request: Any, timeout: float, _opened: Any) -> _Response:
        host = request.host.removesuffix(".test")
        if request.full_url.endswith("/v1/models"):
            return _Response(json.dumps({"data": [{"id": model} for model in lists[host]]}).encode())
        searches.append(request)
        status, body = answers[host]
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "", {}, io.BytesIO(json.dumps(body).encode()))
        return _Response(json.dumps(body).encode())

    monkeypatch.setattr(web_search, "urlopen", fake_urlopen)
    return searches


def _offered(context: ToolContext) -> bool:
    web_search.grok_lookup(context).settle()
    return "grok_search" in _registry_from_tools(web_search.tools()).runnable(context)[0].by_name


def test_a_search_goes_to_whichever_login_lists_the_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    searches = _servers(monkeypatch, {"plain": ["grok-4"], "box": [_LISTED]}, {"box": (200, _REPLY)})
    context = ToolContext(cwd=tmp_path, grok_search_model=_LISTED)
    web_search.grok_lookup(context).heard.wait(5)

    assert _offered(context)
    result = web_search.grok_search("latest rich release?", excluded_domains=["reddit.com"], context=context)

    request, = searches
    assert request.full_url == "http://box.test/v1/responses"
    assert request.get_header("Authorization") == "Bearer box-key"
    assert json.loads(request.data) == {
        "model": _LISTED,
        "input": "latest rich release?",
        "tools": [{"type": "web_search", "filters": {"excluded_domains": ["reddit.com"]}}, {"type": "x_search"}],
    }
    assert result.count("https://github.com/Textualize/rich/releases") == 1
    assert "v14.2.0" in result and "https://pypi.org/project/rich/" in result


def test_the_tools_of_a_chat_stay_as_its_first_lookup_left_them(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lists = {"box": ["gpt-6-luna"]}
    _servers(monkeypatch, lists, {})
    web_search.grok_lookup(ToolContext(cwd=tmp_path, grok_search_model=_LISTED)).heard.wait(5)
    assert not _offered(ToolContext(cwd=tmp_path, grok_search_model=_LISTED))
    lists["box"] = [_LISTED]
    assert not _offered(ToolContext(cwd=tmp_path, grok_search_model=_LISTED))


def test_only_a_login_known_for_its_grok_is_waited_for(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lists, wakes = {"asleep": [_LISTED]}, threading.Event()
    _servers(monkeypatch, lists, {})
    answer = web_search.urlopen
    monkeypatch.setattr(web_search, "urlopen", lambda *given: wakes.wait(5) and answer(*given))

    monkeypatch.setattr(model_roles, "cached_lists", lambda: {"asleep": ["gpt-6-luna"]})
    first = ToolContext(cwd=tmp_path, grok_search_model=_LISTED)
    assert not _offered(first) and not wakes.is_set()
    wakes.set()
    # Its late list changes nothing in this chat, and the next one knows whom to wait for.
    until(lambda: web_search._grok_known()[1] == {"asleep"}, "the late list to be kept")
    assert not _offered(first)
    wakes.clear()
    threading.Timer(0.6, wakes.set).start()
    assert _offered(ToolContext(cwd=tmp_path, grok_search_model=_LISTED, user_agent="another chat"))


def test_a_search_the_reply_lists_counts_without_a_count_or_a_link(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    found = {"type": "message", "content": [{"type": "output_text", "text": "Nothing was published on it."}]}
    _servers(monkeypatch, {"box": [_LISTED]}, {"box": (200, {"output": [{"type": "web_search_call"}, found]})})
    assert web_search.grok_search("anything", context=ToolContext(cwd=tmp_path, grok_search_model=_LISTED)) == "Nothing was published on it."


_FROM_MEMORY = {"output": [{"type": "web_search_call", "status": "failed"}, {"type": "message", "content": [{"type": "output_text", "text": "From memory."}]}],
                "usage": {"num_server_side_tools_used": 0}}


@pytest.mark.parametrize(("answer", "broken"), [
    ((401, {"error": "Invalid API key"}), "the proxy"),
    ((503, {"error": {"message": "no auth available (providers=xai)", "code": "auth_unavailable"}}), "the Grok login"),
    ((400, {"error": {"message": "unknown provider", "code": "model_not_found"}}), "the model"),
    ((200, _FROM_MEMORY), "the model"),
])
def test_a_failed_search_names_what_broke_and_the_fallback_answers(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: tuple[int, dict], broken: str) -> None:
    answers = {"one": answer, "two": answer}
    _servers(monkeypatch, {"one": ["grok-a"], "two": ["grok-b"]}, answers)
    roles = {"search": {"model": "no/such", "fallback": ["one/grok-a", "two/grok-b"]}}
    context = ToolContext(cwd=tmp_path, grok_search_model="search", config=Config(model="m", settings={"MODEL_ROLES": roles}))

    result = web_search.grok_search("anything", context=context)
    assert result.startswith(f"ERROR: {broken}") and "From memory." not in result
    answers["two"] = 200, _REPLY
    assert "v14.2.0" in web_search.grok_search("anything", context=context)


@pytest.mark.parametrize("setting", ["grok-4.7", "grok", "xai/grok-4.7"])
@pytest.mark.parametrize("paid", ["saved", "in the environment"])
def test_xais_own_paid_api_is_asked_only_by_its_name(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setting: str, paid: str) -> None:
    logins = {"box": "http://box.test"} | ({"xai": "https://api.x.ai/v1"} if paid == "saved" else {})
    asked: list[str] = []

    def fake_urlopen(request: Any, timeout: float, _opened: Any) -> _Response:
        asked.append(request.host)
        if request.full_url.endswith("/v1/models"):
            return _Response(json.dumps({"data": [{"id": "grok-4.7"}]}).encode())
        if request.host == "box.test":
            raise urllib.error.HTTPError(request.full_url, 502, "", {}, io.BytesIO(b"bad gateway"))
        return _Response(json.dumps(_REPLY).encode())

    _logins(monkeypatch, **logins)
    if paid != "saved":
        monkeypatch.setenv("XAI_API_KEY", "made-up")
    monkeypatch.setattr(model_roles, "cached_lists", lambda *login: {name: ["grok-4.7"] for name in logins})
    monkeypatch.setattr(web_search, "urlopen", fake_urlopen)
    context = ToolContext(cwd=tmp_path, grok_search_model=setting)

    assert _offered(context)
    result = web_search.grok_search("anything", context=context)
    if setting.startswith("xai/"):
        assert "v14.2.0" in result
    else:
        assert "502" in result and set(asked) == {"box.test"}


def test_a_model_only_xais_own_api_could_have_says_how_to_name_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _logins(monkeypatch, xai="https://api.x.ai/v1")
    monkeypatch.setattr(web_search, "urlopen", lambda *given: pytest.fail("a request went out"))
    refused = web_search.grok_search("anything", context=ToolContext(cwd=tmp_path, grok_search_model="grok-4.7"))
    assert refused.startswith("ERROR") and "xai/MODEL" in refused


def test_cancelling_the_turn_aborts_a_grok_search_waiting_on_its_answer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    asked, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"data": [{"id": _LISTED}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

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
    _logins(monkeypatch, box=f"http://127.0.0.1:{port}")
    context = ToolContext(cwd=tmp_path, grok_search_model=_LISTED)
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
