from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import time
import urllib.request
from pathlib import Path

import pytest
from PIL import Image
from turn_driver import config, reply

from js import capped_process, paths, runtime, tool_binaries
from js.toolkit import browser as browser_module, terminal
from js.toolkit.browser import browser_probe
from js.toolkit.core import ToolContext
from js.toolkit.registry import build_default_registry
from js.toolkit.terminal import (
    WAIT_MS_DEFAULT,
    close_terminal_sessions,
    terminal_session,
    terminal_snapshot,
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
    answer = _ok(terminal_session(**call))
    assert time.monotonic() - begun < WAIT_MS_DEFAULT / 1000, answer
    return answer


@pytest.mark.usefixtures("either_engine")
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

        sent = _ok(terminal_session(action="send", session="demo", text="hello", keys="enter",
                                    wait_for="^got:", view="diff", context=context))
        assert "got:hello" in sent
        assert "ready" not in sent  # a row that did not change

        listed = terminal_session(action="list", context=context)
        assert "demo" in listed and "printf" in listed

        process = context.terminal_sessions["demo"].process
        _ok(terminal_session(action="stop", session="demo", context=context))
        assert process.poll() is not None
        assert "demo" not in _ok(terminal_session(action="list", context=context))
    finally:
        close_terminal_sessions(context)


@pytest.mark.usefixtures("either_engine")
def test_ctrl_c_reaches_the_foreground_job_and_job_control_works(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", command="bash --norc -i", context=context))
        _in_time(action="send", text="sleep 30; echo FINISHED\n", until="fg:sleep", context=context)
        _in_time(action="send", keys="ctrl-c", text="", until="fg:bash", context=context)
        answered = _ok(terminal_session(action="send", text="echo rc=$?\n", wait_for="^rc=",
                                        context=context))
        assert "rc=130" in answered
        assert "FINISHED" not in answered

        _ok(terminal_session(action="send", text="sleep 30\n", wait_ms=300, context=context))
        stopped = _ok(terminal_session(action="send", keys="ctrl-z", context=context))
        assert "Stopped" in stopped  # bash's own word
        _in_time(action="send", actions=[{"text": "fg\n"}, {"pause_ms": 200}, {"signal": "INT"}],
                 until="fg:bash", context=context)
    finally:
        close_terminal_sessions(context)


def test_a_terminal_report_over_the_result_cap_is_cut_to_it(tmp_path):
    context = ToolContext(cwd=tmp_path, max_tool_result_bytes=300)
    try:
        report = terminal_session(action="start", session="long", command="seq 1 500; sleep 5",
                                  wait_ms=300, context=context)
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
        _ok(terminal_session(action="start", session="same-name", command="printf first; sleep 5",
                             wait_ms=0, context=first))
        assert terminal_session(action="look", session="same-name", context=second).startswith("ERROR:")
        assert "same-name" not in _ok(terminal_session(action="list", context=second))
    finally:
        close_terminal_sessions(first)
        close_terminal_sessions(second)


def test_terminal_replacement_keeps_running_session_when_cwd_is_invalid(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", session="main", command="cat", wait_ms=0, context=context))
        failed = terminal_session(action="start", session="main", command="printf replacement",
                                  cwd="missing", context=context)

        assert failed.startswith("ERROR:")
        assert str(tmp_path / "missing") in failed
        assert context.terminal_sessions["main"].command == "cat"
        # The session started without a wait: its shell may not have run cat yet.
        _in_time(action="look", session="main", until="fg:cat", context=context)
    finally:
        close_terminal_sessions(context)


@pytest.mark.usefixtures("either_engine")
def test_terminal_replacement_keeps_running_session_when_spawn_fails(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", session="main", command="cat", wait_ms=0, context=context))
        context.terminal_shell_program = str(tmp_path / "no-such-shell")
        failed = terminal_session(action="start", session="main", command="printf replacement",
                                  context=context)

        assert failed.startswith("ERROR:")
        assert "no-such-shell" in failed
        assert context.terminal_sessions["main"].command == "cat"
        assert context.terminal_sessions["main"].process.poll() is None
    finally:
        close_terminal_sessions(context)


def test_without_the_engine_a_terminal_works_and_a_picture_names_the_command_that_builds_it(tmp_path, monkeypatch):
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(tool_binaries, "TOOLS_DIR", tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")  # an installed js has its parts on it
    try:
        assert "ran here" in _ok(terminal_session(action="start", command="echo ran here; sleep 5",
                                                  until="fg:sleep", context=context))
        for refused in (terminal_snapshot(context=context),
                        terminal_session(action="send", actions=[{"click": {"row": 1, "col": 1}}], context=context)):
            assert refused.startswith("ERROR:")
            assert "js-term" in refused and "just install" in refused
    finally:
        close_terminal_sessions(context)


def test_terminal_snapshot_output_is_not_credited_to_later_input(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(
            action="start", session="main",
            command="stty -echo; sleep 0.15; printf 'BANNER_PRINTED_BY_ITSELF\\n'; exec cat >/dev/null",
            wait_ms=0, context=context,
        ))
        terminal_snapshot(session="main", wait_ms=1000, context=context)
        sent = _ok(terminal_session(action="send", session="main", keys="q", view="diff", context=context))

        assert "BANNER_PRINTED_BY_ITSELF" not in sent
    finally:
        close_terminal_sessions(context)


@pytest.mark.usefixtures("either_engine")
def test_terminal_look_answers_at_once_and_waits_when_asked(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", command="sleep 0.5; printf 'HELLO_FROM_CHILD\\n'; sleep 5",
                             wait_ms=0, context=context))
        started = time.monotonic()
        early = _ok(terminal_session(action="look", context=context))
        assert time.monotonic() - started < 0.4
        assert "HELLO_FROM_CHILD" not in early

        later = _ok(terminal_session(action="look", wait_for="HELLO", context=context))
        assert "HELLO_FROM_CHILD" in later
    finally:
        close_terminal_sessions(context)


@pytest.mark.usefixtures("either_engine")
def test_terminal_renders_a_multibyte_code_point_split_across_reads(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        # The two halves of U+1F98D (the gorilla emoji) arrive in separate
        # writes with a pause between them.
        _ok(terminal_session(
            action="start", session="split",
            command="printf '\\360\\237'; sleep 0.5; printf '\\246\\215 END\\n'; sleep 5",
            wait_ms=0, context=context,
        ))
        rest = _ok(terminal_session(action="look", session="split", wait_for="END", context=context))
        assert "🦍 END" in rest
        assert "\ufffd" not in rest
    finally:
        close_terminal_sessions(context)


@pytest.mark.usefixtures("either_engine")
def test_terminal_scrollback_keeps_what_scrolled_off(tmp_path):
    context = ToolContext(cwd=tmp_path, terminal_rows=10)
    try:
        _ok(terminal_session(action="start", command="seq 1 100; sleep 5", until="quiet:200",
                             context=context))
        found = _ok(terminal_session(action="look", view="scrollback", search="^4[0-2]$",
                                     context=context))
        assert [row[-2:] for row in found.splitlines() if row[-2:].isdigit()] == ["40", "41", "42"]
        assert terminal_session(action="send", view="scrollback", keys="q",
                                context=context).startswith("ERROR:")
    finally:
        close_terminal_sessions(context)


@pytest.mark.usefixtures("either_engine")
def test_terminal_resize_reaches_the_program(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", command="bash --norc -i", cols=80, rows=24, context=context))
        _ok(terminal_session(action="resize", cols=100, rows=30, context=context))
        sized = _ok(terminal_session(action="send", text="stty size\n", wait_for="^30 1..$", context=context))
        assert "30 100" in sized
    finally:
        close_terminal_sessions(context)


def test_terminal_snapshot_validates_path_before_numbering(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", session="shot", command="printf 'OUTPUT\\n'; sleep 5",
                             wait_ms=0, context=context))
        state = context.terminal_sessions["shot"]

        for bad in ("bad.txt", "still-bad.jpg"):
            refused = terminal_snapshot(session="shot", output_path=bad, context=context)
            assert refused.startswith("ERROR:") and ".png" in refused
        assert state.snapshot_n == 0

        terminal_snapshot(session="shot", wait_ms=500, context=context)
        assert len(list(paths.terminal_snapshots_dir().glob("*.png"))) == 1
        assert state.snapshot_n == 1
    finally:
        close_terminal_sessions(context)


def test_terminal_dimensions_are_rejected_outside_start(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", session="main", command="sleep 5", wait_ms=0,
                             context=context))

        result = terminal_session(action="look", session="main", cols=120, rows=50, context=context)

        assert result.startswith("ERROR:")
        assert "cols" in result and "rows" in result
    finally:
        close_terminal_sessions(context)


@pytest.mark.parametrize("until,wait_for", [("later", ""), ("gone", ""), ("exit", "x")])
def test_terminal_until_is_checked(tmp_path, until, wait_for):
    result = terminal_session(action="look", until=until, wait_for=wait_for,
                              context=ToolContext(cwd=tmp_path))
    assert result.startswith("ERROR:")


def test_terminal_snapshot_writes_png_and_uses_image_result(tmp_path):
    context = ToolContext(cwd=tmp_path, vision_enabled=True)
    try:
        _ok(terminal_session(action="start", session="picture",
                             command="printf '\\033[31mRED\\033[0m\\n'; sleep 5", wait_ms=250,
                             context=context))
        result = terminal_snapshot(session="picture", output_path="shot.png", context=context)
        assert result.startswith("IMAGE_RESULT\t")
        target = tmp_path / "shot.png"
        with Image.open(target) as image:
            assert image.format == "PNG"
            assert image.width > 100
            assert image.height > 100
    finally:
        close_terminal_sessions(context)


def test_terminal_snapshot_draws_colour_and_the_cursor(tmp_path):
    """Red text is drawn red, and the cursor is drawn and moves."""
    context = ToolContext(cwd=tmp_path)
    try:
        _ok(terminal_session(action="start", cols=20, rows=3,
                             command="printf '\\033[31mRRRR\\033[0m'; read x; printf '\\r\\033[10C'; read y",
                             context=context))
        terminal_snapshot(output_path="a.png", context=context)
        _ok(terminal_session(action="send", keys="enter", context=context))
        terminal_snapshot(output_path="b.png", context=context)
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
