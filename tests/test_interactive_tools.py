from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from PIL import Image
from turn_driver import config, reply

from js import capped_process, paths, runtime
from js.toolkit import browser as browser_module, terminal
from js.toolkit.browser import browser_probe
from js.toolkit.core import ToolContext
from js.toolkit.registry import build_default_registry
from js.toolkit.terminal import (
    TIMEOUT_MS_DEFAULT,
    close_terminal_sessions,
    ptyd,
)

pytestmark = pytest.mark.usefixtures("chromium_cache")


def _chromium_is_installed() -> bool:
    """Report whether the Chromium build browser_probe drives is on disk.

    The `browser` extra installs the playwright Python package; the browser is a
    separate download that `just install-browser` fetches. Importing playwright
    therefore proves nothing about whether a probe can launch.
    """
    if importlib.util.find_spec("playwright") is None:
        return False
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        return Path(driver.chromium.executable_path).exists()


_needs_chromium = pytest.mark.skipif(
    not _chromium_is_installed(),
    reason="Chromium build is missing; run `just install-browser`",
)


def _payload(result: str) -> dict:
    assert not result.startswith("ERROR:"), result
    return json.loads(result)


def _error_payload(result: str) -> dict:
    assert result.startswith("ERROR:"), result
    return json.loads(result.split("\n", 1)[1])


def test_browser_probe_reports_optional_backend_when_playwright_is_missing(
    tmp_path, monkeypatch
):
    real_import = __import__

    def import_without_playwright(name, *args, **kwargs):
        if name == "playwright.sync_api":
            raise ImportError
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", import_without_playwright)

    result = browser_probe(target="unused", context=ToolContext(cwd=tmp_path))

    assert result.startswith("ERROR:")
    assert "playwright" in result.lower()


@pytest.mark.parametrize("name", [tool.name for tool in (*terminal.tools(), *browser_module.tools())])
def test_an_interactive_tools_schema_names_what_its_handler_takes(name):
    tool = build_default_registry().resolve(name)

    arguments = dict(inspect.signature(tool.handler).parameters)
    del arguments["context"]
    assert set(tool.params) == set(arguments)
    assert set(tool.required) == {name for name, argument in arguments.items() if argument.default is argument.empty}


def _ok(result: str) -> str:
    assert not result.startswith("ERROR:"), result
    return result


def _in_time(**call) -> str:
    """The answer to a call that got what it waits for before its wait ran out."""
    begun = time.monotonic()
    answer = _ok(ptyd(**call))
    assert time.monotonic() - begun < TIMEOUT_MS_DEFAULT / 1000, answer
    return answer


def test_terminal_sessions_are_real_persistent_ptys_and_accept_keys(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        # The answer comes as the program reads its input.
        started = _in_time(
            action="start", session="demo",
            command="printf 'ready\\n'; read line; printf 'got:%s\\n' \"$line\"; sleep 10",
            context=context,
        )
        assert "ready" in started

        sent = _ok(ptyd(action="do", actions=[{"text": "hello"}, {"key": "enter"}], session="demo",
                                    until={"regex": "^got:"}, view="diff", context=context))
        assert "got:hello" in sent
        assert "ready" not in sent  # a row that did not change

        listed = ptyd(action="list", context=context)
        assert "demo" in listed and "printf" in listed

        process = context.terminal_sessions["demo"].process
        _ok(ptyd(action="stop", session="demo", context=context))
        assert process.poll() is not None
        assert "demo" not in _ok(ptyd(action="list", context=context))
    finally:
        close_terminal_sessions(context)


def test_ctrl_c_reaches_the_foreground_job_and_job_control_works(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(ptyd(action="start", command="bash --norc -i", context=context))
        _in_time(action="do", actions=[{"text": "sleep 30; echo FINISHED\n"}], until={"foreground": "sleep"}, context=context)
        _in_time(action="do", actions=[{"key": "ctrl-c"}], until={"foreground": "bash"}, context=context)
        answered = _ok(ptyd(action="do", actions=[{"text": "echo rc=$?\n"}], until={"regex": "^rc="},
                                        context=context))
        assert "rc=130" in answered
        assert "FINISHED" not in answered

        _ok(ptyd(action="do", actions=[{"text": "sleep 30\n"}], timeout_ms=300, context=context))
        stopped = _ok(ptyd(action="do", actions=[{"key": "ctrl-z"}], context=context))
        assert "Stopped" in stopped  # bash's own word
        _in_time(action="do", actions=[{"text": "fg\n"}, {"pause_ms": 200}, {"signal": "INT"}],
                 until={"foreground": "bash"}, context=context)
    finally:
        close_terminal_sessions(context)


def test_a_terminal_report_over_the_result_cap_is_cut_to_it(tmp_path):
    context = ToolContext(cwd=tmp_path, max_tool_result_bytes=300)
    try:
        report = ptyd(action="start", session="long", command="seq 1 500; sleep 5",
                                  timeout_ms=300, context=context)
    finally:
        close_terminal_sessions(context)

    assert len(report.encode("utf-8")) <= 300
    assert capped_process.truncation_marker(300, "TOOL_RESULT_MAX") in report


def test_terminal_session_state_is_isolated_by_tool_context(tmp_path):
    first = ToolContext(cwd=tmp_path / "first")
    second = ToolContext(cwd=tmp_path / "second")
    first.cwd.mkdir()
    second.cwd.mkdir()
    try:
        _ok(ptyd(action="start", session="same-name", command="printf first; sleep 5",
                             timeout_ms=0, context=first))
        assert ptyd(action="view", session="same-name", context=second).startswith("ERROR:")
        assert "same-name" not in _ok(ptyd(action="list", context=second))
    finally:
        close_terminal_sessions(first)
        close_terminal_sessions(second)


def test_terminal_replacement_stops_the_old_program_before_the_new_one_runs(tmp_path):
    context = ToolContext(cwd=tmp_path)
    held = "flock -n held -c 'echo got it; sleep 300' || echo held by another"
    try:
        for _ in range(2):
            shown = ptyd("start", command=held, until={"regex": "^(got it|held)"}, context=context)
            assert "got it" in shown and "held by another" not in shown.split("\n", 1)[1]
    finally:
        close_terminal_sessions(context)


def test_a_session_whose_start_or_do_waits_can_be_stopped_and_replaced(tmp_path):
    context, answers = ToolContext(cwd=tmp_path), []

    def held() -> bool:
        state = context.terminal_sessions.get("main")
        if state is None or not state.running():
            return False
        if state.lock.acquire(blocking=False):
            state.lock.release()
            return False
        return True

    def waits(*call, **args):
        thread = threading.Thread(target=lambda: answers.append(
            ptyd(*call, until={"text": "never"}, timeout_ms=60000, context=context, **args)))
        thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not held():
            time.sleep(0.02)
        return thread

    try:
        first = waits("start", command="sleep 300")
        ptyd("stop", context=context)
        first.join(10)
        assert context.terminal_sessions == {}
        _ok(ptyd("start", command="sleep 300", timeout_ms=0, context=context))
        second = waits("do")
        _ok(ptyd("start", command="cat", timeout_ms=0, context=context))
        second.join(10)
        assert len(answers) == 2
        # The call that waited on the old session has not taken the new one's name.
        assert context.terminal_sessions["main"].command == "cat" and context.terminal_sessions["main"].running()
        _ok(ptyd("start", command="echo done", until={"exit": True}, context=context))
        assert not context.terminal_sessions["main"].running()
    finally:
        close_terminal_sessions(context)


@pytest.mark.parametrize("refused", [
    {"cwd": "missing"}, {"shell": "no-such-shell"}, {"until": {"regex": "("}}, {"command": "echo a\0b"},
    {"command": "echo " + "x" * 200_000}])
def test_terminal_replacement_keeps_running_session_when_the_start_is_refused(tmp_path, refused):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(ptyd(action="start", session="main", command="cat", timeout_ms=0, context=context))
        call = {"command": "printf replacement", **refused}
        context.terminal_shell_program = call.pop("shell", "")
        failed = ptyd("start", **call, context=context)

        assert failed.startswith("ERROR:")
        assert context.terminal_sessions["main"].command == "cat"
        # The session started without a wait: its shell may not have run cat yet.
        _in_time(action="do", session="main", until={"foreground": "cat"}, view="full", context=context)
    finally:
        close_terminal_sessions(context)


def test_what_js_says_as_the_repl_starts_is_on_its_screen(tmp_path):
    agent = tmp_path / ".js" / "etc" / "agents" / "typo"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools: [shel:eager]\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("Hi.\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    try:
        shown = _ok(ptyd("start", command=f"HOME={tmp_path} JS_HOME={tmp_path}/.js {sys.executable} -m js -a typo",
                         until={"text": "\u276f"}, timeout_ms=60_000, context=context))
        assert "alt-screen" in shown and "shel:eager" in shown
    finally:
        close_terminal_sessions(context)


def test_a_missing_engine_names_the_command_that_builds_it(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "engine_path", lambda: tmp_path / "js-term")
    result = ptyd(action="start", command="true", context=ToolContext(cwd=tmp_path))
    assert result.startswith("ERROR:")
    assert str(tmp_path / "js-term") in result
    assert "just install" in result


def test_a_screenshots_output_is_not_credited_to_later_input(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(ptyd(
            action="start", session="main",
            command="stty -echo; sleep 0.15; printf 'BANNER_PRINTED_BY_ITSELF\\n'; exec cat >/dev/null",
            timeout_ms=0, context=context,
        ))
        ptyd("do", until={"text": "BANNER"}, context=context)
        ptyd("screenshot", context=context)
        sent = _ok(ptyd(action="do", actions=[{"key": "q"}], session="main", view="diff", context=context))

        assert "BANNER_PRINTED_BY_ITSELF" not in sent
    finally:
        close_terminal_sessions(context)


def test_terminal_view_answers_at_once_and_waits_when_asked(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(ptyd(action="start", command="sleep 0.5; printf 'HELLO_FROM_CHILD\\n'; sleep 5",
                             timeout_ms=0, context=context))
        started = time.monotonic()
        early = _ok(ptyd(action="view", context=context))
        assert time.monotonic() - started < 0.4
        assert "HELLO_FROM_CHILD" not in early

        later = _ok(ptyd(action="do", until={"regex": "HELLO"}, view="full", context=context))
        assert "HELLO_FROM_CHILD" in later
    finally:
        close_terminal_sessions(context)


def test_terminal_renders_a_multibyte_code_point_split_across_reads(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        # The two halves of U+1F98D (the gorilla emoji) arrive in separate
        # writes with a pause between them.
        _ok(ptyd(
            action="start", session="split",
            command="printf '\\360\\237'; sleep 0.5; printf '\\246\\215 END\\n'; sleep 5",
            timeout_ms=0, context=context,
        ))
        rest = _ok(ptyd(action="do", session="split", until={"regex": "END"}, view="full", context=context))
        assert "🦍 END" in rest
        assert "\ufffd" not in rest
    finally:
        close_terminal_sessions(context)


def test_terminal_scrollback_keeps_what_scrolled_off(tmp_path):
    context = ToolContext(cwd=tmp_path, terminal_rows=10)
    try:
        _ok(ptyd(action="start", command="seq 1 100; sleep 5", until={"quiet_ms": 200},
                             context=context))
        found = _ok(ptyd(action="view", view="scrollback", search="^4[0-2]$",
                                     context=context))
        assert [row[-2:] for row in found.splitlines() if row[-2:].isdigit()] == ["40", "41", "42"]
        assert ptyd(action="do", actions=[{"key": "q"}], view="scrollback",
                                context=context).startswith("ERROR:")
    finally:
        close_terminal_sessions(context)


def test_terminal_resize_reaches_the_program(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(ptyd(action="start", command="bash --norc -i", cols=80, rows=24, context=context))
        _ok(ptyd(action="do", actions=[{"resize": {"cols": 100, "rows": 30}}], context=context))
        sized = _ok(ptyd(action="do", actions=[{"text": "stty size\n"}], until={"regex": "^30 1..$"}, context=context))
        assert "30 100" in sized
    finally:
        close_terminal_sessions(context)


def test_two_agents_screenshots_of_one_session_name_are_two_files(tmp_path):
    agents = [ToolContext(cwd=tmp_path), ToolContext(cwd=tmp_path)]
    try:
        for n, context in enumerate(agents):
            _ok(ptyd("start", command=f"printf 'AGENT {n}\\n'; sleep 5", until={"text": f"AGENT {n}"}, context=context))
        assert ptyd("screenshot", path="bad.jpg", context=agents[0]).startswith("ERROR:")
        shown = [_ok(ptyd("screenshot", context=context)) for context in (*agents, agents[0])]
    finally:
        for context in agents:
            close_terminal_sessions(context)
    drawn = list(paths.terminal_snapshots_dir().glob("*/*.png"))
    assert len(drawn) == 3
    assert all(any(str(path) in answer for path in drawn) for answer in shown)


@pytest.mark.parametrize("call", [
    {"action": "view", "cols": 120}, {"action": "stop", "until": {"exit": True}}, {"action": "view", "search": "x"},
    {"action": "do", "view": "scrollback"}, {"action": "do", "until": {"gone": True}},
    {"action": "do", "until": {"text": "x", "exit": True}},
])
def test_an_argument_that_would_do_nothing_is_refused(tmp_path, call):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(ptyd("start", command="sleep 5", timeout_ms=0, context=context))
        assert ptyd(**call, context=context).startswith("ERROR:")
        assert "main" in context.terminal_sessions
    finally:
        close_terminal_sessions(context)


def test_a_screenshot_writes_png_and_uses_image_result(tmp_path):
    context = ToolContext(cwd=tmp_path, vision_enabled=True)
    try:
        _ok(ptyd(action="start", session="picture",
                             command="printf '\\033[31mRED\\033[0m\\n'; sleep 5", timeout_ms=250,
                             context=context))
        result = ptyd("screenshot", session="picture", path="shot.png", context=context)
        assert result.startswith("IMAGE_RESULT\t")
        target = tmp_path / "shot.png"
        with Image.open(target) as image:
            assert image.format == "PNG"
            assert image.width > 100
            assert image.height > 100
    finally:
        close_terminal_sessions(context)


def test_a_screenshot_draws_colour_and_the_cursor(tmp_path):
    """Red text is drawn red, and the cursor is drawn and moves."""
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(ptyd(action="start", cols=20, rows=3,
                             command="printf '\\033[31mRRRR\\033[0m'; read x; printf '\\r\\033[10C'; read y",
                             context=context))
        ptyd("screenshot", path="a.png", context=context)
        _ok(ptyd(action="do", actions=[{"key": "enter"}], context=context))
        ptyd("screenshot", path="b.png", context=context)
    finally:
        close_terminal_sessions(context)

    def pixels(name):
        with Image.open(tmp_path / name) as image:
            rgb = image.convert("RGB")
            return rgb.width, [rgb.getpixel((x, y)) for y in range(rgb.height) for x in range(rgb.width)]

    width, first = pixels("a.png")
    _, second = pixels("b.png")
    assert any(r > 150 and g < 100 and b < 100 for r, g, b in first), "no red text"

    # Only the cursor differs: it left the cell after the four letters for the eleventh.
    moved = {i % width for i, (before, after) in enumerate(zip(first, second, strict=True)) if before != after}
    cell = width / 20
    assert moved and max(moved) - min(moved) > 5 * cell
    assert not [x for x in moved if 7 * cell < x < 9 * cell]


def test_local_probe_server_returns_empty_favicon(tmp_path):
    target = tmp_path / "index.html"
    target.write_text("<p>clean</p>", encoding="utf-8")
    server, url = browser_module._start_local_server(target, ToolContext(cwd=tmp_path))
    try:
        favicon_url = url.rsplit("/", 1)[0] + "/favicon.ico"
        with urllib.request.urlopen(favicon_url) as response:
            assert response.status == 204
            assert response.read() == b""
    finally:
        server.shutdown()
        server.server_close()


def test_local_probe_directory_listing_respects_jail_hide(tmp_path, monkeypatch):
    from js import jail

    root = tmp_path / "web"
    root.mkdir()
    private = tmp_path / "private"
    private.mkdir()
    (root / "public.txt").write_text("public")
    hidden = root / "private-name.txt"
    hidden.write_text("secret")
    monkeypatch.setattr(jail, "ACTIVE", jail.Jail(root=root, private=private, bwrap="bwrap"))
    context = ToolContext(cwd=root)
    context.jail_hide = (str(hidden),)

    server, url = browser_module._start_local_server(root, context)
    try:
        with urllib.request.urlopen(url) as response:
            listing = response.read().decode()
        assert "public.txt" in listing
        assert hidden.name not in listing
    finally:
        server.shutdown()
        server.server_close()


def test_browser_probe_closes_local_server_when_output_setup_fails(
    tmp_path, monkeypatch
):
    target = tmp_path / "index.html"
    target.write_text("<p>unused</p>", encoding="utf-8")
    events: list[str] = []

    class FakeServer:
        def shutdown(self):
            events.append("shutdown")

        def server_close(self):
            events.append("server_close")

    monkeypatch.setattr(
        browser_module,
        "_start_local_server",
        lambda path, context: (FakeServer(), "http://127.0.0.1:12345/index.html"),
    )
    context = ToolContext(cwd=tmp_path)

    def fail_output(_path):
        raise PermissionError("read-only output directory")

    monkeypatch.setattr(context, "changed", fail_output)

    report = _error_payload(browser_probe(target=str(target), context=context))

    assert "PermissionError" in report["error"]
    assert events == ["shutdown", "server_close"]


@_needs_chromium
def test_browser_probe_opens_local_html_clicks_and_reports_visual_state(tmp_path):
    target = tmp_path / "index.html"
    target.write_text(
        """<!doctype html>
        <html><body style="margin:0;background:rgb(180,0,0)">
        <button id="go" style="font-size:40px">Go Blue</button>
        <button id="noop" style="font-size:40px">No Op</button>
        <script>
        console.error('probe-console-error');
        document.getElementById('go').onclick = () => {
          document.body.style.background = 'rgb(0,0,180)';
          document.getElementById('go').textContent = 'Changed';
        };
        document.getElementById('noop').onclick = () => {};
        document.addEventListener('keydown', event => {
          if (event.key === 'x') document.body.style.background = 'rgb(0,180,0)';
        });
        setTimeout(() => { throw new Error('probe-page-error'); }, 10);
        </script></body></html>""",
        encoding="utf-8",
    )
    context = ToolContext(cwd=tmp_path)

    report = _payload(
        browser_probe(
            target=str(target),
            click="go blue>no op",
            press="x",
            hold_ms=50,
            settle_ms=150,
            viewport_width=640,
            viewport_height=480,
            context=context,
        )
    )

    assert "error" not in report, report.get("error")
    assert len(report["frames"]) == 4
    assert report["clicked"] == [
        {"pattern": "go blue", "text": "Go Blue"},
        {"pattern": "no op", "text": "No Op"},
    ]
    assert report["frames"][1]["changed_pct_from_previous"] > 50
    assert report["frames"][2]["changed_pct_from_previous"] < 5
    assert report["frames"][3]["changed_pct_from_previous"] > 50
    assert report["changed_pixel_percentages"][0] > 50
    assert report["changed_pixel_percentages"][1] < 5
    assert report["changed_pixel_percentages"][2] > 50
    assert report["pressed"] == "x"
    assert report["webgl"]["webgl"] or report["webgl"]["webgl2"]
    assert any("probe-console-error" in error for error in report["console_errors"])
    assert any("probe-page-error" in error for error in report["page_errors"])
    for frame in report["frames"]:
        path = Path(frame["path"])
        assert path.is_file()
        with Image.open(path) as image:
            assert list(image.size) == frame["dimensions"]
    assert Path(report["output_dir"]).parent == paths.browser_probes_dir()
    assert not (tmp_path / "browser-probes").exists()


@_needs_chromium
def test_browser_probe_pins_page_region_when_click_creates_canvas(tmp_path):
    target = tmp_path / "creates-canvas.html"
    target.write_text(
        """<!doctype html><html><body style="margin:0">
        <button style="font-size:40px">Play</button>
        <script>
        document.querySelector('button').onclick = () => {
          document.body.innerHTML = '<canvas width="600" height="400"></canvas>';
          const canvas = document.querySelector('canvas');
          canvas.getContext('2d').fillRect(0, 0, 600, 400);
        };
        </script></body></html>""",
        encoding="utf-8",
    )
    context = ToolContext(cwd=tmp_path)

    report = _payload(
        browser_probe(
            target=str(target),
            click="play",
            settle_ms=50,
            viewport_width=800,
            viewport_height=600,
            context=context,
        )
    )

    assert [frame["region"] for frame in report["frames"]] == ["page", "page"]
    assert report["frames"][0]["dimensions"] == report["frames"][1]["dimensions"]
    assert len(report["changed_pixel_percentages"]) == 1
    assert report["changed_pixel_percentages"][0] > 0


@_needs_chromium
def test_browser_probe_reports_why_pinned_canvas_dimensions_changed(tmp_path):
    target = tmp_path / "resizes-canvas.html"
    target.write_text(
        """<!doctype html><html><body>
        <button>Resize</button><canvas width="400" height="300"></canvas>
        <script>
        document.querySelector('button').onclick = () => {
          const canvas = document.querySelector('canvas');
          canvas.width = 500;
          canvas.getContext('2d').fillRect(0, 0, 500, 300);
        };
        </script></body></html>""",
        encoding="utf-8",
    )
    context = ToolContext(cwd=tmp_path)

    report = _payload(
        browser_probe(
            target=str(target),
            click="resize",
            settle_ms=50,
            context=context,
        )
    )

    assert report["frames"][1]["changed_pct_from_previous"] is None
    assert report["frames"][1]["change_unavailable_reason"] == "dimensions_changed"
    assert report["pixel_change_unavailable"] == [
        {"label": report["frames"][1]["label"], "reason": "dimensions_changed"}
    ]


@_needs_chromium
@pytest.mark.parametrize(("clicked", "region"), [
    ("document.querySelector('canvas').replaceWith(Object.assign(document.createElement('canvas'),"
     "{id: 'second', width: 400, height: 300}))", "canvas"),
    ("location.href = 'next.html'", "page"),
])
def test_browser_probe_goes_on_after_a_click_replaces_the_canvas_or_leaves_it(tmp_path, clicked, region):
    (tmp_path / "next.html").write_text("<!doctype html><button>End</button>", encoding="utf-8")
    target = tmp_path / "game.html"
    target.write_text(
        f"""<!doctype html><html><body><button id="start">Start</button><button>End</button>
        <canvas id="first" width="400" height="300"></canvas>
        <script>document.getElementById('start').onclick = () => {{ {clicked} }};</script></body></html>""",
        encoding="utf-8",
    )

    report = _payload(browser_probe(target=str(target), click="start>end", settle_ms=100,
                                    context=ToolContext(cwd=tmp_path)))

    assert "error" not in report, report["error"]
    assert [frame["region"] for frame in report["frames"]] == ["canvas", region, region]
    assert [step["text"] for step in report["clicked"]] == ["Start", "End"]
    changed = report["frames"][1].get("change_unavailable_reason") == "region_changed"
    assert changed == (region == "page")


@_needs_chromium
def test_browser_probe_draws_a_bare_svg(tmp_path):
    target = tmp_path / "drawing.svg"
    target.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 9 9"><rect width="5" height="9" fill="red"/></svg>',
                      encoding="utf-8")

    report = _payload(browser_probe(target=str(target), settle_ms=0, context=ToolContext(cwd=tmp_path)))

    assert "error" not in report and report["frames"][0]["unique_colors"] > 1


@_needs_chromium
def test_browser_probe_total_navigation_failure_is_an_error_result(tmp_path):
    result = browser_probe(
        target="http://127.0.0.1:9/nope",
        settle_ms=0,
        context=ToolContext(cwd=tmp_path),
    )

    report = _error_payload(result)
    assert report["error"]
    assert report["frames"] == []


@_needs_chromium
def test_browser_probe_caps_errors_and_returns_parseable_json(tmp_path):
    target = tmp_path / "many-errors.html"
    target.write_text(
        """<!doctype html><html><body><p>visible frame</p><script>
        for (let i = 0; i < 200; i++) console.error(`error-${i}-${'x'.repeat(200)}`);
        </script></body></html>""",
        encoding="utf-8",
    )
    context = ToolContext(cwd=tmp_path, max_tool_result_bytes=5_000)

    result = browser_probe(target=str(target), settle_ms=0, context=context)
    report = _payload(result)

    assert len(result.encode("utf-8")) <= context.max_tool_result_bytes
    assert report["frames"]
    assert report["webgl"]
    assert len(report["console_errors"]) + report["console_errors_dropped"] == 200


@_needs_chromium
def test_browser_probe_runs_when_the_runtime_dispatches_it_on_a_live_loop(
    tmp_path, monkeypatch
):
    """The runtime runs sync leaf handlers off the loop thread. Playwright's sync
    API refuses to start on the loop thread, so dispatching there used to return
    an empty `browser probe failed` report."""
    target = tmp_path / "index.html"
    target.write_text(
        "<html><body style='background:rgb(10,20,30)'>probe</body></html>",
        encoding="utf-8",
    )
    streamed = iter([
        reply(("c1", "tool_discovery", json.dumps({"load": "native:browser_probe"}))),
        reply(("c2", "browser_probe", json.dumps({"target": str(target), "settle_ms": 0}))),
        reply(text="done"),
    ])
    monkeypatch.setattr(
        runtime.model_client, "stream_model_async", lambda **_kwargs: next(streamed)
    )
    messages = [{"role": "user", "content": "probe the page"}]

    asyncio.run(runtime.run_turn_async(
        config(tmp_path), "system", messages, runtime.Telemetry(None),
        tool_registry=build_default_registry(),
        tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
    ))

    probe = next(message for message in messages if message.get("tool_call_id") == "c2")
    assert not probe["content"].startswith("ERROR"), probe["content"]
    report = json.loads(probe["content"])
    assert report["frames"]
    assert report["frames"][0]["dimensions"]
