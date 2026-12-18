"""Local stand-ins for the services some tools reach, so every case runs
offline and repeats exactly.

    python -m jsmark.standins http DIR      # prints its port, serves until killed
    python -m jsmark.standins lsp           # a language server on stdio

- ``http``: web pages, a large body, JSON, a 404, an image, and the four
  search APIs (serper, tavily, exa, context7) answering in each API's own
  shape. The search tools are pointed at it by ``redirect_search`` in the
  process running them: their requests keep their path and body and only
  change host.
- ``lsp``: answers initialize, hover, definition, references and publishes
  one diagnostic per opened file, and says it is quiescent at once (as
  rust-analyzer does), so js's client is measured and not a third-party
  server.
- ``JevClient``: stands in for the TypeSafe client the jev tool builds; it
  answers each question with a fixed, well-formed answer.
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = """<!doctype html><html><head><title>JS Mark page</title></head><body>
<h1>JS Mark page</h1><p>jsmark-page-body with a <a href="/next.html">link</a> and
<a href="https://example.invalid/away">another</a>.</p>
<ul>{items}</ul><img src="/image.png" alt="picture"></body></html>"""

ITEMS = "".join(f"<li>row {n} of the page list</li>" for n in range(200))


def _hits(count: int, url_key: str, body_key: str) -> list[dict]:
    return [{"title": f"jsmark hit {n}", url_key: f"https://example.invalid/{n}",
             body_key: f"snippet {n} " + "text " * 40} for n in range(count)]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    root: Path = Path(".")

    def log_message(self, *_args) -> None:
        pass

    def _send(self, code: int, body: bytes, kind: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _route(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        length = int(self.headers.get("Content-Length") or 0)
        sent = self.rfile.read(length) if length else b""
        if path in ("/", "/page.html", "/next.html"):
            return self._send(200, PAGE.format(items=ITEMS).encode(), "text/html; charset=utf-8")
        if path == "/text":
            return self._send(200, b"jsmark plain text\n" * 50, "text/plain")
        if path.startswith("/bytes/"):
            size = int(path.rsplit("/", 1)[1])
            line = b"jsmark large body line of text for the fetch tool to read\n"
            return self._send(200, (line * (size // len(line) + 1))[:size], "text/plain")
        if path == "/json":
            return self._send(200, json.dumps({"jsmark": True, "items": list(range(100))}).encode(),
                              "application/json")
        if path == "/echo":
            return self._send(200, json.dumps({"method": self.command, "body": sent.decode("utf-8", "replace"),
                                               "headers": dict(self.headers)}).encode(), "application/json")
        if path == "/image.png":
            return self._send(200, (self.root / "image.png").read_bytes(), "image/png")
        if path == "/binary":
            return self._send(200, bytes(range(256)) * 64, "application/octet-stream")
        if path == "/search":
            body = json.loads(sent or b"{}")
            if "q" in body:                                          # serper
                return self._send(200, json.dumps({"answerBox": {"answer": "jsmark answer"},
                                                   "organic": _hits(int(body.get("num", 8)), "link", "snippet")}).encode(),
                                  "application/json")
            if "numResults" in body:                                 # exa
                return self._send(200, json.dumps({"results": _hits(int(body["numResults"]), "url", "text")}).encode(),
                                  "application/json")
            return self._send(200, json.dumps({"answer": "jsmark answer",           # tavily
                                               "results": _hits(int(body.get("max_results", 8)), "url", "content")}).encode(),
                              "application/json")
        if path == "/v1/responses":                                   # grok_search, through the cpa login
            body = json.loads(sent or b"{}")
            tools = " ".join(json.dumps(tool, sort_keys=True) for tool in body.get("tools") or [])
            return self._send(200, json.dumps({"status": "completed", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": f"jsmark grok answer; tools: {tools}",
                 "annotations": [{"url": "https://example.com/jsmark"}]}]}],
                "usage": {"num_server_side_tools_used": 1}}).encode(), "application/json")
        if path == "/api/v1/search":                                  # context7 search
            query = urllib.parse.parse_qs(url.query).get("query", [""])[0]
            if query == "nothing-at-all":
                return self._send(200, b'{"results": []}', "application/json")
            return self._send(200, json.dumps({"results": [
                {"id": f"/jsmark/{query}", "title": query, "score": 100, "verified": True},
                {"id": "/other/project", "title": "other", "score": 5}]}).encode(), "application/json")
        if path.startswith("/api/v1/"):                               # context7 docs
            tokens = int(urllib.parse.parse_qs(url.query).get("tokens", ["4000"])[0])
            return self._send(200, ("jsmark docs line\n" * max(1, tokens // 4)).encode(), "text/plain")
        return self._send(404, b"not found\n", "text/plain")

    do_GET = do_POST = do_PUT = do_HEAD = do_DELETE = do_PATCH = _route


def serve_http(root: Path) -> None:
    _Handler.root = root
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    print(server.server_address[1], flush=True)
    server.serve_forever()


# Hosts the search tools call, and the stand-in path each keeps.
SEARCH_HOSTS = ("google.serper.dev", "api.tavily.com", "api.exa.ai", "context7.com")


def redirect_search(port: int) -> None:
    """Send the search tools' requests to the stand-in at ``port``: the same
    request with only its scheme and host changed."""
    from js.toolkit import web_search

    real = urllib.request.urlopen

    def urlopen(req, *args, **kwargs):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        parts = urllib.parse.urlsplit(url)
        if parts.hostname in SEARCH_HOSTS:
            moved = urllib.parse.urlunsplit(("http", f"127.0.0.1:{port}", parts.path, parts.query, ""))
            if isinstance(req, urllib.request.Request):
                req.full_url = moved
            else:
                req = moved
        return real(req, *args, **kwargs)

    web_search.urllib.request.urlopen = urlopen   # the module's own reference to urllib.request


class JevClient:
    """What ``typesafe_sdk.TypeSafeClient`` answers: ``system_one(state,
    asked)`` with an answer for every question, in the SDK's answer fields."""

    def __init__(self, model: str = "", api_key: str | None = None) -> None:
        self.model = model

    def __enter__(self) -> JevClient:
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def system_one(self, state, asked: dict) -> _JevResponse:
        answers = {}
        for key, question in asked.items():
            kind = question.get("type")
            criteria = question.get("criteria")
            if kind == "choice":
                names = list(criteria)
                share = 0.3 / max(1, len(names) - 1)
                answers[key] = {"type": kind, "choice": names[0], "confidence": 0.7,
                                "probabilities": {n: (0.7 if i == 0 else share) for i, n in enumerate(names)}}
            elif kind == "score":
                answers[key] = {"type": kind, "score": len(criteria) / 2, "confidence": 0.6,
                                "legend": {str(i): c for i, c in enumerate(criteria)},
                                "probabilities": {str(i): 1 / len(criteria) for i in range(len(criteria))}}
            else:
                answers[key] = {"type": "noul", "noul": 0.8}
        return _JevResponse(answers)


class _JevResponse:
    def __init__(self, answers: dict) -> None:
        self.answers = answers


# ------------------------------------------------------------------ lsp

def _lsp_read(stream) -> dict | None:
    length = 0
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode().partition(":")
        if name.lower() == "content-length":
            length = int(value.strip())
    return json.loads(stream.read(length))


def _lsp_write(stream, lock: threading.Lock, message: dict) -> None:
    body = json.dumps({"jsonrpc": "2.0", **message}).encode()
    with lock:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        stream.flush()


def serve_lsp() -> None:
    reader, writer, lock = sys.stdin.buffer, sys.stdout.buffer, threading.Lock()
    docs: dict[str, str] = {}

    def publish(uri: str, version: int | None) -> None:
        _lsp_write(writer, lock, {"method": "textDocument/publishDiagnostics", "params": {
            "uri": uri, "version": version, "diagnostics": [{
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
                "severity": 2, "source": "jsmark", "message": "jsmark diagnostic"}]}})

    def location(uri: str, line: int) -> dict:
        return {"uri": uri, "range": {"start": {"line": line, "character": 4}, "end": {"line": line, "character": 10}}}

    while True:
        message = _lsp_read(reader)
        if message is None:
            return
        method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
        doc = (params.get("textDocument") or {}) if isinstance(params, dict) else {}
        if method == "initialize":
            _lsp_write(writer, lock, {"id": ident, "result": {"capabilities": {
                "hoverProvider": True, "definitionProvider": True, "referencesProvider": True,
                "textDocumentSync": 1}}})
        elif method == "initialized":
            _lsp_write(writer, lock, {"method": "experimental/serverStatus",
                                      "params": {"health": "ok", "quiescent": True}})
        elif method in ("textDocument/didOpen", "textDocument/didChange"):
            uri = doc.get("uri", "")
            docs[uri] = doc.get("text", "")
            publish(uri, doc.get("version"))
        elif method == "textDocument/hover":
            _lsp_write(writer, lock, {"id": ident, "result": {"contents": {"kind": "markdown",
                                                                           "value": "```python\ndef jsmark_target()\n```"}}})
        elif method == "textDocument/definition":
            _lsp_write(writer, lock, {"id": ident, "result": [location(doc.get("uri", ""), 0)]})
        elif method == "textDocument/references":
            uri = doc.get("uri", "")
            _lsp_write(writer, lock, {"id": ident, "result": [location(uri, n) for n in range(0, 40, 2)]})
        elif method == "shutdown":
            _lsp_write(writer, lock, {"id": ident, "result": None})
        elif method == "exit":
            return
        elif ident is not None:
            _lsp_write(writer, lock, {"id": ident, "result": None})


if __name__ == "__main__":
    if sys.argv[1] == "http":
        serve_http(Path(sys.argv[2]))
    elif sys.argv[1] == "lsp":
        serve_lsp()
