"""The eval dashboard's adapter: terminal timeline and rig records -> normalized events."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))

from evaldash import adapter, sample, serve  # noqa: E402

MS = 1_000_000


@pytest.mark.parametrize(
    ("spec", "mods", "key"),
    [
        ("a", [], "a"),
        ("A", ["shift"], "a"),
        ("ctrl+r", ["ctrl"], "r"),
        ("C+r", ["ctrl"], "r"),
        ("shift+ctrl+Tab", ["ctrl", "shift"], "Tab"),
        ("Return", [], "Enter"),
        ("alt+Return", ["alt"], "Enter"),
        ("Prior", [], "PageUp"),
        ("Next", [], "PageDown"),
        ("!", ["shift"], "1"),
        ("?", ["shift"], "/"),
        ("+", ["shift"], "="),
        ("ctrl++", ["ctrl", "shift"], "="),
        (" ", [], "Space"),
        ("f5", [], "F5"),
        ("c", [], "c"),
        ("shift", [], "Shift"),
        ("ctrl+shift", ["ctrl"], "Shift"),
        (["ctrl", "alt", "Delete"], ["ctrl", "alt"], "Delete"),
    ],
)
def test_parse_key(spec, mods, key):
    assert adapter.parse_key(spec) == {"mods": mods, "key": key}


def test_percentile_is_nearest_rank():
    values = list(range(1, 101))
    assert adapter.percentile(values, 0.5) == 50
    assert adapter.percentile(values, 0.95) == 95
    assert adapter.percentile([7.0], 0.95) == 7.0
    assert adapter.percentile([], 0.5) is None


def _timeline(tmp_path: Path, slow_ms: float = 50.0) -> adapter.TimelineNormalizer:
    return adapter.TimelineNormalizer("c01", adapter.Clock(), tmp_path, slow_ms, "/files/cells/c01")


def _types(events, kind):
    return [e for e in events if e["type"] == kind]


def test_latency_runs_from_key_to_first_commit_after_output(tmp_path):
    tl = _timeline(tmp_path)
    events = []
    events += tl.feed({"t_ns": 0, "ev": "key", "key": "x"})
    # a frame committed before the program answered is not the key's frame
    events += tl.feed({"t_ns": 2 * MS, "ev": "commit", "frame": 1})
    events += tl.feed({"t_ns": 5 * MS, "ev": "pty_read", "bytes": 10})
    events += tl.feed({"t_ns": 12 * MS, "ev": "commit", "frame": 2})
    lat = _types(events, "latency")
    assert len(lat) == 1
    assert lat[0]["ms"] == pytest.approx(12.0)
    assert lat[0]["key"] == "x"
    assert lat[0]["slow"] is False


def test_keys_answered_by_one_frame_share_it_and_running_stats_follow(tmp_path):
    tl = _timeline(tmp_path, slow_ms=20)
    events = []
    events += tl.feed({"t_ns": 0, "ev": "key", "key": "a"})
    events += tl.feed({"t_ns": 10 * MS, "ev": "key", "key": "b"})
    events += tl.feed({"t_ns": 11 * MS, "ev": "pty_read", "bytes": 2})
    events += tl.feed({"t_ns": 30 * MS, "ev": "commit", "frame": 1})
    lat = _types(events, "latency")
    assert [e["ms"] for e in lat] == [pytest.approx(30.0), pytest.approx(20.0)]
    assert [e["slow"] for e in lat] == [True, True]
    assert lat[-1]["n"] == 2
    assert lat[-1]["p50"] == pytest.approx(20.0)
    assert lat[-1]["p95"] == pytest.approx(30.0)


def test_a_key_with_no_frame_expires(tmp_path):
    tl = _timeline(tmp_path)
    tl.feed({"t_ns": 0, "ev": "key", "key": "shift"})
    events = tl.feed({"t_ns": int((adapter.KEY_EXPIRY_S + 0.5) * 1e9), "ev": "grid", "rows": 1})
    assert _types(events, "no_frame")[0]["count"] == 1
    events = tl.feed({"t_ns": int((adapter.KEY_EXPIRY_S + 0.6) * 1e9), "ev": "pty_read", "bytes": 1})
    events += tl.feed({"t_ns": int((adapter.KEY_EXPIRY_S + 0.7) * 1e9), "ev": "commit", "frame": 1})
    assert _types(events, "latency") == []


def test_rates_count_frames_and_bytes_over_the_window(tmp_path):
    tl = _timeline(tmp_path)
    events = []
    t = 0
    for _ in range(30):  # 30 frames and 30 x 100 bytes in half a second
        events += tl.feed({"t_ns": t, "ev": "pty_read", "bytes": 100})
        events += tl.feed({"t_ns": t + MS, "ev": "commit", "frame": 1})
        t += int(0.5e9 / 30)
    events += tl.feed({"t_ns": int(0.9e9), "ev": "grid", "rows": 1})
    rate = _types(events, "rate")[-1]
    assert rate["fps"] == pytest.approx(30)
    assert rate["bps"] == pytest.approx(3000)
    # long after, the window is empty
    events = tl.feed({"t_ns": int(5e9), "ev": "grid", "rows": 1})
    assert _types(events, "rate")[-1]["fps"] == 0


def test_screens_inline_text_and_link_images(tmp_path):
    (tmp_path / "screens").mkdir()
    (tmp_path / "screens" / "0001.txt").write_text("hello\nworld", encoding="utf-8")
    tl = _timeline(tmp_path)
    [dump] = _types(tl.feed({"t_ns": 1, "ev": "dump", "path": "screens/0001.txt"}), "screen")
    assert dump["text"] == "hello\nworld"
    [inline] = _types(tl.feed({"t_ns": 2, "ev": "dump", "text": "inline"}), "screen")
    assert inline["text"] == "inline"
    [shot] = _types(tl.feed({"t_ns": 3, "ev": "screenshot", "path": "screens/0001.png"}), "screen")
    assert shot["url"] == "/files/cells/c01/screens/0001.png"
    assert tl.feed({"t_ns": 4, "ev": "dump", "path": "screens/missing.txt"}) == []


def test_rig_records_map_to_events():
    rig = adapter.RigNormalizer(adapter.Clock())
    t = iter(range(0, 10**10, 10**9))
    [run] = rig.feed({"t_ns": next(t), "ev": "run", "run": "r1", "axes": {"cores": [2, 4]},
                      "actions": [{"id": "a", "label": "A"}], "cells": [{"cell": "c01"}]})
    assert (run["type"], run["run"], run["t"]) == ("run", "r1", 0)
    [cell] = rig.feed({"t_ns": next(t), "ev": "cell_start", "cell": "c01", "conditions": {"cores": 2}})
    assert cell == {"t": 1.0, "type": "cell", "cell": "c01", "conditions": {"cores": 2}}
    [start] = rig.feed({"t_ns": next(t), "ev": "action_start", "cell": "c01", "action": "a"})
    [end] = rig.feed({"t_ns": next(t), "ev": "action_end", "cell": "c01", "action": "a", "ok": True})
    assert (start["state"], end["state"], end["ok"]) == ("start", "end", True)
    [res] = rig.feed({"t_ns": next(t), "ev": "result", "cell": "c01", "action": "a",
                      "n": 3, "p50_ms": 1.0, "p95_ms": 2.0, "max_ms": 3.0})
    assert (res["p95_ms"], res["n"]) == (2.0, 3)
    [score] = rig.feed({"t_ns": next(t), "ev": "score", "overall": 900,
                        "groups": [{"group": "g", "mark": 800, "actions": ["a"]}, "junk"]})
    assert score["overall"] == 900
    assert score["groups"] == [{"group": "g", "label": "g", "mark": 800, "actions": ["a"]}]
    [smp] = rig.feed({"t_ns": next(t), "ev": "sample", "cpu": 0.5})
    assert smp["cpu"] == 0.5 and smp["loop_lag_ms"] is None
    assert rig.feed({"t_ns": next(t), "ev": "something-new"}) == []
    assert rig.feed({"ev": "run_end"}) == []
    assert rig.feed({"t_ns": next(t), "ev": "run_end"})[0]["type"] == "end"


def test_run_counts_bad_lines_and_finds_rig_first(tmp_path):
    (tmp_path / "cells" / "c02").mkdir(parents=True)
    (tmp_path / "cells" / "c02" / "timeline.jsonl").write_text("")
    (tmp_path / "rig.jsonl").write_text("")
    found = adapter.discover(tmp_path)
    assert [cell for _, cell in found] == [None, "c02"]
    run = adapter.Run(tmp_path)
    assert run.feed_line(None, "not json") == []
    assert run.feed_line(None, "[1, 2]") == []
    assert run.feed_line(None, "   ") == []
    assert run.bad_lines == 2


def test_the_sample_run_reads_whole(tmp_path):
    sample.write(tmp_path / "run")
    events = serve.read_run(tmp_path / "run")
    kinds = [e["type"] for e in events]
    assert kinds[0] == "run"
    assert kinds.count("end") == 1
    run = events[0]
    assert kinds.count("cell") == len(run["cells"])
    assert kinds.count("result") == len(run["cells"]) * len(run["actions"])
    # every key the sample presses is answered by a frame
    assert kinds.count("latency") == kinds.count("key") > 0
    assert "no_frame" not in kinds
    assert any(e["type"] == "screen" and e["text"] for e in events)
    score = [e for e in events if e["type"] == "score"][-1]
    assert score["overall"] and all(g["mark"] for g in score["groups"])


def test_sample_records_are_valid_json_lines(tmp_path):
    sample.write(tmp_path)
    for path in [tmp_path / "rig.jsonl", *tmp_path.glob("cells/*/timeline.jsonl")]:
        for line in path.read_text().splitlines():
            rec = json.loads(line)
            assert isinstance(rec["t_ns"], int) and rec["ev"]


def test_expiry_precedes_a_late_commit(tmp_path):
    tl = _timeline(tmp_path)
    tl.feed({"t_ns": 0, "ev": "key", "key": "a"})
    tl.feed({"t_ns": 10 * MS, "ev": "key", "key": "b"})
    tl.feed({"t_ns": 20 * MS, "ev": "pty_read", "bytes": 1})
    events = tl.feed({"t_ns": int(adapter.KEY_EXPIRY_S * 1e9) + 5 * MS, "ev": "commit"})
    assert [e["key"] for e in _types(events, "latency")] == ["b"]
    assert [e["count"] for e in _types(events, "no_frame")] == [1]


def test_screen_text_respects_run_boundary(tmp_path):
    run_dir = tmp_path / "run"
    cell = run_dir / "cells" / "c01"
    cell.mkdir(parents=True)
    (run_dir / "shared.txt").write_text("grid")
    (cell / "outside.txt").symlink_to(tmp_path / "outside.txt")
    run = adapter.Run(run_dir)

    def dump(path):
        return run.feed_line("c01", json.dumps({"t_ns": 1, "ev": "dump", "path": path}))

    assert dump("../../shared.txt")[0]["text"] == "grid"
    assert dump("outside.txt") == []
    assert run.bad_lines == 1
