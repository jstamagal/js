"""The one place that knows what the eval terminal and the rig write.

Everything else in the dashboard (the server, the page) sees only the
normalized events this module produces. When the terminal's record format
(`~/Repos/foot/EVAL-TERMINAL.md`) and the rig's results format are final, the
changes land here: the record names in `TimelineNormalizer.feed` and
`RigNormalizer.feed`, the key spelling in `parse_key`, and the run layout in
`discover`.

Assumed run directory (what `sample.py` writes):

    <run>/rig.jsonl                    the rig's log: run plan, cells, actions,
                                       samples, results
    <run>/cells/<cell>/timeline.jsonl  the eval terminal's timeline for one cell
    <run>/cells/<cell>/screens/*       grid dumps (.txt) and screenshots (.png)

Every record is one JSON object per line with `t_ns`, a CLOCK_MONOTONIC
timestamp in nanoseconds shared by the terminal and the rig, and `ev`, the
record's kind.

Terminal timeline records:

    {"ev": "start", "cols": 120, "rows": 36}
    {"ev": "key", "key": "ctrl+r"}            a key injected; "+" joins a chord
    {"ev": "pty_write", "bytes": 3}           the terminal wrote to the program
    {"ev": "pty_read", "bytes": 812}          the terminal read program output
    {"ev": "grid", "rows": 2}                 the grid updated
    {"ev": "render", "frame": 41}             a frame rendered
    {"ev": "commit", "frame": 41}             a frame committed to the screen
    {"ev": "dump", "path": "screens/0007.txt"}  or "text": "..." inline
    {"ev": "screenshot", "path": "screens/0007.png"}

Rig records:

    {"ev": "run", "run": "<id>", "axes": {axis: [values]},
     "actions": [{"id", "label"}], "cells": [{"cell", "conditions"}]}
    {"ev": "cell_start", "cell": "c01", "conditions": {axis: value}}
    {"ev": "action_start", "cell": "c01", "action": "history-search"}
    {"ev": "sample", "cell": "c01", "cpu": 0.42, "loop_lag_ms": 1.8}
    {"ev": "action_end", "cell": "c01", "action": "history-search", "ok": true}
    {"ev": "result", "cell": "c01", "action": "history-search",
     "n": 12, "p50_ms": 9.1, "p95_ms": 21.4, "max_ms": 30.2}
    {"ev": "cell_end", "cell": "c01"}
    {"ev": "score", "overall": 2210, "unit": "marks",
     "groups": [{"group": "typing", "label": "Typing", "mark": 2480,
                 "actions": ["type-prompt", "submit"]}]}
    {"ev": "run_end"}

The `score` record is the rig's PassMark-style scorecard: a mark per group of
actions and one overall score, higher is better. It may come more than once
(a provisional score as cells finish); the last one stands.

Key-to-frame latency is derived here from the timeline: a key's latency runs
from its `key` record to the first `commit` that follows a `pty_read` after the
key. A key that sees no such frame within `KEY_EXPIRY_S` is counted as
`no_frame` and dropped.
"""

from __future__ import annotations

import bisect
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

RIG_FILE = "rig.jsonl"
TIMELINE_FILE = "timeline.jsonl"
CELLS_DIR = "cells"

RATE_TICK_S = 0.25
RATE_WINDOW_S = 1.0
KEY_EXPIRY_S = 2.0
SCREEN_TEXT_MAX = 64 * 1024

MODIFIERS = {
    "ctrl": "ctrl", "control": "ctrl", "c": "ctrl",
    "shift": "shift", "s": "shift",
    "alt": "alt", "meta": "alt", "m": "alt", "mod1": "alt",
    "super": "super", "logo": "super", "mod4": "super", "win": "super",
}
KEY_NAMES = {
    "return": "Enter", "enter": "Enter", "kp_enter": "Enter",
    "esc": "Escape", "escape": "Escape",
    "space": "Space", " ": "Space",
    "tab": "Tab", "iso_left_tab": "Tab",
    "bs": "Backspace", "backspace": "Backspace",
    "del": "Delete", "delete": "Delete",
    "ins": "Insert", "insert": "Insert",
    "home": "Home", "end": "End",
    "pgup": "PageUp", "pageup": "PageUp", "prior": "PageUp", "page_up": "PageUp",
    "pgdn": "PageDown", "pagedown": "PageDown", "next": "PageDown", "page_down": "PageDown",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "menu": "Menu", "capslock": "CapsLock", "caps_lock": "CapsLock",
    "ctrl": "Ctrl", "control": "Ctrl", "shift": "Shift", "alt": "Alt", "meta": "Alt",
    "super": "Super", "logo": "Super",
}
SHIFTED = dict(zip('~!@#$%^&*()_+{}|:"<>?', "`1234567890-=[]\\;',./", strict=True))


def parse_key(spec: str | list[str]) -> dict[str, Any]:
    """`"ctrl+shift+Tab"` -> `{"mods": ["ctrl", "shift"], "key": "Tab"}`.

    Letters come back lower case; an upper-case letter or a shifted symbol
    adds shift and names the key cap it is on. A list is the chord's parts.
    """
    parts = list(spec) if isinstance(spec, list) else _split_chord(spec)
    mods: list[str] = []
    key = ""
    for i, part in enumerate(parts):
        mod = MODIFIERS.get(part.lower())
        if mod and i < len(parts) - 1:
            mods.append(mod)
            continue
        key = part
    name = KEY_NAMES.get(key.lower(), key)
    if len(name) == 1:
        if name.isalpha() and name.isupper():
            name = name.lower()
            mods.append("shift")
        elif name in SHIFTED:
            name = SHIFTED[name]
            mods.append("shift")
    elif name.lower().startswith("f") and name[1:].isdigit():
        name = name.upper()
    order = ["ctrl", "shift", "alt", "super"]
    mods = sorted(set(mods), key=order.index)
    return {"mods": mods, "key": name}


def _split_chord(spec: str) -> list[str]:
    if spec in ("+", " "):
        return [spec]
    if spec.endswith("++"):
        return [*spec[:-2].split("+"), "+"]
    return spec.split("+") if "+" in spec else [spec]


def percentile(sorted_values: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile of an already sorted list."""
    if not sorted_values:
        return None
    rank = max(1, -(-int(fraction * 1000) * len(sorted_values) // 1000))
    return sorted_values[min(rank, len(sorted_values)) - 1]


class Clock:
    """The run's zero: the first timestamp seen, normally the rig's run record."""

    def __init__(self) -> None:
        self.t0_ns: int | None = None

    def t(self, t_ns: int) -> float:
        if self.t0_ns is None:
            self.t0_ns = t_ns
        return round((t_ns - self.t0_ns) / 1e9, 6)


class TimelineNormalizer:
    """One cell's terminal timeline -> key, latency, rate, screen and term events."""

    def __init__(self, cell: str, clock: Clock, base: Path, slow_ms: float, url_prefix: str,
                 run_dir: Path | None = None) -> None:
        self.cell = cell
        self.clock = clock
        self.base = base
        self.run_dir = (run_dir or base).resolve()
        self.bad_assets = 0
        self.key_count = 0
        self.slow_ms = slow_ms
        self.url_prefix = url_prefix
        self.pending: list[dict[str, Any]] = []
        self.latencies: list[float] = []
        self.no_frame = 0
        self.final_no_frame: int | None = None
        self.frames: list[float] = []
        self.reads: list[tuple[float, int]] = []
        self.next_tick: float | None = None
        self.last_t = 0.0

    def feed(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        ev = rec.get("ev")
        t_ns = rec.get("t_ns")
        if not isinstance(t_ns, int):
            return []
        t = self.clock.t(t_ns)
        out = self._ticks(t)
        out.extend(self._expire(t))
        self.last_t = t
        base = {"t": t, "cell": self.cell}
        if ev == "start":
            out.append({**base, "type": "term", "cols": rec.get("cols"), "rows": rec.get("rows")})
        elif ev == "key":
            parsed = parse_key(rec.get("key", ""))
            self.key_count += 1
            self.pending.append({"t": t, "key_id": self.key_count,
                                 "label": _chord_label(parsed), "read": False})
            out.append({**base, "type": "key", "key_id": self.key_count, **parsed})
        elif ev == "pty_read":
            self.reads.append((t, int(rec.get("bytes", 0))))
            for key in self.pending:
                key["read"] = True
        elif ev == "commit":
            self.frames.append(t)
            out.extend(self._resolve(t, base))
        elif ev in ("dump", "screenshot"):
            screen = self._screen(rec)
            if screen:
                out.append({**base, "type": "screen", **screen})
        return out

    def _resolve(self, t: float, base: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        keep = []
        for key in self.pending:
            if not key["read"]:
                keep.append(key)
                continue
            ms = round((t - key["t"]) * 1000, 3)
            bisect.insort(self.latencies, ms)
            out.append({
                **base, "type": "latency", "key_t": key["t"], "key_id": key["key_id"],
                "key": key["label"], "ms": ms,
                "p50": percentile(self.latencies, 0.5), "p95": percentile(self.latencies, 0.95),
                "n": len(self.latencies), "slow": ms >= self.slow_ms,
            })
        self.pending = keep
        return out

    def _expire(self, t: float) -> list[dict[str, Any]]:
        cutoff = round(t - KEY_EXPIRY_S, 6)
        stale = [k for k in self.pending if k["t"] < cutoff]
        if not stale:
            return []
        self.pending = [k for k in self.pending if k["t"] >= cutoff]
        self.no_frame += len(stale)
        return [{"t": t, "cell": self.cell, "type": "no_frame", "count": self.no_frame}]

    def _ticks(self, t: float) -> list[dict[str, Any]]:
        if self.next_tick is None:
            self.next_tick = t + RATE_TICK_S
            return []
        out = []
        if t - self.next_tick > RATE_WINDOW_S:
            out.append(self._rate(self.next_tick))
            self.next_tick = t - (t - self.next_tick) % RATE_TICK_S
        while self.next_tick <= t:
            out.append(self._rate(self.next_tick))
            self.next_tick = round(self.next_tick + RATE_TICK_S, 6)
        return out

    def _rate(self, at: float) -> dict[str, Any]:
        lo = at - RATE_WINDOW_S
        self.frames = [f for f in self.frames if f > lo]
        self.reads = [r for r in self.reads if r[0] > lo]
        frames = sum(1 for f in self.frames if f <= at)
        read = sum(b for rt, b in self.reads if rt <= at)
        return {"t": round(at, 6), "cell": self.cell, "type": "rate",
                "fps": frames / RATE_WINDOW_S, "bps": read / RATE_WINDOW_S}

    def _screen(self, rec: dict[str, Any]) -> dict[str, Any] | None:
        if isinstance(rec.get("text"), str):
            return {"text": rec["text"][:SCREEN_TEXT_MAX]}
        rel = rec.get("path")
        if not isinstance(rel, str):
            return None
        try:
            path = (self.base / rel).resolve()
        except (OSError, RuntimeError, ValueError):
            self.bad_assets += 1
            return None
        if not path.is_relative_to(self.run_dir):
            self.bad_assets += 1
            return None
        if path.suffix == ".txt":
            try:
                with path.open(encoding="utf-8", errors="replace") as fh:
                    return {"text": fh.read(SCREEN_TEXT_MAX)}
            except OSError:
                return None
        if path.is_relative_to(self.base.resolve()):
            return {"url": f"{self.url_prefix}/{quote(path.relative_to(self.base.resolve()).as_posix())}"}
        return {"url": f"/files/{quote(path.relative_to(self.run_dir).as_posix())}"}

    def finish(self, end_t: float) -> list[dict[str, Any]]:
        """Settle the gauges and count keys past expiry at run end."""
        if self.next_tick is None:
            return []
        events = [{"t": round(self.last_t + RATE_WINDOW_S + RATE_TICK_S, 6),
                   "cell": self.cell, "type": "rate", "fps": 0, "bps": 0, "final": True}]
        cutoff = round(end_t - KEY_EXPIRY_S, 6)
        count = self.no_frame + sum(k["t"] < cutoff for k in self.pending)
        # A later poll can still deliver a terminal record from before run end.
        previous = self.final_no_frame if self.final_no_frame is not None else self.no_frame
        if count != previous:
            events.append({"t": max(end_t, self.last_t), "cell": self.cell,
                           "type": "no_frame", "count": count})
            self.final_no_frame = count
        return events


def _chord_label(parsed: dict[str, Any]) -> str:
    return "+".join([*parsed["mods"], parsed["key"]])


class RigNormalizer:
    """The rig's log -> run, cell, action, sample, result and end events."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock

    def feed(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        ev = rec.get("ev")
        t_ns = rec.get("t_ns")
        if not isinstance(t_ns, int):
            return []
        t = self.clock.t(t_ns)
        cell = rec.get("cell")
        if ev == "run":
            return [{"t": t, "type": "run", "run": rec.get("run"), "axes": rec.get("axes", {}),
                     "actions": rec.get("actions", []), "cells": rec.get("cells", [])}]
        if ev == "cell_start":
            return [{"t": t, "type": "cell", "cell": cell, "conditions": rec.get("conditions", {})}]
        if ev in ("action_start", "action_end"):
            return [{"t": t, "type": "action", "cell": cell, "action": rec.get("action"),
                     "state": "start" if ev == "action_start" else "end", "ok": rec.get("ok")}]
        if ev == "sample":
            return [{"t": t, "type": "sample", "cell": cell, "cpu": rec.get("cpu"),
                     "loop_lag_ms": rec.get("loop_lag_ms")}]
        if ev == "result":
            return [{"t": t, "type": "result", "cell": cell, "action": rec.get("action"),
                     **{k: rec.get(k) for k in ("n", "p50_ms", "p95_ms", "max_ms")}}]
        if ev == "cell_end":
            return [{"t": t, "type": "cell_end", "cell": cell}]
        if ev == "score":
            groups = [
                {"group": g.get("group"), "label": g.get("label") or g.get("group"),
                 "mark": g.get("mark"), "actions": g.get("actions", [])}
                for g in rec.get("groups", []) if isinstance(g, dict)
            ]
            return [{"t": t, "type": "score", "overall": rec.get("overall"),
                     "unit": rec.get("unit", "marks"), "groups": groups}]
        if ev == "run_end":
            return [{"t": t, "type": "end"}]
        return []


def discover(run_dir: Path) -> list[tuple[Path, str | None]]:
    """The files of a run to follow, the rig's first: (path, cell or None for the rig)."""
    found: list[tuple[Path, str | None]] = []
    rig = run_dir / RIG_FILE
    if rig.exists():
        found.append((rig, None))
    cells = run_dir / CELLS_DIR
    if cells.is_dir():
        for timeline in sorted(cells.glob(f"*/{TIMELINE_FILE}")):
            found.append((timeline, timeline.parent.name))
    return found


class Run:
    """A run directory's records, as they arrive, turned into normalized events."""

    def __init__(self, run_dir: Path, slow_ms: float = 50.0) -> None:
        self.run_dir = run_dir
        self.slow_ms = slow_ms
        self.clock = Clock()
        self.rig = RigNormalizer(self.clock)
        self.timelines: dict[str, TimelineNormalizer] = {}
        self.bad_lines = 0

    def normalizer(self, cell: str | None) -> RigNormalizer | TimelineNormalizer:
        if cell is None:
            return self.rig
        if cell not in self.timelines:
            base = self.run_dir / CELLS_DIR / cell
            prefix = f"/files/{CELLS_DIR}/{quote(cell, safe='')}"
            self.timelines[cell] = TimelineNormalizer(
                cell, self.clock, base, self.slow_ms, prefix, self.run_dir)
        return self.timelines[cell]

    def feed_line(self, cell: str | None, line: str) -> list[dict[str, Any]]:
        line = line.strip()
        if not line:
            return []
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            self.bad_lines += 1
            return []
        if not isinstance(rec, dict):
            self.bad_lines += 1
            return []
        if type(rec.get("t_ns")) is not int:
            self.bad_lines += 1
            return []
        normalizer = self.normalizer(cell)
        if isinstance(normalizer, TimelineNormalizer):
            kind = rec.get("ev")
            key = rec.get("key", "")
            if kind == "key" and not (
                isinstance(key, str)
                or isinstance(key, list) and all(isinstance(part, str) for part in key)
            ):
                self.bad_lines += 1
                return []
            if kind == "pty_read" and type(rec.get("bytes", 0)) is not int:
                self.bad_lines += 1
                return []
            before = normalizer.bad_assets
            events = normalizer.feed(rec)
            self.bad_lines += normalizer.bad_assets - before
            return events
        if rec.get("ev") == "score" and not isinstance(rec.get("groups", []), list):
            self.bad_lines += 1
            return []
        return normalizer.feed(rec)
