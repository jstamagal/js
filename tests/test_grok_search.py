from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from js import logins
from js.logins import Login
from js.toolkit import web_search
from js.toolkit.core import ToolContext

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

    def fake_urlopen(request: Any, timeout: float) -> _Response:
        calls.append((request, timeout))
        return _Response(json.dumps(_REPLY).encode())

    monkeypatch.setattr(web_search.urllib.request, "urlopen", fake_urlopen)
    context = ToolContext(cwd=tmp_path)

    result = web_search.grok_search("latest rich release?", excluded_domains=["reddit.com"], context=context)

    (request, timeout), = calls
    assert request.full_url == "http://proxy.test:8317/v1/responses"
    assert request.get_header("Authorization") == "Bearer cpa-key"
    assert json.loads(request.data) == {
        "model": context.grok_search_model,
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
    context = ToolContext(cwd=tmp_path)

    assert web_search.grok_search("anything", context=context).startswith("ERROR: the cpa login is not set")
    assert web_search.missing_api_key("grok_search", context) == "the cpa login"


def test_cliproxyapi_is_told_by_its_root_message(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([{"message": "CLI Proxy API Server", "endpoints": []}, {"message": "hello"}])
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: _Response(json.dumps(next(answers)).encode()))

    assert logins.cliproxyapi_problem("http://proxy.test:8317/v1") == ""
    assert "is not a CLIProxyAPI endpoint" in logins.cliproxyapi_problem("http://other.test")
