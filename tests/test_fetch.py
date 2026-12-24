from __future__ import annotations

import hashlib
import io
import os
import re
import socket
import ssl
from pathlib import Path

import pytest

from js import media
from js.toolkit import ToolContext, fetch, shell

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtiny"


@pytest.fixture(autouse=True)
def _use_urllib_fallback(monkeypatch):
    monkeypatch.setattr(fetch, "resolve_binary", lambda _name: None)


class CaseInsensitiveHeaders(dict):
    def get(self, key, default=None):
        lowered = str(key).lower()
        for existing, value in self.items():
            if str(existing).lower() == lowered:
                return value
        return default


class FakeResponse:
    def __init__(self, data: bytes, headers: dict[str, str] | None = None):
        self.read = io.BytesIO(data).read
        self.headers = CaseInsensitiveHeaders(headers or {})

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<h1>H</h1><p>P</p>", "H\nP"),
        ("<p>A</p><p>B</p>", "A\n\nB"),
        ("<ul><li>A</li><li>B</li></ul>", "A\nB"),
        ("<table><tr><td>A</td><td>B</td></tr></table>", "A B"),
        ("<tr><td>A</td><td>B</td></tr>", "A B"),
        ("<div>A</div><div>B</div>", "A\nB"),
        ("<h2>A</h2><h2>B</h2>", "A\nB"),
        ("<blockquote>A</blockquote><p>B</p>", "A\nB"),
        ("<dl><dt>A</dt><dd>B</dd></dl>", "A\nB"),
        ("A<br>B", "A\nB"),
        ("<title>Example Domain</title><h1>Example Domain</h1>", "Example Domain\nExample Domain"),
    ],
)
def test_html_block_siblings_keep_their_boundary(tmp_path, html, expected):
    """The sweep that removes the remaining tags runs with an empty replacement,
    so a boundary the source expressed as a tag has to be turned into whitespace
    before it. Without that, `<h1>H</h1><p>P</p>` reads as `HP`."""
    page = tmp_path / "page.html"
    page.write_text(html, encoding="utf-8")
    assert fetch.fetch(page.as_uri(), context=ToolContext(cwd=tmp_path)) == expected


def test_file_url_html_defaults_to_readable_text_and_raw_can_keep_source(tmp_path):
    page = tmp_path / "page.html"
    page.write_text("<html><body><p>Hello<br>world</p></body></html>", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)

    assert fetch.fetch(page.as_uri(), context=context) == "Hello\nworld"
    assert "<p>Hello" in fetch.fetch(page.as_uri(), raw=True, context=context)


def test_file_url_text_response_spills_full_text_at_tool_result_limit(tmp_path, monkeypatch):
    source = tmp_path / "long.txt"
    source.write_text("abcdef", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    context = ToolContext(cwd=tmp_path, max_tool_result_bytes=4)

    result = fetch.fetch(source.as_uri(), context=context)

    pointer = re.search(r"the full text is at (.+) — read it", result)
    assert pointer is not None
    assert Path(pointer.group(1)).read_text(encoding="utf-8") == "abcdef"
    assert "TOOL_RESULT_MAX (4)" in result


def test_file_url_binary_returns_descriptor_instead_of_bytes(tmp_path):
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"\x00\x01abc")

    result = fetch.fetch(blob.as_uri(), context=ToolContext(cwd=tmp_path))

    assert result == "BINARY_RESPONSE content-type=application/octet-stream size=5 bytes"


def test_file_url_download_writes_to_resolved_path(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"download me")
    context = ToolContext(cwd=tmp_path)
    target = tmp_path / "downloads" / "out.bin"

    result = fetch.fetch(source.as_uri(), save="downloads/out.bin", context=context)

    assert target.read_bytes() == b"download me"
    assert result == (
        f"SAVED_RESPONSE path={target} size=11 bytes content-type=application/octet-stream"
    )


def test_file_url_download_is_guarded_by_the_configured_quota(tmp_path):
    """The ceiling is DOWNLOAD_MAX, not a compiled-in constant."""
    source = tmp_path / "too-big.bin"
    source.write_bytes(b"1234")
    context = ToolContext(cwd=tmp_path, max_download_bytes=3)

    result = fetch.fetch(source.as_uri(), save="out.bin", context=context)

    assert result == "ERROR: response exceeds 3 byte download limit"
    assert not (tmp_path / "out.bin").exists()


def test_file_url_image_uses_vision_marker_when_enabled_and_descriptor_when_disabled(tmp_path):
    image = tmp_path / "pixel.png"
    image.write_bytes(PNG_BYTES)

    marker = fetch.fetch(image.as_uri(), context=ToolContext(cwd=tmp_path, vision_enabled=True))
    descriptor = fetch.fetch(image.as_uri(), context=ToolContext(cwd=tmp_path))

    assert marker.startswith(media.IMAGE_RESULT_PREFIX)
    assert marker.split("\t", 3) == [
        "IMAGE_RESULT",
        str(image),
        "image/png",
        f"VISUAL_FILE {image} mime=image/png size={len(PNG_BYTES)} bytes",
    ]
    assert descriptor == f"IMAGE_RESPONSE content-type=image/png size={len(PNG_BYTES)} bytes"


def test_fetched_image_over_the_result_cap_is_sent_fitted(monkeypatch, tmp_path):
    """A fetched image larger than TOOL_RESULT_MAX, by file:// or HTTP, is
    sent as its copy fitted to 2000 x 2000, not described as truncated."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.frombytes("RGB", (3000, 400), os.urandom(3000 * 400 * 3)).save(buffer, format="PNG")
    data = buffer.getvalue()
    image = tmp_path / "wide.png"
    image.write_bytes(data)
    context = ToolContext(cwd=tmp_path, vision_enabled=True, max_tool_result_bytes=1024)
    monkeypatch.setattr(fetch, "urlopen",
                        lambda req, timeout, _opened: FakeResponse(data, {"Content-Type": "image/png"}))

    for url in (image.as_uri(), "https://example.com/wide.png"):
        prefix, sent_path, mime, stub = fetch.fetch(url, context=context).split("\t", 3)
        assert prefix == "IMAGE_RESULT" and mime == "image/png"
        with Image.open(sent_path) as sent:
            assert sent.size == (2000, 267)
        assert "3000x400" in stub and "2000x267" in stub
    assert image.read_bytes() == data


def test_http_request_builds_method_headers_and_json_body(monkeypatch, tmp_path):
    seen = {}

    def fake_urlopen(req, timeout, _opened=None):
        seen["req"] = req
        seen["timeout"] = timeout
        return FakeResponse(b'{"ok":true}', {"Content-Type": "application/json"})

    monkeypatch.setattr(fetch, "urlopen", fake_urlopen)
    context = ToolContext(cwd=tmp_path, fetch_timeout_s=7)

    result = fetch.fetch(
        "https://example.test/api",
        method="post",
        headers={"Authorization": "Bearer token", "User-Agent": "custom-agent"},
        json_body={"z": 1},
        context=context,
    )

    req = seen["req"]
    assert result == '{"ok":true}'
    assert seen["timeout"] == 7
    assert req.get_method() == "POST"
    assert req.data == b'{"z":1}'
    assert req.get_header("Authorization") == "Bearer token"
    assert req.get_header("User-agent") == "custom-agent"
    assert req.get_header("Content-type") == "application/json"


def test_http_request_accepts_header_list_and_raw_body(monkeypatch, tmp_path):
    seen = {}

    def fake_urlopen(req, timeout, _opened=None):
        seen["req"] = req
        return FakeResponse(b"accepted", {"Content-Type": "text/plain"})

    monkeypatch.setattr(fetch, "urlopen", fake_urlopen)

    result = fetch.fetch(
        "https://example.test/patch",
        method="PATCH",
        headers=["X-Test: yes"],
        body="raw body",
        context=ToolContext(cwd=tmp_path),
    )

    req = seen["req"]
    assert result == "accepted"
    assert req.get_method() == "PATCH"
    assert req.data == b"raw body"
    assert req.get_header("X-test") == "yes"
    assert req.get_header("User-agent") == "js-agent/0.1"


def test_http_html_preserves_actionable_markdown_links_and_plain_pages(monkeypatch, tmp_path):
    pages = iter(
        [
            FakeResponse(
                b'<p>Read <a href="../docs/start?mode=full&amp;lang=en">the docs</a> '
                b'and <a href="https://other.test/reference">reference</a>.</p>',
                {"Content-Type": "text/html; charset=utf-8"},
            ),
            FakeResponse(
                b"<p>A page with ordinary text.<br>Second line.</p>",
                {"Content-Type": "text/html"},
            ),
        ]
    )
    monkeypatch.setattr(fetch, "urlopen", lambda _req, timeout, _opened: next(pages))
    context = ToolContext(cwd=tmp_path)

    linked = fetch.fetch("https://example.test/guides/chapter/", context=context)
    plain = fetch.fetch("https://example.test/plain", context=context)

    assert linked == (
        "Read [the docs](https://example.test/guides/docs/start?mode=full&lang=en) "
        "and [reference](https://other.test/reference)."
    )
    assert plain == "A page with ordinary text.\nSecond line."


def test_http_text_over_cap_spills_full_response_using_standard_convention(
    monkeypatch, tmp_path
):
    body = "line of recoverable content\n" * 200
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        fetch,
        "urlopen",
        lambda _req, timeout, _opened: FakeResponse(body.encode(), {"Content-Type": "text/plain"}),
    )
    context = ToolContext(cwd=tmp_path, max_tool_result_bytes=1024)

    result = fetch.fetch("https://example.test/long", context=context)

    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    expected_path = tmp_path / ".js" / "tmp" / "tool-results" / f"result-{digest}.txt"
    pointer = re.search(r"the full text is at (.+) — read it", result)
    assert pointer is not None
    assert Path(pointer.group(1)) == expected_path
    assert expected_path.read_text(encoding="utf-8") == body
    assert result.startswith(body[:512])
    assert "TOOL_RESULT_MAX (1024)" in result


def test_http_binary_response_returns_descriptor(monkeypatch, tmp_path):
    def fake_urlopen(req, timeout, _opened=None):
        return FakeResponse(b"\x00BIN", {"Content-Type": "application/octet-stream"})

    monkeypatch.setattr(fetch, "urlopen", fake_urlopen)

    result = fetch.fetch("https://example.test/blob", context=ToolContext(cwd=tmp_path))

    assert result == "BINARY_RESPONSE content-type=application/octet-stream size=4 bytes"


def test_http_text_response_truncates_at_tool_result_limit(monkeypatch, tmp_path):
    def fake_urlopen(req, timeout, _opened=None):
        return FakeResponse(b"abcdef", {"Content-Type": "text/plain"})

    monkeypatch.setattr(fetch, "urlopen", fake_urlopen)
    monkeypatch.setenv("HOME", str(tmp_path))
    context = ToolContext(cwd=tmp_path, max_tool_result_bytes=4)

    result = fetch.fetch("https://example.test/text", context=context)

    pointer = re.search(r"the full text is at (.+) — read it", result)
    assert pointer is not None
    assert Path(pointer.group(1)).read_text(encoding="utf-8") == "abcdef"
    assert "TOOL_RESULT_MAX (4)" in result


def test_fetch_errors_return_error_strings_without_raising(monkeypatch, tmp_path):
    def fake_urlopen(req, timeout, _opened=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(fetch, "urlopen", fake_urlopen)
    context = ToolContext(cwd=tmp_path)

    assert fetch.fetch("https://example.test/fail", context=context) == "ERROR: RuntimeError: boom"
    assert fetch.fetch("https://example.test/fail") == "ERROR: missing ToolContext"
    assert fetch.fetch(
        "https://example.test/fail", headers=["not-a-header"], context=context
    ).startswith("ERROR: ")
    assert fetch.fetch(
        "https://example.test/fail", body="raw", json_body={"x": 1}, context=context
    ).startswith("ERROR: ")


def test_fetch_tool_schema_exposes_whole_hog_surface():
    tool = next(tool for tool in fetch.tools() if tool.name == "fetch")

    assert tool.required == ("url",)
    assert set(tool.params) == {
        "url",
        "raw",
        "method",
        "headers",
        "body",
        "json_body",
        "save",
    }


def test_shell_tool_schema_exposes_wait_and_job_actions():
    """The wait window and the poll/wait/kill actions must be declared, or a
    schema-enforcing provider can never reach a long-running job."""
    tool = next(tool for tool in shell.tools() if tool.name == "shell")

    assert tool.params["timeout"]["type"] == "integer"
    assert set(tool.params["action"]["enum"]) == {"run", "poll", "wait", "kill"}
    assert tool.params["handle"]["type"] == "string"
    assert "command" not in tool.required


def test_html_link_prefixed_attribute_does_not_hijack_the_real_href(tmp_path):
    page = tmp_path / "row.html"
    page.write_text(
        '<a class="row" data-href="/track?id=42" href="/articles/42">Read more</a>',
        encoding="utf-8",
    )
    context = ToolContext(cwd=tmp_path)

    assert "/articles/42" in fetch.fetch(page.as_uri(), context=context)
    assert "/track?id=42" not in fetch.fetch(page.as_uri(), context=context)


def test_file_url_refuses_a_non_regular_file_instead_of_reading_forever(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    context = ToolContext(cwd=tmp_path)

    result = fetch.fetch(f"file://{fifo}", context=context)

    assert result.startswith("ERROR: OSError")
    assert "not a regular file" in result


def test_file_url_read_is_bounded_by_the_hard_ceiling(tmp_path, monkeypatch):
    source = tmp_path / "big.txt"
    source.write_text("x" * 5000, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    context = ToolContext(cwd=tmp_path, max_tool_result_bytes=64)
    seen: list[int | None] = []
    real = fetch.read_regular_bytes
    monkeypatch.setattr(
        fetch,
        "read_regular_bytes",
        lambda path, limit=None: (seen.append(limit), real(path, limit))[1],
    )

    fetch.fetch(source.as_uri(), context=context)

    assert seen == [fetch._DOWNLOAD_MAX_BYTES + 1]


def test_file_url_refuses_a_file_past_the_hard_read_ceiling(tmp_path, monkeypatch):
    source = tmp_path / "huge.txt"
    source.write_text("y" * 500, encoding="utf-8")
    monkeypatch.setattr(fetch, "_DOWNLOAD_MAX_BYTES", 100)
    context = ToolContext(cwd=tmp_path)

    result = fetch.fetch(source.as_uri(), context=context)

    assert result == "ERROR: file exceeds 100 byte read limit; use save= or fs_read"


def test_a_save_streams_and_is_unlimited_by_default(tmp_path):
    """A download is bounded by disk, not by what fits in memory."""
    source = tmp_path / "big.bin"
    source.write_bytes(b"z" * (3 * 1024 * 1024))
    context = ToolContext(cwd=tmp_path)

    assert context.max_download_bytes == 0
    result = fetch.fetch(source.as_uri(), save="copy.bin", context=context)

    assert result.startswith(f"SAVED_RESPONSE path={tmp_path / 'copy.bin'} size={3 * 1024 * 1024} ")
    assert (tmp_path / "copy.bin").stat().st_size == 3 * 1024 * 1024


def test_a_configured_download_quota_is_enforced_and_leaves_no_partial(tmp_path):
    source = tmp_path / "big.bin"
    source.write_bytes(b"z" * (3 * 1024 * 1024))
    context = ToolContext(cwd=tmp_path, max_download_bytes=1024)

    result = fetch.fetch(source.as_uri(), save="copy.bin", context=context)

    assert result == "ERROR: response exceeds 1024 byte download limit"
    assert not (tmp_path / "copy.bin").exists()
    assert list(tmp_path.glob(".*js-partial*")) == []


def test_a_saved_download_gets_the_umask_mode(tmp_path):
    source = tmp_path / "page.txt"
    source.write_text("hello")
    previous = os.umask(0o022)
    try:
        result = fetch.fetch(source.as_uri(), save="out.txt", context=ToolContext(cwd=tmp_path))
    finally:
        os.umask(previous)

    assert result.startswith("SAVED_RESPONSE ")
    assert (tmp_path / "out.txt").stat().st_mode & 0o777 == 0o644


def test_an_http_save_streams_to_disk_instead_of_reading_the_body(monkeypatch, tmp_path):
    body = b"w" * (2 * 1024 * 1024)
    response = FakeResponse(body, {"Content-Type": "application/octet-stream"})
    reads = []
    response.read = lambda size=-1, read=response.read: reads.append(size) or read(size)
    monkeypatch.setattr(
        fetch, "urlopen", lambda _req, timeout, _opened: response
    )
    context = ToolContext(cwd=tmp_path)

    result = fetch.fetch("https://example.test/blob", save="blob.bin", context=context)

    assert result.startswith(f"SAVED_RESPONSE path={tmp_path / 'blob.bin'} size={len(body)} ")
    assert (tmp_path / "blob.bin").read_bytes() == body
    assert len(reads) > 2 and min(reads) > 0, "a stream reads in chunks; one read means it buffered"


def test_fetch_accepts_a_download_resolver(monkeypatch, tmp_path):
    selected = []
    transfers = []
    def resolve(name):
        selected.append(name)
        return "/assembly/aria2c"
    def download(binary, url, destination, **kwargs):
        transfers.append(binary)
        destination.write_bytes(b"payload")
    monkeypatch.setattr(fetch, "download_with_aria2", download)
    monkeypatch.setattr(fetch, "urlopen", lambda *_args: FakeResponse(b"", {"Content-Length": "4000000"}))
    result = fetch.fetch("https://example.test/file", save="file",
                               context=ToolContext(cwd=tmp_path), download_resolver=resolve)
    assert selected == [fetch.ARIA2_EXECUTABLE]
    assert transfers == ["/assembly/aria2c"]
    assert (tmp_path / "file").read_bytes() == b"payload"
    assert not result.startswith("ERROR")


def test_short_download_preserves_existing_target(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "urlopen", lambda *_args: FakeResponse(
        b"short body", {"Content-Length": "1000", "Content-Type": "application/octet-stream"}))
    target = tmp_path / "out.bin"
    target.write_bytes(b"previous complete download")
    result = fetch.fetch("https://example.test/short", save="out.bin", context=ToolContext(cwd=tmp_path))
    assert result.startswith("ERROR:")
    assert target.read_bytes() == b"previous complete download"
    assert not list(tmp_path.glob(".*.js-partial-*"))


@pytest.mark.parametrize("name", ["a.ts", "b.sh", "c.sql", "d.tex", "e.mts"])
def test_text_is_read_whatever_type_its_name_suggests(tmp_path, monkeypatch, name):
    """A .ts file is "video/mp2t" to mimetypes, a .sh file "application/x-sh"."""
    source = tmp_path / name
    source.write_text("let x = 1 // plain text")
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(fetch, "urlopen", lambda *_args: FakeResponse(
        source.read_bytes(), {"Content-Type": "application/x-sh"}))

    assert fetch.fetch(source.as_uri(), context=context) == "let x = 1 // plain text"
    assert fetch.fetch(f"https://example.test/{name}", context=context) == "let x = 1 // plain text"


def test_a_pdf_that_begins_with_plain_bytes_is_still_binary(tmp_path):
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n")
    result = fetch.fetch(source.as_uri(), context=ToolContext(cwd=tmp_path))
    assert result.startswith("BINARY_RESPONSE content-type=application/pdf ")


def test_text_past_the_inline_ceiling_is_refused_whatever_the_result_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "_DOWNLOAD_MAX_BYTES", 100)
    monkeypatch.setattr(fetch, "urlopen", lambda *_args: FakeResponse(b"y" * 500, {"Content-Type": "text/plain"}))
    result = fetch.fetch("https://example.test/long", context=ToolContext(cwd=tmp_path, max_tool_result_bytes=10_000))
    assert result == ("ERROR: response exceeds 100 byte inline read limit; "
                      "use save= to stream the full response to disk")


@pytest.mark.parametrize(("save", "limit"), [
    (None, "0.2 s (FETCH_TIMEOUT); with save= it gets 0.3 s"), ("out.bin", "0.3 s (DOWNLOAD_TIMEOUT)")])
def test_a_timeout_names_the_limit_that_ran_out(tmp_path, save, limit):
    with socket.create_server(("127.0.0.1", 0)) as server:
        host = f"127.0.0.1:{server.getsockname()[1]}"
        result = fetch.fetch(f"http://{host}/", save=save, context=ToolContext(
            cwd=tmp_path, fetch_timeout_s=0.2, download_timeout_s=0.3))
    assert result == f"ERROR: timed out: {host} sent no answer in {limit}"


def test_the_certificates_are_read_once_not_on_every_call(tmp_path, monkeypatch):
    made = []
    create = ssl._create_default_https_context
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda: made.append(1) or create())
    (tmp_path / "page.txt").write_text("text", encoding="utf-8")

    for _ in range(3):
        assert fetch.fetch((tmp_path / "page.txt").as_uri(), context=ToolContext(cwd=tmp_path)) == "text"

    assert len(made) <= 1
