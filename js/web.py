"""The server of `js web`: the page (`js/web_page/`), and the lines of the
Agent Client Protocol between it and one `js --acp`.

The page is the protocol's client. The server numbers the lines of both sides
and keeps them, so that every tab and every phone, one that was away too,
reads the same chats."""

from __future__ import annotations

import contextlib
import gzip
import ipaddress
import json
import mimetypes
import os
import queue
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import zlib
from bisect import bisect_right
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import paths

PAGE = Path(__file__).with_name("web_page")
# Past this many bytes the chats nobody runs are forgotten here; js still has them.
KEEP_BYTES = 64 << 20
# js --acp reads no longer line.
BODY_MAX = 4 << 20
HEARTBEAT_S = 15
# Longest wait for js --acp to end its turns.
STOP_S = 6
# A subagent's session, named after its chat's.
_CHILD = re.compile(r"(.+)\.[^.]+\.[0-9a-f]{8}")
# The addresses of a home network, and this machine's own.
_PRIVATE = [ipaddress.ip_network(each) for each in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")]
_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "connect-src 'self'; img-src 'self' data: blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; "
    "require-trusted-types-for 'script'; trusted-types 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}


class Relay:
    """One `js --acp` and every line said to it and by it."""

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd
        # Names this log: a page that comes back to a later server starts anew.
        self.run = secrets.token_hex(8)
        self.more = threading.Condition()
        # (number, chat, bytes) of each line kept.
        self.log: list[tuple[int, str, bytes]] = []
        self.last = self.size = 0
        # The ids of the page's requests so far.
        self.seen: set = set()
        self.js: subprocess.Popen | None = None
        self.start()

    def start(self) -> None:
        with self.more:
            if self.js is not None and self.js.poll() is None:
                return
            # js's open questions; the page's open requests; each chat's open prompts.
            self.asked, self.sent, self.running = set(), {}, {}
            self.lines, self.said = queue.SimpleQueue(), b""
            self.js = subprocess.Popen([sys.executable, "-P", "-m", "js", "--acp"], cwd=self.cwd, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            self._note(up=self.js.pid)
            jobs = [threading.Thread(target=job, args=(self.js,), daemon=True)
                    for job in (self._write, self._complaints, self._read)]
            for job in jobs:
                job.start()
            threading.Thread(target=self._gone, args=(self.js, jobs[-1]), daemon=True).start()

    def _write(self, js: subprocess.Popen) -> None:
        # A thread of its own: js may stop reading until its own output is read.
        for line in iter(self.lines.get, None):
            try:
                js.stdin.write(line + b"\n")
                js.stdin.flush()
            except OSError:
                return

    def _complaints(self, js: subprocess.Popen) -> None:
        while text := js.stderr.read1(4096):
            self.said = (self.said + text)[-2000:]

    def _read(self, js: subprocess.Popen) -> None:
        for line in js.stdout:
            try:
                message = json.loads(line)
                with self.more:
                    self._heard(message, line.strip())
            except (ValueError, AttributeError, TypeError):
                continue  # no line of the protocol

    def _gone(self, js: subprocess.Popen, reading: threading.Thread) -> None:
        code = js.wait()
        reading.join(1)  # what it started may hold its output open longer
        self.lines.put(None)
        with self.more:
            self.asked, self.running = set(), {}
            self._note(gone=self.said.decode(errors="replace").strip() or f"exit {code}")

    # -- what is kept; each runs under ``more``

    def _add(self, side: str, chat: str, line: bytes) -> None:
        self.last += 1
        self.log.append((self.last, chat, b"id: %d\ndata: %s%d %s\n\n" % (self.last, side.encode(), time.time() * 1000, line)))
        self.size += len(line)
        if self.size > KEEP_BYTES:
            idle = next((chat for _, chat, _ in self.log if chat and chat not in self.running), None)
            if idle is not None:
                self._drop(idle, self.last + 1)
                self._note(forget=idle)
        self.more.notify_all()

    def _note(self, **what) -> None:
        self._add("!", "", json.dumps(what).encode())

    def _drop(self, chat: str, before: int) -> None:
        self.log = [each for each in self.log if each[1] != chat or each[0] >= before]
        self.size = sum(len(each[2]) for each in self.log)

    def _chat(self, session: str | None) -> str:
        """The chat a line about ``session`` is kept with: a subagent's is its parent's."""
        child = _CHILD.fullmatch(session or "")
        return child[1] if child and any(chat == child[1] for _, chat, _ in reversed(self.log)) else session or ""

    def _heard(self, message: dict, line: bytes) -> None:
        if "method" in message:
            if "id" in message:
                self.asked.add(message["id"])
            self._add("<", self._chat(message["params"].get("sessionId")), line)
            return
        method, chat, at = self.sent.pop(message.get("id"), ("", "", 0))
        self.running.get(chat, set()).discard(message.get("id"))
        if not self.running.get(chat):
            self.running.pop(chat, None)
        if method == "session/new":
            chat = (message.get("result") or {}).get("sessionId", "")
        self._add("<", chat, line)
        if method == "session/load" and "result" in message:
            self._drop(chat, at)  # js has just told all of it again

    def say(self, messages: list[dict]) -> None:
        """Pass on what a page says. An answer another page gave first, and a
        request sent twice because our answer to it got lost, go no further."""
        with self.more:
            for message in messages:
                key, method, params = message.get("id"), message.get("method"), message.get("params") or {}
                chat = self._chat(params.get("sessionId")) if method else ""
                if not method:
                    if key not in self.asked:
                        continue
                    self.asked.remove(key)
                elif key is not None:
                    if key in self.seen:
                        continue
                    self.seen.add(key)
                if method == "session/list":
                    chat = "list"
                    if not params.get("cursor"):
                        self._drop("list", self.last + 1)
                if key is not None and method:
                    self.sent[key] = method, chat, self.last + 1
                if method == "session/prompt":
                    self.running.setdefault(chat, set()).add(key)
                line = json.dumps(message, separators=(",", ":")).encode()
                self._add(">", chat, line)
                self.lines.put(line)

    def after(self, number: int, wait: float) -> tuple[list[bytes], int]:
        """The lines after ``number``, waited for, and the number of the last."""
        with self.more:
            self.more.wait_for(lambda: self.last > number, wait)
            return [each[2] for each in self.log[bisect_right(self.log, number, key=lambda each: each[0]):]], self.last

    def stop(self) -> None:
        if self.js.poll() is None:
            self.js.terminate()  # js ends its turns and what they started
            try:
                self.js.wait(STOP_S)
            except subprocess.TimeoutExpired:
                os.killpg(self.js.pid, signal.SIGKILL)


def themes() -> dict:
    """The page's own themes, js's, and the file that says which colour each part of js has."""
    def read(folder: str) -> dict[str, str]:
        found = {name: paths.find(Path(folder, name)) for name in paths.names(folder) if name[0] != "."}
        return {name: path.read_text(encoding="utf-8", errors="replace") for name, path in found.items() if path is not None}

    return {"web": read("web"), "js": read("themes"),
            "roles": (paths.stock_etc_dir() / "fset").read_text(encoding="utf-8")}


def names() -> list[str]:
    """What this machine is called on its network, the name most likely to be
    found there first: by mDNS, its own, and under the domain a router gives."""
    whole = socket.gethostname().lower()
    short = whole.partition(".")[0]
    try:
        lines = Path("/etc/resolv.conf").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    domains = [word.strip(".").lower() for line in lines if line.startswith(("search ", "domain ")) for word in line.split()[1:]]
    found = [whole, short, *(f"{short}.{each}" for each in domains if each)]
    found.insert(0 if os.path.isdir("/run/avahi-daemon") else len(found), f"{short}.local")
    return found


def address() -> str | None:
    """The address this machine has on its network."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as asking:
        try:
            asking.connect(("192.0.2.1", 9))  # sends nothing: the kernel picks the address it would go out from
            found = asking.getsockname()[0]
        except OSError:
            return None
    return found if _private(found) else None


def _private(number: str) -> bool:
    return any(ipaddress.ip_address(number) in each for each in _PRIVATE)


def _whose(connection: socket.socket) -> int | None:
    """The user whose program the other end of a connection is, None when it is
    on another machine. Both ends are looked up: two users' connections may
    share one port."""
    ends = connection.getpeername(), connection.getsockname()
    want = [f"{socket.inet_aton(host)[::-1].hex().upper()}:{port:04X}" for host, port in ends]
    for table in "tcp", "tcp6":  # the second has these addresses too, behind a prefix
        with contextlib.suppress(FileNotFoundError), open("/proc/net/" + table, encoding="ascii") as rows:
            for row in map(str.split, rows):
                if [row[1][-13:], row[2][-13:]] == want:
                    return int(row[7])
    return None


class Server(ThreadingHTTPServer):
    daemon_threads = True

    relay: Relay

    def __init__(self, port: int, lan: bool) -> None:
        self.lan = lan
        self.files = {"/" + path.relative_to(PAGE).as_posix(): path for path in PAGE.rglob("*") if path.is_file()}
        super().__init__(("0.0.0.0" if lan else "127.0.0.1", port), Handler)

    def verify_request(self, request, client_address) -> bool:
        """Whether this connection is answered at all: on this machine only this
        user's, and with --lan one from a private address of the network."""
        try:
            whose = _whose(request)
        except PermissionError:  # Android does not say whose it is
            return not self.lan or _private(client_address[0])
        except OSError:  # it hung up. Raised from here, it would end the server
            return False
        return whose == os.getuid() or self.lan and whose is None and _private(client_address[0])

    def handle_error(self, request, client_address) -> None:
        pass  # the other side went away


class Handler(BaseHTTPRequestHandler):
    protocol_version, timeout = "HTTP/1.1", 60
    server_version, sys_version = "js", ""
    server: Server

    def log_message(self, *args) -> None:
        pass

    def _head(self, code: int, headers: dict[str, str]) -> None:
        self.send_response(code)
        for name, value in (_HEADERS | headers).items():
            self.send_header(name, value)
        self.end_headers()

    def _reply(self, code: int, body: bytes = b"", kind: str = "text/plain; charset=utf-8",
               headers: dict[str, str] | None = None) -> None:
        headers = {"Content-Type": kind} | (headers or {})
        if len(body) > 500 and "font" not in kind and "gzip" in self.headers.get("Accept-Encoding", ""):
            body, headers["Content-Encoding"] = gzip.compress(body, 6), "gzip"
        if code >= 400:
            headers["Connection"], self.close_connection = "close", True
        self._head(code, headers | {"Content-Length": str(len(body))})
        self.wfile.write(body)

    def _ours(self) -> bool:
        """Asked by a name or the number this machine really has, and not by
        another web page. A browser names the page that sends a POST."""
        host = self.headers.get("Host", "")
        name, _, port = host.lower().partition(":")
        number = self.connection.getsockname()[0]
        known = {"localhost", number} if number.startswith("127.") else {number}
        if name not in (known | set(names()) if self.server.lan else known) or not (port.isdecimal() or name == host.lower()):
            return False
        origin = self.headers.get("Origin")
        return origin == "http://" + host or origin is None and self.command == "GET"

    def do_GET(self) -> None:
        url = urlsplit(self.path).path
        if not self._ours():
            return self._reply(403, b"Not from here.")
        if url == "/themes":
            return self._reply(200, json.dumps(themes()).encode(), "application/json")
        file = self.server.files.get("/index.html" if url == "/" else url)
        if file is None:
            return self._reply(404, b"No such file.")
        if file.suffix == ".woff2":
            return self._reply(200, file.read_bytes(), "font/woff2", {"Cache-Control": "max-age=31536000, immutable"})
        self._reply(200, file.read_bytes(), (mimetypes.guess_type(file.name)[0] or "text/plain") + "; charset=utf-8")

    def do_POST(self) -> None:
        if not self._ours():
            return self._reply(403, b"Not from here.")
        size = self.headers.get("Content-Length", "")
        if not size.isdecimal() or int(size) > BODY_MAX:
            return self._reply(413, b"Too long for js.")
        body, relay = self.rfile.read(int(size)), self.server.relay
        if self.path == "/events":
            return self._events(relay)
        if self.headers.get("JS-Run") != relay.run:
            return self._reply(409, b"js web was started again.")
        if self.path == "/start":
            relay.start()
            return self._reply(204)
        if self.path != "/say":
            return self._reply(404)
        try:
            messages = json.loads(body)
            if not all(isinstance(each, dict) and isinstance(each.get("params", {}), dict)
                       and isinstance(each.get("id"), str | int | None) for each in messages):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            return self._reply(400, b"Not a list of messages.")
        if relay.js.poll() is not None:
            return self._reply(503, b"js is not running.")
        relay.say(messages)
        self._reply(204)

    def _events(self, relay: Relay) -> None:
        """Every line after the one the page had last, then each as it comes."""
        after = self.headers.get("Last-Event-ID", "")
        after = int(after) if after.isdecimal() and self.headers.get("JS-Run") == relay.run else 0
        squeeze = zlib.compressobj(6, wbits=31) if "gzip" in self.headers.get("Accept-Encoding", "") else None
        self.close_connection = True
        out = [b"event: hello\ndata: %s\n\n" % json.dumps({
            "run": relay.run, "now": time.time() * 1000, "last": relay.last, "cwd": str(relay.cwd),
            "home": os.path.realpath(paths.user_home())}).encode()]
        try:
            self._head(200, {"Content-Type": "text/event-stream", "Connection": "close",
                             **({"Content-Encoding": "gzip"} if squeeze else {})})
            while True:
                data = b"".join(out) or b":\n\n"
                self.wfile.write(squeeze.compress(data) + squeeze.flush(zlib.Z_SYNC_FLUSH) if squeeze else data)
                out, last = relay.after(after, HEARTBEAT_S)
                if len(out) == 1:  # a reply comes in crumbs: let a few gather
                    time.sleep(0.012)
                    out, last = relay.after(after, 0)
                after = last
        except OSError:
            pass  # the tab is gone
