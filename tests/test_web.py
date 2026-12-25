"""`js web`: who is answered, and what every page of it is told."""

import contextlib
import json
import re
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from test_acp_stdio import model_server
from test_acp_turn import _call, _script, _workspace
from test_read_only_chat import _hold, _release

from js import session_store, web

HOSTILE = ('<img src=x onerror=alert(1)> <script>alert(1)</script> [a](javascript:alert(1)) [b](JaVa\tScript:alert(1)) '
           '[c](data:text/html,x) [d](https://example.com/"onclick=alert(1)) <svg onload=alert(1)>')


class _Page:
    """A page's side of the server at ``base``."""

    def __init__(self, base):
        self.base, self.run = base, ""
        self.run = json.loads(next(self.events())[1])["run"]

    def ask(self, path, body=None, **headers):
        headers = ({} if body is None else {"Origin": self.base, "JS-Run": self.run}) | headers
        headers = {name: value for name, value in headers.items() if value is not None}
        body = None if body is None else json.dumps(body).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, body, headers), timeout=20) as answer:
                return answer.status
        except urllib.error.HTTPError as error:
            with error:
                return error.code

    def say(self, *messages):
        assert self.ask("/say", list(messages)) == 204

    def events(self, after=0):
        """The hello, then each numbered line after ``after``."""
        with urllib.request.urlopen(urllib.request.Request(self.base + "/events", b"", {
                "Origin": self.base, "JS-Run": self.run, "Last-Event-ID": str(after)}), timeout=20) as answer:
            number = 0
            for line in answer:
                if line.startswith(b"id: "):
                    number = int(line[4:])
                elif line.startswith(b"data: "):
                    yield number, line[6:].decode()

    def until(self, words, after=0):
        heard = []
        for number, line in self.events(after):
            if number:
                heard.append((number, line))
                if words in line:
                    return heard

    def prompt(self, chat, key, text):
        self.say({"id": key, "method": "session/prompt", "params": {
            "sessionId": chat, "prompt": [{"type": "text", "text": text}]}})

    def chat(self, folder):
        self.say({"id": "hello", "method": "initialize", "params": {"protocolVersion": 1}},
                 {"id": "new", "method": "session/new", "params": {"cwd": str(folder), "mcpServers": []}})
        return re.search(r'"id":"new","result":\{"sessionId":"(\w+)"', self.until('"id":"new","result"')[-1][1])[1]


@contextlib.contextmanager
def _web(folder, monkeypatch, port="0"):
    monkeypatch.setenv("JS_WEB_PORT", port)
    js = subprocess.Popen([sys.executable, "-I", "-m", "js", "web"], cwd=folder, stdout=subprocess.PIPE, text=True)
    try:
        yield js, _Page(re.search(r"http://[^/]+", js.stdout.readline())[0])
    finally:
        js.terminate()
        js.wait(10)
        js.stdout.close()


@pytest.fixture
def browser(chromium_cache):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        try:
            found = pw.chromium.launch()
        except sync_api.Error:
            pytest.skip("needs Playwright's Chromium")
        with found:
            yield found


def test_only_its_own_page_is_answered(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, "http://127.0.0.1:9/v1")
    with _web(workspace, monkeypatch) as (_, page):
        assert [page.ask(path) for path in ("/", "/main.js", "/themes")] == [200] * 3
        assert page.ask("/say", []) == 204
        for origin in "http://evil.example", "null", page.base + ".evil.example", page.base.replace("http", "https"):
            assert [page.ask(path, [], Origin=origin) for path in ("/say", "/start", "/events")] == [403] * 3, origin
            assert page.ask("/themes", Origin=origin) == 403, origin
        assert page.ask("/events", [], Origin=None) == 403
        # A name of somebody else's that was pointed at this machine.
        assert page.ask("/themes", Host="evil.example") == 403
        assert page.ask("/say", [], Host="evil.example", Origin="http://evil.example") == 403
        for path in "/../web.py", "/%2e%2e/web.py", "//etc/passwd", "/fonts/../../web.py":
            assert page.ask(path) == 404, path


def test_a_connection_that_is_reset_at_once_leaves_the_server_up(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, "http://127.0.0.1:9/v1")
    with _web(workspace, monkeypatch) as (_, page):
        address = page.base.removeprefix("http://").split(":")
        for _ in range(50):
            with socket.create_connection((address[0], int(address[1]))) as gone:
                gone.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        assert page.ask("/themes") == 200


def test_the_network_is_the_private_one():
    private = {number: web._private(number) for number in (
        "127.0.0.1", "192.168.1.20", "10.0.0.7", "172.31.0.1", "172.32.0.1", "8.8.8.8", "100.64.0.1", "0.0.0.0")}
    assert [number for number, yes in private.items() if yes] == ["127.0.0.1", "192.168.1.20", "10.0.0.7", "172.31.0.1"]


def test_every_page_is_told_the_same_and_js_ends_with_the_server(tmp_path, monkeypatch):
    replies = _script(_call("shell", command="echo $((6*7))"), ({"content": "Done."}, "stop"))
    with model_server(replies) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "shell:eager")
        with _web(workspace, monkeypatch) as (server, page):
            chat = page.chat(workspace)
            page.prompt(chat, "one", "count")
            page.prompt(chat, "one", "count")  # sent again: the answer to the first got lost
            first = page.until("session/request_permission")
            question = json.loads(first[-1][1].split(" ", 1)[1])["id"]
            for choice in "allow", "reject":  # two pages answer the one question
                page.say({"id": question, "result": {"outcome": {"outcome": "selected", "optionId": choice}}})
            rest = page.until('"stopReason"', first[-1][0])
            whole = page.until('"stopReason"')
            js = json.loads(whole[0][1].split(" ", 1)[1])["up"]
            server.send_signal(signal.SIGTERM)
            server.wait(10)
    assert whole == first + rest
    assert [number for number, _ in whole] == list(range(1, len(whole) + 1))
    assert sum('"session/prompt"' in line for _, line in whole) == 1
    assert '"42\\n' in "".join(line for _, line in whole)
    deadline = time.monotonic() + 5
    while Path(f"/proc/{js}").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not Path(f"/proc/{js}").exists()


def test_words_js_did_not_take_stand_in_the_box_again(tmp_path, monkeypatch, browser):
    with model_server(_script(({"content": "Hello."}, "stop"))) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)
        tab = browser.new_page()
        box = tab.locator("textarea[aria-label=Message]")
        holds = "text => document.querySelector('textarea[aria-label=Message]').value === text"
        with _web(workspace, monkeypatch) as (_, page):
            tab.goto(page.base)
            box.fill("hello")
            box.press("Enter")
            tab.get_by_text("Hello.", exact=True).wait_for()
        box.fill("said while the server was away")
        box.press("Enter")
        with _web(workspace, monkeypatch, page.base.rpartition(":")[2]):
            tab.wait_for_function(holds, arg="said while the server was away")
            [chat] = (each for each in session_store.project_folder(workspace).iterdir() if each.is_dir())
            other = _hold(chat)
            try:
                box.press("Enter")
                tab.get_by_text("on its way").wait_for(state="detached")
                box.type("and more")
                tab.wait_for_function(holds, arg="said while the server was away\nand more")
            finally:
                _release(other)


def test_a_question_says_what_it_does_not_show(tmp_path, monkeypatch, browser):
    calls = [
        _call("shell", command="echo " + "a" * 30000 + " THE-END"), _call("shell", command="true", cwd="/THE-END"),
        _call("patch", file_path="note", edits=[{"old_string": f"a{n}", "new_string": f"b{n}"} for n in range(30)]
              + [{"old_string": "c", "new_string": "THE-END"}]),
        _call("write", file_path="note", content="a\n" * 900 + "THE-END"),
        _call("write", file_path="note", content="a" * 9000 + "THE-END"),
        _call("write", file_path="note", content="a" * 3_000_000 + "THE-END"),
    ]
    with model_server(_script(*calls, ({"content": "Done."}, "stop"))) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "'*:eager'")
        with _web(workspace, monkeypatch) as (_, page):
            tab = browser.new_page()
            tab.goto(page.base)
            box = tab.locator("textarea[aria-label=Message]")
            box.fill("hello")
            box.press("Enter")
            for _ in calls:
                asks = tab.locator("section", has=tab.get_by_role("button", name="allow once"))
                every = asks.get_by_role("button", name="show it all")
                every.wait_for()
                assert "THE-END" not in asks.inner_text()
                every.click()
                every.wait_for(state="detached")
                assert "THE-END" in asks.inner_text()
                tab.wait_for_timeout(400)  # a click right after the question came is not taken for an answer
                asks.get_by_role("button", name="reject").click()
            tab.get_by_text("Done.", exact=True).wait_for()


def test_back_closes_the_sheet_then_goes_to_the_chat_before(tmp_path, monkeypatch, browser):
    with model_server(lambda body, _: ({"content": "Yes."}, "stop")) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)
        with _web(workspace, monkeypatch) as (_, page):
            tab = browser.new_page(viewport={"width": 390, "height": 800})
            tab.goto(page.base)
            chats, title = tab.get_by_role("navigation", name="Chats"), tab.locator(".head")
            box = tab.locator("textarea[aria-label=Message]")
            box.fill("the first")
            box.press("Enter")
            tab.get_by_text("Yes.", exact=True).wait_for()
            tab.get_by_role("button", name="chats").click()
            chats.wait_for()
            tab.go_back()
            chats.wait_for(state="hidden")
            title.get_by_text("the first").wait_for()
            tab.get_by_role("button", name="chats").click()
            chats.get_by_role("button", name="new").click()
            tab.keyboard.type(f"{workspace}\n")
            title.get_by_text("new chat").wait_for()
            tab.go_back()
            title.get_by_text("the first").wait_for()


def test_hostile_text_stays_text(tmp_path, monkeypatch, browser):
    replies = _script(({"content": f"# {HOSTILE}\n\n{HOSTILE}\n\n- {HOSTILE}\n\n|a|\n|-|\n|{HOSTILE}|\n\n```html\n{HOSTILE}\n```\n"}, "stop"))
    with model_server(replies) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)
        with _web(workspace, monkeypatch) as (_, page):
            tab = browser.new_page(viewport={"width": 1400, "height": 2500})
            tab.goto(page.base)
            box = tab.locator("textarea[placeholder]:not([placeholder=''])")
            box.fill(HOSTILE)
            box.press("Enter")
            tab.locator(".row pre", has_text="onload").wait_for()
            text, bad = tab.evaluate("""() => [document.body.innerText, [...document.body.querySelectorAll('*')].filter((e) =>
                e.matches('script,svg,iframe') || [...e.attributes].some((a) => a.name.startsWith('on'))
                || /^(?!https?:|mailto:|data:image)/i.test(e.href || e.src || 'http:')).map((e) => e.outerHTML)]""")
    assert text.count("<script>alert(1)") > 5  # it is there, to be read
    assert bad == []
