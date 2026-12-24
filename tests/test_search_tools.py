from __future__ import annotations

import inspect
import io
import json
import subprocess
import urllib.error
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from js.capped_process import CappedProcessResult, truncation_marker
from js.toolkit import web_search
from js.toolkit.core import ToolContext


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


def _responses(monkeypatch: pytest.MonkeyPatch, *bodies: bytes) -> list[tuple[Any, float]]:
    pending = iter(bodies)
    calls: list[tuple[Any, float]] = []

    def fake_urlopen(request: Any, timeout: float, _opened: Any) -> _Response:
        calls.append((request, timeout))
        return _Response(next(pending))

    monkeypatch.setattr(web_search, "urlopen", fake_urlopen)
    return calls


def _browse_stub(monkeypatch: pytest.MonkeyPatch, run: Callable[..., CappedProcessResult]) -> None:
    monkeypatch.setattr(web_search, "resolve_binary", lambda _name: "/test/bin/obscura")
    """obscura's page is what ``run`` returns; it knows no status."""
    def obscura(argv: list[str], context: ToolContext, **options: object) -> CappedProcessResult:
        if "--file" in argv:
            return CappedProcessResult(1, b"", b"")
        return run(argv, **options)

    monkeypatch.setattr(web_search, "run_capped", obscura)


@pytest.mark.parametrize(
    ("handler", "key_name", "host"),
    [
        (web_search.serper_search, "SERPER_API_KEY", "google.serper.dev"),
        (web_search.docs_search, None, "context7.com"),
    ],
)
@pytest.mark.parametrize(
    ("body", "kind"),
    [(b'"quota exceeded"', "string"), (b"null", "null"), (b"[]", "array")],
)
def test_provider_root_response_must_be_an_object(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    handler: Callable[..., str],
    key_name: str | None,
    host: str,
    body: bytes,
    kind: str,
) -> None:
    keys = {key_name.lower(): "test-key"} if key_name is not None else {}
    _responses(monkeypatch, body)

    actual = handler("test query", context=ToolContext(cwd=tmp_path, **keys))

    assert actual.startswith("ERROR") and host in actual and kind in actual


@pytest.mark.parametrize(
    ("handler", "key_name", "body"),
    [
        (web_search.serper_search, "SERPER_API_KEY", b'{"organic":["bad hit"]}'),
        (web_search.docs_search, None, b'{"results":["bad hit"]}'),
    ],
)
def test_provider_result_entries_must_be_objects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    handler: Callable[..., str],
    key_name: str | None,
    body: bytes,
) -> None:
    keys = {key_name.lower(): "test-key"} if key_name is not None else {}
    _responses(monkeypatch, body)

    actual = handler("test query", context=ToolContext(cwd=tmp_path, **keys))

    assert actual.startswith("ERROR") and "1" in actual and "string" in actual


def test_provider_results_field_must_be_an_array(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _responses(monkeypatch, b'{"organic":"bad results"}')

    actual = web_search.serper_search("test query", context=ToolContext(cwd=tmp_path, serper_api_key="test-key"))

    assert actual.startswith("ERROR") and "array" in actual and "string" in actual


def test_serper_answer_box_must_be_an_object(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _responses(monkeypatch, b'{"answerBox":[],"organic":[]}')

    actual = web_search.serper_search("test query", context=ToolContext(cwd=tmp_path, serper_api_key="test-key"))

    assert actual.startswith("ERROR") and "answerBox" in actual and "array" in actual


@pytest.mark.parametrize(
    ("handler", "key_name"),
    [
        (web_search.serper_search, "SERPER_API_KEY"),
        (web_search.docs_search, None),
    ],
)
def test_required_search_text_rejects_whitespace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    handler: Callable[..., str],
    key_name: str | None,
) -> None:
    keys = {key_name.lower(): "test-key"} if key_name is not None else {}

    def unexpected_request(*_args: object, **_kwargs: object) -> Any:
        pytest.fail("whitespace-only input reached the HTTP client")

    monkeypatch.setattr(web_search, "urlopen", unexpected_request)

    actual = handler(" \t\n ", context=ToolContext(cwd=tmp_path, **keys))

    noun = "library" if handler is web_search.docs_search else "query"
    assert actual.startswith("ERROR") and noun in actual


_DEFAULT_NUM = inspect.signature(web_search.serper_search).parameters["num"].default


@pytest.mark.parametrize(
    ("handler", "key_name", "argument", "value", "expected"),
    [
        (web_search.serper_search, "SERPER_API_KEY", "num", 0, 1),
        (web_search.serper_search, "SERPER_API_KEY", "num", 100_000, 100),
        (web_search.serper_search, "SERPER_API_KEY", "num", 2.9, _DEFAULT_NUM),
    ],
)
def test_search_result_count_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    handler: Callable[..., str],
    key_name: str,
    argument: str,
    value: object,
    expected: int,
) -> None:
    calls = _responses(monkeypatch, b'{"organic":[]}')

    actual = handler("test query", **{argument: value}, context=ToolContext(cwd=tmp_path, **{key_name.lower(): "test-key"}))

    assert not actual.startswith("ERROR")
    payload = json.loads(calls[0][0].data)
    assert payload[argument] == expected


@pytest.mark.parametrize(("tokens", "expected"), [(100, "500"), (499, "500"), (500, "500")])
def test_docs_token_budget_clamps_to_minimum(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tokens: int,
    expected: str,
) -> None:
    calls = _responses(monkeypatch, b'{"results":[{"id":"/tiangolo/fastapi"}]}', b"routing docs")

    actual = web_search.docs_search("fastapi", topic="routing", tokens=tokens, context=ToolContext(cwd=tmp_path))

    assert "/tiangolo/fastapi" in actual and "routing docs" in actual
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[1][0].full_url).query)
    assert query["tokens"] == [expected]


def test_docs_search_rejects_a_hit_that_is_not_the_requested_library(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Live shape: the top hit shares one word (`real`) with the query but is a
    # different project.
    body = json.dumps(
        {
            "results": [
                {"id": "/llmstxt/notjustacar_llms_txt", "title": "Not Just a Car", "score": 434.9},
                {"id": "/xinntao/real-esrgan", "title": "Real-ESRGAN", "score": 323.7},
            ]
        }
    ).encode()
    calls = _responses(monkeypatch, body)

    actual = web_search.docs_search("not-a-real-library", context=ToolContext(cwd=tmp_path))

    assert "not-a-real-library" in actual
    assert "notjustacar" not in actual and "real-esrgan" not in actual
    assert len(calls) == 1


def test_docs_search_resolves_a_hit_named_after_the_query(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Live shape: the query is the hit's own project name, so it resolves.
    body = json.dumps(
        {"results": [{"id": "/tardy-org/zzz", "title": "Zzz", "score": 545.6, "trustScore": 5.9}]}
    ).encode()
    calls = _responses(monkeypatch, body, b"zzz docs")

    actual = web_search.docs_search("zzz", context=ToolContext(cwd=tmp_path))

    assert "/tardy-org/zzz" in actual and "zzz docs" in actual
    assert "/tardy-org/zzz" in calls[1][0].full_url


def test_docs_search_picks_the_best_relevant_hit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = json.dumps(
        {
            "results": [
                {"id": "/other/next", "title": "next", "score": 371.6},
                {"id": "/vercel/next.js", "title": "Next.js", "score": 1921.8, "trustScore": 10.0, "verified": True},
            ]
        }
    ).encode()
    calls = _responses(monkeypatch, body, b"next docs")

    actual = web_search.docs_search("next.js", context=ToolContext(cwd=tmp_path))

    assert "/vercel/next.js" in actual and "next docs" in actual
    assert "/vercel/next.js" in calls[1][0].full_url


def test_docs_empty_body_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _responses(monkeypatch, b'{"results":[{"id":"/tiangolo/fastapi"}]}', b" \n\t")

    actual = web_search.docs_search("fastapi", topic=" routing ", context=ToolContext(cwd=tmp_path))

    assert actual.startswith("ERROR") and "/tiangolo/fastapi" in actual and "routing" in actual
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[1][0].full_url).query)
    assert query["topic"] == ["routing"]


@pytest.mark.parametrize("status", [401, 403])
def test_docs_search_retries_rejected_key_without_authorization(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int,
) -> None:
    calls: list[Any] = []
    responses = iter(
        [
            (status, b'{"error":"invalid_api_key"}'),
            (200, b'{"results":[{"id":"/tiangolo/fastapi"}]}'),
            (status, b'{"error":"invalid_api_key"}'),
            (200, b"routing docs"),
        ]
    )

    def fake_urlopen(request: Any, timeout: float, _opened: Any) -> Any:
        calls.append(request)
        response_status, body = next(responses)
        if response_status in {401, 403}:
            raise urllib.error.HTTPError(
                request.full_url,
                response_status,
                "Unauthorized",
                {},
                io.BytesIO(body),
            )
        return _Response(body)

    monkeypatch.setattr(web_search, "urlopen", fake_urlopen)

    actual = web_search.docs_search("fastapi", context=ToolContext(cwd=tmp_path, context7_api_key="test-key"))

    assert "/tiangolo/fastapi" in actual and "routing docs" in actual
    assert [request.headers.get("Authorization") for request in calls] == [
        "Bearer test-key",
        None,
        "Bearer test-key",
        None,
    ]


def test_http_error_redacts_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key = "sk-live-ABC123"

    def fake_urlopen(request: Any, timeout: float, _opened: Any) -> Any:
        body = io.BytesIO(b'{"message":"Unauthorized: bad api key sk-live-ABC123"}')
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, body)

    monkeypatch.setattr(web_search, "urlopen", fake_urlopen)

    actual = web_search.serper_search("test query", context=ToolContext(cwd=tmp_path, paranoid_mode="on", serper_api_key=key))

    assert actual.startswith("ERROR") and "401" in actual and "google.serper.dev" in actual
    assert "Unauthorized: bad api key" in actual and key not in actual


@pytest.mark.parametrize(
    "url",
    [
        "http://172.17.0.1:8733/",
        "http://172.20.10.5/",
        "http://172.31.255.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[fd00::1]/",
    ],
)
def test_browse_allows_private_ip_literals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str) -> None:
    def run(argv: list[str], **_kwargs: object) -> CappedProcessResult:
        output = b"private literal allowed" if "--allow-private-network" in argv else b"private literal blocked"
        return CappedProcessResult(0, output, b"")

    _browse_stub(monkeypatch, run)

    actual = web_search.browse(url, context=ToolContext(cwd=tmp_path))

    assert actual == "private literal allowed"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost.127.0.0.1.nip.io:8733/",
        "http://safe.127.0.0.1.nip.io:8733/",
        "http://myserver.local/",
        "http://localhost:8733/",
    ],
)
def test_browse_retains_ssrf_guard_for_hostnames(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str) -> None:
    def run(argv: list[str], **_kwargs: object) -> CappedProcessResult:
        output = b"public hostname bypassed guard" if "--allow-private-network" in argv else b"public hostname retained guard"
        return CappedProcessResult(0, output, b"")

    _browse_stub(monkeypatch, run)

    actual = web_search.browse(url, context=ToolContext(cwd=tmp_path))

    assert actual == "public hostname retained guard"


def test_browse_timeout_reports_redacted_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def run(argv: list[str], **_kwargs: object) -> CappedProcessResult:
        raise subprocess.TimeoutExpired(argv, 15)

    _browse_stub(monkeypatch, run)
    url = "http://admin:hunter2@127.0.0.1:8733/slow?signature=secret-token"

    actual = web_search.browse(url, context=ToolContext(cwd=tmp_path, browse_timeout_s=15))

    assert "http://127.0.0.1:8733/slow" in actual
    assert "admin" not in actual
    assert "hunter2" not in actual
    assert "secret-token" not in actual


def test_browse_sets_obscura_timeout_below_process_backstop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def run(argv: list[str], **kwargs: object) -> CappedProcessResult:
        captured.update(argv=argv, **kwargs)
        return CappedProcessResult(0, b"partial page", b"")

    _browse_stub(monkeypatch, run)

    context = ToolContext(cwd=tmp_path, browse_timeout_s=15)
    actual = web_search.browse("https://example.com", context=context)

    assert actual == "partial page"
    assert captured == {
        "argv": [
            "/test/bin/obscura",
            "--stealth",
            "fetch",
            "--dump",
            "markdown",
            "--timeout",
            "14",
            "--wait",
            str(web_search._BROWSE_SETTLE_SECONDS),
            "https://example.com",
        ],
        "timeout": 15,
        "cwd": str(tmp_path),
        "cap": context.max_tool_result_bytes,
        "extra_ro": (Path("/test/bin"),),
    }


def test_browse_truncation_marker_fits_result_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cap = 128

    def run(_argv: list[str], **_kwargs: object) -> CappedProcessResult:
        return CappedProcessResult(0, b"x" * cap, b"", stdout_truncated=True)

    _browse_stub(monkeypatch, run)

    actual = web_search.browse("https://example.com", context=ToolContext(cwd=tmp_path, max_tool_result_bytes=cap))

    assert truncation_marker(cap, "TOOL_RESULT_MAX") in actual
    assert len(actual.encode()) == cap


def test_browse_original_preserves_valid_utf8_whitespace_and_line_endings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def run(_argv: list[str], **_kwargs: object) -> CappedProcessResult:
        return CappedProcessResult(0, b"  hello \r\n", b"")

    _browse_stub(monkeypatch, run)

    actual = web_search.browse(
        "https://example.com/padded.txt",
        dump="original",
        context=ToolContext(cwd=tmp_path),
    )

    assert actual == "  hello \r\n"


@pytest.mark.parametrize("dump", [" markdown ", "MARKDOWN", " Markdown\n"])
def test_browse_normalizes_dump(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dump: str) -> None:
    def run(argv: list[str], **_kwargs: object) -> CappedProcessResult:
        dumped = argv[argv.index("--dump") + 1]
        output = b"normalized markdown" if dumped == "markdown" else b"unnormalized dump"
        return CappedProcessResult(0, output, b"")

    _browse_stub(monkeypatch, run)

    actual = web_search.browse("https://example.com", dump=dump, context=ToolContext(cwd=tmp_path))

    assert actual == "normalized markdown"


def test_browse_screenshot_replaces_a_file(monkeypatch, tmp_path):
    target = tmp_path / "screenshot.png"
    target.write_bytes(b"original screenshot bytes")
    context = ToolContext(cwd=tmp_path)

    def run(argv, **_kwargs):
        Path(argv[argv.index("--screenshot") + 1]).write_bytes(b"new screenshot bytes")
        return CappedProcessResult(0, b"", b"")

    _browse_stub(monkeypatch, run)

    result = web_search.browse("https://example.test/", screenshot=str(target), context=context)
    assert not result.startswith("ERROR"), result
    assert target.read_bytes() == b"new screenshot bytes"


def test_registered_serper_key_reaches_request(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from js import turn_settings

    calls = _responses(monkeypatch, b'{"organic":[]}')
    context = ToolContext(cwd=tmp_path)
    turn_settings.install(context, SimpleNamespace(**turn_settings.project({"SERPER_API_KEY": "configured-key"})))
    web_search.serper_search("query", context=context)
    assert calls[0][0].get_header("X-api-key") == "configured-key"



@pytest.mark.parametrize("failure", ["http", "transport"])
@pytest.mark.parametrize("paranoid_mode", ["on", "off"])
def test_search_error_hides_the_key_from_the_model_in_every_mode(monkeypatch, tmp_path, failure, paranoid_mode):
    key = "sk-boundary-" + "SECRET" * 7
    detail = "x" * 190 + key

    def fail(request, timeout, _opened):
        if failure == "http":
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(detail.encode()))
        raise OSError(detail)

    monkeypatch.setattr(web_search, "urlopen", fail)
    result = web_search.serper_search("test", context=ToolContext(cwd=tmp_path, paranoid_mode=paranoid_mode, serper_api_key=key))
    assert "sk-boundar" not in result


_LONG = "é" * 400
# Per search tool: its key setting, and the replies that make its result long.
_LONG_REPLIES: dict[str, tuple[str | None, tuple[bytes, ...]]] = {
    "serper_search": ("SERPER_API_KEY", (json.dumps(
        {"organic": [{"title": "t", "link": "https://x.test", "snippet": _LONG}]}).encode(),)),
    "docs_search": (None, (json.dumps(
        {"results": [{"id": "/tardy-org/zzz", "title": "Zzz"}]}).encode(), _LONG.encode())),
}


@pytest.mark.parametrize("name", sorted(_LONG_REPLIES))
def test_a_long_search_result_is_cut_by_bytes_to_the_result_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    key_name, replies = _LONG_REPLIES[name]
    keys = {key_name.lower(): "test-key"} if key_name is not None else {}
    _responses(monkeypatch, *replies)

    actual = getattr(web_search, name)("zzz", context=ToolContext(cwd=tmp_path, max_tool_result_bytes=300, **keys))

    assert len(actual.encode("utf-8")) <= 300
    assert "TOOL_RESULT_MAX" in actual
