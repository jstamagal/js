"""The eval dashboard's server: following a run's files, and what it serves."""

from __future__ import annotations

import json
import shutil
import socket
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))

from evaldash import adapter, export, sample, serve  # noqa: E402


def _rig_line(t_ns: int, **rec) -> str:
    return json.dumps({"t_ns": t_ns, **rec}) + "\n"


def test_follower_holds_a_partial_line_until_it_ends(tmp_path):
    rig = tmp_path / "rig.jsonl"
    follower = serve.Follower(adapter.Run(tmp_path))
    line = _rig_line(1, ev="cell_start", cell="c01")
    rig.write_text(line[:10])
    assert follower.poll() == []
    with rig.open("a") as fh:
        fh.write(line[10:])
    [event] = follower.poll()
    assert event["type"] == "cell"
    assert follower.poll() == []


def test_follower_reads_a_replaced_file_from_the_start(tmp_path):
    rig = tmp_path / "rig.jsonl"
    follower = serve.Follower(adapter.Run(tmp_path))
    rig.write_text(_rig_line(1, ev="cell_start", cell="c01") + _rig_line(2, ev="cell_end", cell="c01"))
    assert len(follower.poll()) == 2
    rig.write_text(_rig_line(3, ev="run_end"))
    assert [e["type"] for e in follower.poll()] == ["end"]


def test_follower_picks_up_a_new_cell_timeline(tmp_path):
    follower = serve.Follower(adapter.Run(tmp_path))
    timeline = tmp_path / "cells" / "c09" / "timeline.jsonl"
    timeline.parent.mkdir(parents=True)
    timeline.write_text(json.dumps({"t_ns": 5, "ev": "key", "key": "q"}) + "\n")
    [event] = follower.poll()
    assert (event["type"], event["cell"], event["key"]) == ("key", "c09", "q")


def test_parse_cpus():
    assert serve.parse_cpus("0-3,8") == {0, 1, 2, 3, 8}
    assert serve.parse_cpus("5") == {5}


@pytest.fixture
def served(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    dash = serve.Dashboard(run)
    server = serve.make_server(dash, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield run, f"http://127.0.0.1:{server.server_address[1]}"
    dash.stop.set()
    server.shutdown()
    server.server_close()


def _get(url: str, headers: dict | None = None):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5)


def test_serves_the_page_and_its_assets(served):
    _, base = served
    with _get(base + "/") as resp:
        assert resp.status == 200
        assert "text/html" in resp.headers["Content-Type"]
    for asset in ("/static/dash.js", "/static/dash.css"):
        with _get(base + asset) as resp:
            assert resp.status == 200


def test_events_stream_what_the_run_appends(served):
    run, base = served
    (run / "rig.jsonl").write_text(_rig_line(1, ev="run", run="r1"))
    sock = socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])), timeout=5)
    sock.sendall(b"GET /events HTTP/1.1\r\nHost: x\r\n\r\n")
    received = b""
    seen: list[dict] = []

    def read_events(want: int) -> None:
        nonlocal received
        while len(seen) < want:
            received += sock.recv(65536)
            *blocks, received = received.split(b"\n\n")
            for block in blocks:
                for line in block.split(b"\n"):
                    if line.startswith(b"data: "):
                        seen.extend(json.loads(line[6:]))

    read_events(1)
    assert seen[0]["type"] == "run"
    with (run / "rig.jsonl").open("a") as fh:
        fh.write(_rig_line(2, ev="run_end"))
    read_events(2)
    assert seen[1]["type"] == "end"
    sock.close()
    with _get(base + "/api/info") as resp:
        assert json.load(resp)["ended"] is True
    with _get(base + "/api/events") as resp:
        assert [e["type"] for e in json.load(resp)["events"]] == ["run", "end"]


def test_events_resume_from_the_last_event_id(served):
    run, base = served
    (run / "rig.jsonl").write_text(_rig_line(1, ev="run", run="r1") + _rig_line(2, ev="run_end"))
    with _get(base + "/api/info") as resp:
        assert json.load(resp)["events"] in (0, 2)
    sock = socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])), timeout=5)
    sock.sendall(b"GET /events HTTP/1.1\r\nHost: x\r\nLast-Event-ID: 1\r\n\r\n")
    data = b""
    while b"data: " not in data or not data.endswith(b"\n\n"):
        data += sock.recv(65536)
    sock.close()
    payload = data.split(b"data: ", 1)[1].split(b"\n", 1)[0]
    assert [e["type"] for e in json.loads(payload)] == ["end"]


def test_files_stay_inside_the_run(served, tmp_path):
    run, base = served
    (run / "cells" / "c01" / "screens").mkdir(parents=True)
    (run / "cells" / "c01" / "screens" / "1.png").write_bytes(b"\x89PNG")
    (tmp_path / "secret.txt").write_text("no")
    with _get(base + "/files/cells/c01/screens/1.png") as resp:
        assert resp.read() == b"\x89PNG"
    for path in ("/files/../secret.txt", "/files/%2e%2e/secret.txt", "/static/../serve.py"):
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(base + path)
        assert err.value.code == 404


def test_video_is_served_with_ranges(served):
    run, base = served
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(base + "/video.mp4")
    assert err.value.code == 404
    (run / serve.VIDEO_FILE).write_bytes(bytes(range(100)))
    with _get(base + "/api/info") as resp:
        assert json.load(resp)["video"] == "/video.mp4"
    with _get(base + "/video.mp4") as resp:
        assert resp.headers["Content-Type"] == "video/mp4"
        assert resp.read() == bytes(range(100))
    with _get(base + "/video.mp4", {"Range": "bytes=10-19"}) as resp:
        assert resp.status == 206
        assert resp.headers["Content-Range"] == "bytes 10-19/100"
        assert resp.read() == bytes(range(10, 20))
    with _get(base + "/video.mp4", {"Range": "bytes=-5"}) as resp:
        assert resp.read() == bytes(range(95, 100))
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(base + "/video.mp4", {"Range": "bytes=200-"})
    assert err.value.code == 416


def test_frame_times_play_the_run_then_hold_the_end():
    times = export.frame_times(duration=10.0, speed=2.0, fps=10, hold=3.0)
    run_part = [t for t in times if t <= 10.0]
    assert len(run_part) == 51  # 5 video seconds at 10 fps, and the last instant
    assert times == sorted(times)
    assert run_part[-1] == 10.0
    tail = times[len(run_part):]
    assert len(tail) == int((export.CLOSING_DELAY_S + 3.0) * 10)
    assert tail[-1] == pytest.approx(10.0 + export.CLOSING_DELAY_S + 3.0)


def test_export_refuses_a_run_that_has_not_ended(tmp_path):
    (tmp_path / "rig.jsonl").write_text(_rig_line(1, ev="run", run="r1"))
    with pytest.raises(SystemExit, match="--partial"):
        export.export(tmp_path, tmp_path / "out.mp4", 1.0, 30, 1.0, partial=False, progress=False)


def _browser_available() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception:
        return False
    return True


@pytest.mark.skipif(not _browser_available(), reason="needs ffmpeg and Playwright's Chromium")
def test_export_writes_an_mp4_of_the_run(tmp_path):
    run = sample.write(tmp_path / "run")
    out = export.export(run, run / serve.VIDEO_FILE, speed=60.0, fps=4, hold=0.5,
                        partial=False, progress=False)
    data = out.read_bytes()
    assert data[4:8] == b"ftyp"
    assert not list(run.glob(".*partial*"))


def test_completed_poll_orders_and_settles_timelines(tmp_path):
    (tmp_path / "rig.jsonl").write_text(
        _rig_line(0, ev="run")
        + _rig_line(100_000_000, ev="cell_start", cell="c01")
        + _rig_line(400_000_000, ev="run_end")
    )
    timeline = tmp_path / "cells" / "c01" / "timeline.jsonl"
    timeline.parent.mkdir(parents=True)
    timeline.write_text(
        _rig_line(200_000_000, ev="key", key="a")
        + _rig_line(250_000_000, ev="key", key=None)
        + _rig_line(300_000_000, ev="pty_read", bytes=8)
        + _rig_line(350_000_000, ev="commit")
    )
    follower = serve.Follower(adapter.Run(tmp_path))
    events = follower.poll()
    assert [e["t"] for e in events] == sorted(e["t"] for e in events)
    assert [e["key"] for e in events if e["type"] == "latency"] == ["a"]
    assert events[-1]["type"] == "rate"
    assert events[-1]["fps"] == events[-1]["bps"] == 0
    assert follower.run.bad_lines == 1
    assert follower.poll() == []


@pytest.mark.skipif(not _browser_available(), reason="needs Playwright's Chromium")
def test_live_and_replay_attribute_late_latency_and_refresh_video(served):
    from playwright.sync_api import sync_playwright

    run, base = served
    (run / "rig.jsonl").write_text(
        _rig_line(0, ev="run", actions=[{"id": "a", "label": "Action A"}])
        + _rig_line(10_000_000, ev="cell_start", cell="c01")
        + _rig_line(20_000_000, ev="action_start", cell="c01", action="a")
        + _rig_line(40_000_000, ev="action_end", cell="c01", action="a")
    )
    timeline = run / "cells" / "c01" / "timeline.jsonl"
    timeline.parent.mkdir(parents=True)
    with sync_playwright() as pw:
        with pw.chromium.launch() as browser:
            page = browser.new_page()
            page.goto(base)
            page.wait_for_selector("#actions li.done")
            timeline.write_text(_rig_line(30_000_000, ev="key", key="q"))
            page.wait_for_selector("#trail span")
            assert page.locator("#chord .what").text_content() == "Action A"
            page.locator("#btn-replay").click()
            with timeline.open("a") as fh:
                fh.write(_rig_line(70_000_000, ev="pty_read", bytes=1))
                fh.write(_rig_line(100_000_000, ev="commit"))
            page.wait_for_selector("#actions .flag")
            assert page.locator("#trail .slow").count() == 1
            page.locator("#btn-live").click()
            assert "".join(filter(str.isdigit, page.locator("#actions .flag").text_content())) == "1"
            assert page.locator("#video-link").is_hidden()
            (run / serve.VIDEO_FILE).write_bytes(b"offline fixture")
            page.wait_for_selector("#video-link")
            assert page.locator("#video-link").get_attribute("href") == "/video.mp4"


@pytest.mark.skipif(not _browser_available(), reason="needs Playwright's Chromium")
def test_export_frame_waits_for_screenshot_decode(served):
    from base64 import b64decode

    from playwright.sync_api import sync_playwright

    run, base = served
    (run / "rig.jsonl").write_text(
        _rig_line(0, ev="run")
        + _rig_line(0, ev="cell_start", cell="c01")
    )
    timeline = run / "cells" / "c01" / "timeline.jsonl"
    timeline.parent.mkdir(parents=True)
    timeline.write_text(
        _rig_line(10_000_000, ev="screenshot", path="screen shot.png")
        + _rig_line(2_000_000_000, ev="screenshot", path="missing.png")
    )
    png = b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a6ioAAAAASUVORK5CYII="
    )
    (timeline.parent / "screen shot.png").write_bytes(png)
    with sync_playwright() as pw:
        with pw.chromium.launch() as browser:
            page = browser.new_page()
            page.goto(base + "/api/info")
            page.wait_for_function("""async () =>
                (await (await fetch('/api/events')).json()).events.some(e => e.type === 'screen')
            """)
            held = []
            page.route("**/screen%20shot.png", lambda route: held.append(route))
            with page.expect_response("**/api/events"):
                page.goto(base + "/?export=1")
            page.wait_for_function("window.evaldashReady")
            with page.expect_request("**/screen%20shot.png"):
                page.evaluate("""() => {
                    window.rendered = false;
                    window.evaldash.renderAt(1).then(() => { window.rendered = true; });
                }""")
            assert not page.evaluate("window.rendered")
            assert len(held) == 1
            held[0].continue_()
            page.wait_for_function("window.rendered")
            assert page.locator("#shot").evaluate("(img) => img.naturalWidth") == 1
            page.evaluate("window.evaldash.renderAt(2)")
            assert page.locator("#shot").is_hidden()
            assert page.locator("#screen").is_visible()
            page.evaluate("window.evaldash.renderAt(1)")
            assert page.locator("#shot").is_visible()


def test_run_end_expires_keys_and_accepts_late_terminal_records(tmp_path):
    (tmp_path / "rig.jsonl").write_text(
        _rig_line(0, ev="run") + _rig_line(3_000_000_000, ev="run_end")
    )
    timeline = tmp_path / "cells" / "c01" / "timeline.jsonl"
    timeline.parent.mkdir(parents=True)
    timeline.write_text(_rig_line(10_000_000, ev="key", key="a"))
    follower = serve.Follower(adapter.Run(tmp_path))
    assert [e["count"] for e in follower.poll() if e["type"] == "no_frame"] == [1]

    with timeline.open("a") as fh:
        fh.write(_rig_line(50_000_000, ev="pty_read", bytes=1))
        fh.write(_rig_line(70_000_000, ev="commit"))
    events = follower.poll()
    assert [e["ms"] for e in events if e["type"] == "latency"] == [60]
    assert [(e["t"], e["count"]) for e in events if e["type"] == "no_frame"] == [(3, 0)]
    assert follower.poll() == []


@pytest.mark.skipif(not _browser_available(), reason="needs Playwright's Chromium")
def test_coalesced_polls_retain_run_end_and_latest_key(served):
    from playwright.sync_api import sync_playwright

    _, base = served
    with sync_playwright() as pw:
        with pw.chromium.launch() as browser:
            page = browser.new_page()
            # A reconnect can receive several poll batches as a single SSE message.
            page.add_init_script("""
                window.EventSource = class {
                    constructor() {
                        window.sendEvents = (events) => this.onmessage({ data: JSON.stringify(events) });
                    }
                };
            """)
            page.goto(base)
            page.wait_for_function("typeof window.sendEvents === 'function'")
            page.evaluate("""sendEvents([
                { type: "run", t: 0, run: "fixture", cells: [], actions: [], axes: {} },
                { type: "cell", t: 0, cell: "c01" },
                { type: "key", t: 0.1, cell: "c01", key: "a", mods: [], key_id: 1 },
                { type: "latency", t: 0.16, cell: "c01", key: "a", key_id: 1, key_t: 0.1,
                  ms: 60, p50: 60, p95: 60, n: 1, slow: true }
            ])""")
            page.wait_for_function("document.querySelector('.lat-side b')?.textContent === 'a'")
            page.evaluate("""sendEvents([
                { type: "result", t: 3, cell: "c01", action: "a" },
                { type: "end", t: 4.5 },
                { type: "no_frame", t: 4.5, cell: "c01", count: 1 },
                { type: "key", t: 2, cell: "c01", key: "b", mods: [], key_id: 2 }
            ])""")
            page.wait_for_selector("#badge.ended")
            assert page.locator(".lat-side b").first.text_content() == "b"
            assert not any(ch.isdigit() for ch in page.locator("#g-latency .value").text_content())
            page.locator("#closing").click()
            page.locator("#btn-replay").click()
            page.locator("#scrub").evaluate("(el) => { el.value = 1000; el.dispatchEvent(new Event('input')); }")
            page.wait_for_selector("#closing")
            assert page.locator(".lat-side b").first.text_content() == "b"
            assert not any(ch.isdigit() for ch in page.locator("#g-latency .value").text_content())


@pytest.mark.skipif(not _browser_available(), reason="needs Playwright's Chromium")
def test_replay_rates_match_fresh_load_after_late_records(served, tmp_path):
    from playwright.sync_api import sync_playwright

    _, base = served
    (tmp_path / "rig.jsonl").write_text(
        _rig_line(0, ev="run") + _rig_line(0, ev="cell_start", cell="c01")
        + _rig_line(3_000_000_000, ev="run_end")
    )
    timeline = tmp_path / "cells" / "c01" / "timeline.jsonl"
    timeline.parent.mkdir(parents=True)
    timeline.write_text(_rig_line(0, ev="start"))
    follower = serve.Follower(adapter.Run(tmp_path))
    first = follower.poll()
    with timeline.open("a") as fh:
        fh.write(_rig_line(750_000_000, ev="pty_read", bytes=64))
        fh.write(_rig_line(760_000_000, ev="commit"))
        fh.write(_rig_line(1_100_000_000, ev="end"))
    late = follower.poll()
    fresh = serve.read_run(tmp_path)
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        for batches in ([fresh], [first, late], [first + late]):
            page = browser.new_page()
            page.add_init_script("""window.EventSource = class {
                constructor() {
                    window.sendEvents = (events) => this.onmessage({data: JSON.stringify(events)});
                }
            };""")
            page.goto(base)
            page.wait_for_function("typeof window.sendEvents === 'function'")
            for batch in batches:
                page.evaluate("sendEvents", batch)
            rate = page.evaluate("""() => {
                setMode("replay"); seek(1.5);
                const rate = S.rates.get("c01");
                return [rate.fps, rate.bps];
            }""")
            assert rate == [1, 64]
            page.close()
