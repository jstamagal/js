"""A fetch that failed says why in its first line, and what to do next where js knows it."""

from __future__ import annotations

import http.server
import re
import socket
import ssl
import subprocess
import threading
import urllib.error

import pytest

from js import messages as msgs
from js.toolkit import ToolContext, fetch
from js.toolkit.registry import stock_registry

BIG = 2 * 1024 * 1024
PAGE = b"<!DOCTYPE html><head><title>Oh no</title><style>p{color:red}</style></head><p>Some <a href=/x>words</a></p>"
OWN = "js-agent/0.1"


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:
        self.server.asked.append((self.path, self.headers["User-Agent"]))
        self.server.answers[self.path.partition("?")[0]](self)

    do_POST = do_GET

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True


def answer(status: int, body: bytes = b"", content_type: str = "text/html", *, length: int | None = None, **headers: str):
    def send(handler: Handler) -> None:
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body) if length is None else length))
        handler.end_headers()
        handler.wfile.write(body)
        handler.close_connection = length is not None
    return send


def hang_up(handler: Handler) -> None:
    handler.connection.shutdown(socket.SHUT_RDWR)
    handler.close_connection = True


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.answers: dict = {}
        self.asked: list[tuple[str, str]] = []
        self.host = f"127.0.0.1:{self.server_port}"
        self.url = f"http://{self.host}"


@pytest.fixture
def server():
    made = Server()
    threading.Thread(target=made.serve_forever, args=(0.01,), daemon=True).start()
    yield made
    made.shutdown()
    made.server_close()


@pytest.fixture
def context(tmp_path):
    made = ToolContext(cwd=tmp_path, fetch_timeout_s=5, download_timeout_s=5)
    made.tool_registry = stock_registry()
    return made


def _names_browse(said: str) -> bool:
    """Whether the model is pointed at its `browse` tool (not at "a browser")."""
    return re.search(r"\bbrowse\b", said) is not None


WORDS = ("Oh no", "Some", "words")  # what a reader sees of PAGE


@pytest.mark.parametrize(("sent", "facts", "browse"), [
    (answer(404, PAGE), ("404", *WORDS), False),
    (answer(404, PAGE, "text/plain"), ("404", *WORDS), False),
    (answer(410), ("410",), False),
    (answer(401), ("401", "headers="), False),
    (answer(403, b"quota used up", "text/plain"), ("403", "quota used up"), False),
    (answer(403, PAGE), ("403", *WORDS), True),
    # Cloudflare's check refuses browse as well: js names Cloudflare.
    (answer(403, PAGE, cf_mitigated="challenge"), ("403", "Cloudflare", *WORDS), None),
    (answer(405, PAGE), ("405", *WORDS), False),
    (answer(405, PAGE, x_amzn_waf_action="captcha"), ("405", *WORDS), True),
    (answer(422, b'{"error": "q is required"}', "application/json"), ("422", '{"error": "q is required"}'), False),
    (answer(429, Retry_After="77640"), ("429", msgs.duration(77640)), False),
    (answer(500), ("500",), False),
    (answer(503, Retry_After="Fri, 25 Dec 2026 07:28:00 GMT"), ("503", "Fri, 25 Dec 2026 07:28:00 GMT"), False),
    (answer(521), ("521",), False),
    (answer(302, Location="/page"), ("302",), False),
    (hang_up, ("HOST",), False),
    (answer(200, b"x" * 37, length=1000), ("1000", "37"), False),
], ids=lambda value: value[0] if isinstance(value, tuple) else "")
def test_an_answer_that_is_no_page_says_what_it_is(server, context, sent, facts, browse):
    server.answers["/page"] = sent

    said = fetch.fetch(f"{server.url}/page", context=context)

    assert said.startswith("ERROR")
    for fact in facts:
        assert fact.replace("HOST", server.host) in said
    assert "<" not in said and "color:red" not in said
    if browse is not None:
        assert _names_browse(said) == browse


def test_a_login_that_was_sent_is_said_to_be_refused(server, context):
    server.answers["/page"] = answer(401)

    said = fetch.fetch(f"{server.url}/page", headers={"Authorization": "Bearer x"}, context=context)

    assert said.startswith("ERROR") and "401" in said
    assert "headers=" not in said  # what an answer without a login is told to send


def test_an_error_page_is_whole_with_raw(server, context):
    server.answers["/page"] = answer(404, PAGE)

    assert fetch.fetch(f"{server.url}/page", raw=True, context=context).count(PAGE.decode()) == 1


def test_browse_is_named_only_to_an_agent_that_has_it(server, context):
    server.answers["/page"] = answer(403, PAGE)
    server.answers["/check"] = answer(403, PAGE, cf_mitigated="challenge")
    context.tool_registry = None

    assert not _names_browse(fetch.fetch(f"{server.url}/page", context=context))
    assert not _names_browse(fetch.fetch(f"{server.url}/check", context=context))


def test_a_host_that_does_not_answer_is_named(context, tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as free:
        closed = f"127.0.0.1:{free.getsockname()[1]}"

    said = fetch.fetch(f"http://{closed}/", context=context)

    assert said.startswith("ERROR") and closed in said


def test_a_name_that_is_not_found_is_told_from_a_lookup_that_failed(monkeypatch, context):
    said = {}
    for code in (socket.EAI_NONAME, socket.EAI_AGAIN):
        def lookup(*_args, code=code, **_kwargs):
            raise socket.gaierror(code, "later")

        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        said[code] = fetch.fetch("https://gone.example/page", context=context)
        assert said[code].startswith("ERROR") and "gone.example" in said[code]

    assert said[socket.EAI_NONAME] != said[socket.EAI_AGAIN]
    assert "later" in said[socket.EAI_AGAIN]  # the system's own reason


def test_the_host_a_redirect_led_to_is_the_one_named(server, monkeypatch, context):
    server.answers["/page"] = answer(302, Location="http://gone.example/")
    real = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host == "gone.example":
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    said = fetch.fetch(f"{server.url}/page", context=context)

    assert said.startswith("ERROR") and "gone.example" in said and server.host not in said


def test_a_certificate_that_is_not_trusted_is_said_to_be(server, context, tmp_path):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", tmp_path / "key", "-out",
                    tmp_path / "cert", "-days", "1", "-subj", "/CN=localhost"], capture_output=True, check=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path / "cert", tmp_path / "key")
    with socket.create_server(("127.0.0.1", 0)) as listener:
        def shake_hands() -> None:
            with pytest.raises(ssl.SSLError), listener.accept()[0] as client:
                tls.wrap_socket(client, server_side=True)

        thread = threading.Thread(target=shake_hands)
        thread.start()
        host = f"localhost:{listener.getsockname()[1]}"
        said = fetch.fetch(f"https://{host}/", context=context)
        thread.join(5)

    assert said.startswith("ERROR") and host in said
    assert "self-signed certificate" in said  # OpenSSL's own reason


@pytest.mark.parametrize("status", [403, 404, 401])
def test_a_status_aria2c_was_given_is_said_as_one(server, context, status):
    whole = answer(200, b"\0" * BIG, "application/octet-stream")
    server.answers["/file"] = lambda handler: (whole if len(server.asked) == 1 else answer(status))(handler)

    said = fetch.fetch(f"{server.url}/file", save="file", context=context)

    assert said.startswith("ERROR") and str(status) in said and "aria2c" in said
    assert ("headers=" in said) == (status == 401)


# What js asks for, where that was the cause.


def only_browsers(handler: Handler) -> None:
    ok = handler.headers["User-Agent"].startswith("Mozilla/5.0 (")
    (answer(200, b"the news", "text/plain") if ok else answer(403, PAGE))(handler)


@pytest.mark.parametrize("save", [None, "saved"])
def test_a_firewall_that_wants_a_browsers_user_agent_is_asked_once_more(server, context, tmp_path, save):
    server.answers["/news"] = only_browsers

    said = fetch.fetch(f"{server.url}/news", save=save, context=context)

    assert (tmp_path / "saved").read_text() == "the news" if save else said == "the news"
    assert [agent for _path, agent in server.asked] == [OWN, f"Mozilla/5.0 (X11; Linux x86_64) {OWN}"]


@pytest.mark.parametrize(("sent", "options"), [
    (answer(403, PAGE, cf_mitigated="challenge"), {}),
    (answer(403, PAGE, Retry_After="0"), {}),
    (answer(403, b"{}", "application/json"), {}),
    (answer(404, PAGE), {}),
    (answer(403, PAGE), {"headers": {"User-Agent": "mine/1"}}),
    (answer(403, PAGE), {"method": "POST", "body": "x"}),
    (answer(403, PAGE), {"body": "x"}),
], ids=["cloudflare", "rate limit", "api", "missing", "own agent", "post", "get with a body"])
def test_any_other_refusal_is_asked_for_once(server, context, sent, options):
    server.answers["/page"] = sent

    said = fetch.fetch(f"{server.url}/page", context=context, **options)

    assert said.startswith("ERROR") and re.search(r"\b40[34]\b", said)
    assert len(server.asked) == 1


@pytest.mark.parametrize(("typed", "asked"), [
    ("/w/api?title=Category:Brown pelican", "/w/api?title=Category:Brown%20pelican"),
    ("/caf\u00e9?q=a%20b", "/caf%C3%A9?q=a%20b"),
    ("/plain?a=1&b=%2F", "/plain?a=1&b=%2F"),
])
def test_a_url_with_a_space_or_an_accent_is_escaped(server, context, typed, asked):
    server.answers[asked.partition("?")[0]] = answer(200, b"found", "text/plain")

    assert fetch.fetch(server.url + typed, context=context) == "found"
    assert server.asked == [(asked, OWN)]


def test_an_error_js_has_no_words_for_keeps_its_own(monkeypatch, context):
    def fail(*_args):
        raise urllib.error.URLError("no host given")

    monkeypatch.setattr(fetch, "urlopen", fail)

    said = fetch.fetch("http:///x", context=context)

    assert said.startswith("ERROR") and "no host given" in said
