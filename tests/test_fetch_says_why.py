"""A fetch that failed says why in its first line, and what to do next where js knows it."""

from __future__ import annotations

import http.server
import socket
import ssl
import subprocess
import threading
import urllib.error

import pytest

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


SAYS = " The page says: Oh no Some words"


@pytest.mark.parametrize(("sent", "said"), [
    (answer(404, PAGE), "HTTP 404 Not Found: there is nothing at this URL." + SAYS),
    (answer(404, PAGE, "text/plain"), "HTTP 404 Not Found: there is nothing at this URL." + SAYS),
    (answer(410), "HTTP 410 Gone: it was here and is gone for good"),
    (answer(401), "HTTP 401 Unauthorized: it wants a login or a key; send one with headers="),
    (answer(403, b"no", "text/plain"), "HTTP 403 Forbidden: the server refuses this request\nno"),
    (answer(403, PAGE), "HTTP 403 Forbidden: the server refuses this request; browse, which is a browser, may get it." + SAYS),
    (answer(403, PAGE, cf_mitigated="challenge"),
     "HTTP 403 Forbidden: Cloudflare lets only a person's browser in; it refuses browse too." + SAYS),
    (answer(405, PAGE), "HTTP 405 Method Not Allowed: the server does not take GET here." + SAYS),
    (answer(405, PAGE, x_amzn_waf_action="captcha"),
     "HTTP 405 Method Not Allowed: the server refuses this request; browse, which is a browser, may get it." + SAYS),
    (answer(422, b'{"error": "q is required"}', "application/json"),
     'HTTP 422 Unprocessable Content: the server does not accept the request\n{"error": "q is required"}'),
    (answer(429, Retry_After="77640"), "HTTP 429 Too Many Requests: it was asked too often; it asks to wait 21h34m00s"),
    (answer(500), "HTTP 500 Internal Server Error: the server failed, not the request"),
    (answer(503, Retry_After="Fri, 25 Dec 2026 07:28:00 GMT"),
     "HTTP 503 Service Unavailable: the server is down or overloaded; it asks to wait until Fri, 25 Dec 2026 07:28:00 GMT"),
    (answer(521), "HTTP 521: the server is down or overloaded"),
    (answer(302, Location="/page"), "HTTP 302 Found: it redirects in a circle"),
    (hang_up, "HOST closed the connection without an answer"),
    (answer(200, b"part", length=100), "incomplete response: expected 100 bytes, received 4"),
], ids=lambda value: value.split(":")[0] if isinstance(value, str) else "")
def test_an_answer_that_is_no_page_says_what_it_is(server, context, sent, said):
    server.answers["/page"] = sent

    assert fetch.fetch(f"{server.url}/page", context=context) == "ERROR: " + said.replace("HOST", server.host)


def test_a_login_that_was_sent_is_said_to_be_refused(server, context):
    server.answers["/page"] = answer(401)

    said = fetch.fetch(f"{server.url}/page", headers={"Authorization": "Bearer x"}, context=context)

    assert said == "ERROR: HTTP 401 Unauthorized: the login or key it was sent is not accepted"


def test_an_error_page_is_whole_with_raw(server, context):
    server.answers["/page"] = answer(404, PAGE)

    assert fetch.fetch(f"{server.url}/page", raw=True, context=context).endswith("\n" + PAGE.decode())


def test_browse_is_named_only_to_an_agent_that_has_it(server, context):
    server.answers["/page"] = answer(403, PAGE)
    server.answers["/check"] = answer(403, PAGE, cf_mitigated="challenge")
    context.tool_registry = None

    assert "browse," not in fetch.fetch(f"{server.url}/page", context=context)
    assert "browse too" not in fetch.fetch(f"{server.url}/check", context=context)


def test_a_host_that_does_not_answer_is_named(context, tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as free:
        closed = f"127.0.0.1:{free.getsockname()[1]}"

    assert fetch.fetch(f"http://{closed}/", context=context) == (
        f"ERROR: {closed} refused the connection: nothing answers on that port")


@pytest.mark.parametrize(("code", "said"), [
    (socket.EAI_NONAME, "no such host: gone.example"),
    (socket.EAI_AGAIN, "could not look up gone.example: later"),
])
def test_a_name_that_is_not_found_is_told_from_a_lookup_that_failed(monkeypatch, context, code, said):
    def lookup(*_args, **_kwargs):
        raise socket.gaierror(code, "later")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    assert fetch.fetch("https://gone.example/page", context=context) == f"ERROR: {said}"


def test_the_host_a_redirect_led_to_is_the_one_named(server, monkeypatch, context):
    server.answers["/page"] = answer(302, Location="http://gone.example/")
    real = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host == "gone.example":
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    assert fetch.fetch(f"{server.url}/page", context=context) == "ERROR: no such host: gone.example"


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

    assert said == f"ERROR: the certificate of {host} is not trusted: self-signed certificate"


@pytest.mark.parametrize(("status", "said"), [
    (403, "HTTP 403 Forbidden: the server refuses this request"),
    (404, "HTTP 404 Not Found: there is nothing at this URL"),
    (401, "HTTP 401 Unauthorized: it wants a login or a key; send one with headers="),
])
def test_a_status_aria2c_was_given_is_said_as_one(server, context, status, said):
    whole = answer(200, b"\0" * BIG, "application/octet-stream")
    server.answers["/file"] = lambda handler: (whole if len(server.asked) == 1 else answer(status))(handler)

    assert fetch.fetch(f"{server.url}/file", save="file", context=context) == (
        f"ERROR: {said}. It answered the first request and refused aria2c, which asks for the file in pieces")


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

    assert fetch.fetch(f"{server.url}/page", context=context, **options).startswith("ERROR: HTTP 40")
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

    assert fetch.fetch("http:///x", context=context) == "ERROR: no host given"
