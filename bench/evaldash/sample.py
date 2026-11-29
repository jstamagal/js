"""A recorded sample run in the shape `adapter.py` assumes, for building and testing
the dashboard before the eval terminal and the rig publish their formats.

    uv run python bench/evaldash/sample.py OUT_DIR            # write it at once
    uv run python bench/evaldash/sample.py OUT_DIR --live     # write it as it happens

The numbers are made up: a latency model in which fewer cores, a lower CPU
quota, software rendering, a bigger terminal, a longer conversation and more
load each cost something, with an occasional stall. The screens are a sketch
of a js REPL: the conversation, the prompt being typed into, a status line.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from pathlib import Path
from typing import Any

AXES: dict[str, list[Any]] = {
    "cores": [2, 4, 8, 16],
    "cpu_quota": [25, 50, 100],
    "disk_mbps": [10, 100, 0],  # 0 is unthrottled
    "renderer": ["gpu", "software"],
    "term": ["80x24", "120x36", "200x60"],
    "conversation": [0, 200, 2000],
    "load": [0, 4, 16],
}

CELLS: list[dict[str, Any]] = [
    {"cores": 16, "cpu_quota": 100, "disk_mbps": 0, "renderer": "gpu", "term": "120x36",
     "conversation": 0, "load": 0},
    {"cores": 4, "cpu_quota": 100, "disk_mbps": 100, "renderer": "gpu", "term": "120x36",
     "conversation": 200, "load": 4},
    {"cores": 2, "cpu_quota": 50, "disk_mbps": 10, "renderer": "software", "term": "120x36",
     "conversation": 2000, "load": 4},
    {"cores": 8, "cpu_quota": 100, "disk_mbps": 0, "renderer": "software", "term": "200x60",
     "conversation": 200, "load": 16},
    {"cores": 2, "cpu_quota": 25, "disk_mbps": 10, "renderer": "gpu", "term": "80x24",
     "conversation": 2000, "load": 16},
]

ACTIONS: list[dict[str, Any]] = [
    {"id": "type-prompt", "label": "Type a prompt", "keys": list("explain the turn loop")},
    {"id": "submit", "label": "Submit, stream reply", "keys": ["Return"], "stream": 1.6},
    {"id": "scroll-back", "label": "Scroll back", "keys": ["Prior"] * 4 + ["Next"] * 4},
    {"id": "history", "label": "Walk history", "keys": ["Up", "Up", "Up", "Down", "Down", "Down"]},
    {"id": "history-search", "label": "History search", "keys": ["ctrl+r", *"turn", "Escape"]},
    {"id": "complete", "label": "Command completion", "keys": [*"/se", "Tab", "Tab", "ctrl+u"]},
    {"id": "multiline", "label": "Multi-line edit", "keys": [*"one", "alt+Return", *"Two", "ctrl+a",
                                                             "ctrl+e", "ctrl+u"]},
    {"id": "redraw", "label": "Redraw and cancel", "keys": ["ctrl+l", "shift+Tab", "ctrl+c"]},
]

GROUPS = [
    {"group": "typing", "label": "Typing", "actions": ["type-prompt", "submit", "multiline"]},
    {"group": "navigation", "label": "Navigation", "actions": ["scroll-back", "history"]},
    {"group": "search", "label": "Search", "actions": ["history-search", "complete"]},
    {"group": "control", "label": "Control", "actions": ["redraw"]},
]
REFERENCE_MS = 16.7  # one 60 Hz frame scores 1000

REPLY = (
    "The turn loop lives in js/runtime.py. A turn sends the history to the model, "
    "streams the reply into the transcript as it arrives, and when the model asks "
    "for tools it dispatches each call on an executor thread, appends the results "
    "and calls the model again, until a reply comes back with no tool calls. "
    "Steering messages typed during a turn are queued and folded in between rounds."
)


class Screen:
    """A sketch of the js REPL: scrollback, an input line, a status line."""

    def __init__(self, cols: int, rows: int, conversation: int) -> None:
        self.cols, self.rows = cols, rows
        self.lines: list[str] = []
        for i in range(min(conversation, 40)):
            self.lines.append(f"  earlier message {conversation - 40 + i if conversation > 40 else i}"
                              " · tool: read_file js/repl.py · ok")
        self.input = ""
        self.offset = 0
        self.mode = ""
        self.status = f"js · glm-5.1 · {conversation} messages"

    def key(self, key: str) -> None:
        if len(key) == 1:
            self.input += key
        elif key == "alt+Return":
            self.input += "⏎"
        elif key == "ctrl+u" or key == "ctrl+c" or key == "Escape":
            self.input, self.mode = "", ""
        elif key == "ctrl+r":
            self.mode = "(reverse-i-search)"
        elif key == "Tab":
            self.input = "/set " if self.input.startswith("/se") else self.input
        elif key == "Prior":
            self.offset = min(self.offset + self.rows // 2, max(0, len(self.lines) - 4))
        elif key == "Next":
            self.offset = max(0, self.offset - self.rows // 2)
        elif key == "Up":
            self.input = "explain the turn loop"
        elif key == "Down":
            self.input = ""

    def submit(self) -> None:
        self.lines += ["", f"› {self.input}", ""]
        self.input = ""

    def stream(self, words: list[str]) -> None:
        line = self.lines[-1] if self.lines and self.lines[-1].startswith("  ") else "  "
        if self.lines and self.lines[-1].startswith("  "):
            self.lines.pop()
        for word in words:
            if len(line) + len(word) + 1 > self.cols - 2:
                self.lines.append(line)
                line = "  "
            line += word + " "
        self.lines.append(line)

    def text(self) -> str:
        body_rows = self.rows - 4
        end = len(self.lines) - self.offset
        body = self.lines[max(0, end - body_rows):end]
        body = [""] * (body_rows - len(body)) + body
        rule = "─" * self.cols
        prompt = f"{self.mode} ❯ {self.input}▏" if self.mode else f"❯ {self.input}▏"
        rows = [*body, rule, prompt, rule, self.status.rjust(self.cols)]
        return "\n".join(r[: self.cols].ljust(self.cols) for r in rows)


def _latency_model(rng: random.Random, cond: dict[str, Any], action: str) -> float:
    cols, rows = (int(n) for n in cond["term"].split("x"))
    cpu = cond["cores"] * cond["cpu_quota"] / 100
    ms = 3.0 + 14.0 / math.sqrt(max(cpu, 0.25))
    ms *= 1.0 + (0.8 if cond["renderer"] == "software" else 0.0) * cols * rows / (120 * 36)
    if action in ("scroll-back", "history", "redraw"):
        ms += cond["conversation"] / 220
    if action == "submit" and cond["disk_mbps"]:
        ms += 400 / cond["disk_mbps"]
    ms *= 1.0 + cond["load"] / 24 * rng.random()
    ms *= rng.lognormvariate(0, 0.25)
    if rng.random() < 0.03 + cond["load"] / 400:
        ms += rng.uniform(40, 140)
    return max(ms, 1.2)


def _pct(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def generate(seed: int = 7, t0_ns: int = 1_000_000_000_000) -> list[tuple[int, str, dict, tuple]]:
    """Every record of the run: (t_ns, file, record, (screen path, text) or ())."""
    rng = random.Random(seed)
    out: list[tuple[int, str, dict, tuple]] = []
    ns = t0_ns

    def rig(t: int, **rec: Any) -> None:
        out.append((t, "rig.jsonl", {"t_ns": t, **rec}, ()))

    cells = [{"cell": f"c{i + 1:02d}", "conditions": c} for i, c in enumerate(CELLS)]
    rig(ns, ev="run", run=f"sample-{seed}", axes=AXES,
        actions=[{"id": a["id"], "label": a["label"]} for a in ACTIONS], cells=cells)
    p95s: dict[str, list[float]] = {}
    for cell_entry in cells:
        cell, cond = cell_entry["cell"], cell_entry["conditions"]
        timeline = f"cells/{cell}/timeline.jsonl"
        cols, rows = (int(n) for n in cond["term"].split("x"))
        screen = Screen(cols, rows, cond["conversation"])
        dumps = 0
        frame = 0

        def term(t: int, timeline: str = timeline, **rec: Any) -> None:
            out.append((t, timeline, {"t_ns": t, **rec}, ()))

        def dump(t: int, cell: str = cell, timeline: str = timeline, screen: Screen = screen) -> None:
            nonlocal dumps
            dumps += 1
            rel = f"screens/{dumps:04d}.txt"
            out.append((t, timeline, {"t_ns": t, "ev": "dump", "path": rel},
                        (f"cells/{cell}/{rel}", screen.text())))

        def frame_after(t: int, lat_ms: float, nbytes: int) -> int:
            nonlocal frame
            frame += 1
            read = t + int(lat_ms * 0.55e6)
            term(read, ev="pty_read", bytes=nbytes)
            term(read + 60_000, ev="grid", rows=rng.randint(1, 4))
            term(t + int((lat_ms - 0.9) * 1e6), ev="render", frame=frame)
            done = t + int(lat_ms * 1e6)
            term(done, ev="commit", frame=frame)
            return done

        ns += 400_000_000
        rig(ns, ev="cell_start", cell=cell, conditions=cond)
        term(ns + 5_000_000, ev="start", cols=cols, rows=rows)
        ns += 900_000_000
        dump(frame_after(ns, 30.0, cols * rows * 3) + 100_000)
        cpu_base = 0.015 + cond["load"] / 400
        last_sample = ns
        for action in ACTIONS:
            ns += 500_000_000
            rig(ns, ev="action_start", cell=cell, action=action["id"])
            lats: list[float] = []
            for key in action["keys"]:
                ns += int(rng.uniform(70, 130 if len(key) == 1 else 320) * 1e6)
                term(ns, ev="key", key=key)
                term(ns + 40_000, ev="pty_write", bytes=1 if len(key) == 1 else 3)
                lat = _latency_model(rng, cond, action["id"])
                lats.append(lat)
                if key == "Return":
                    screen.submit()
                else:
                    screen.key(key)
                done = frame_after(ns, lat, rng.randint(40, 900))
                dump(done + 200_000)
                busy = done
                if action.get("stream") and key == "Return":
                    words = REPLY.split()
                    t = done
                    for i in range(0, len(words), 2):
                        t += int(rng.uniform(14, 22) * 1e6)
                        term(t, ev="pty_read", bytes=rng.randint(300, 2400))
                        frame += 1
                        term(t + 2_000_000, ev="render", frame=frame)
                        term(t + 3_000_000, ev="commit", frame=frame)
                        screen.stream(words[i:i + 2])
                        if i % 4 == 0:
                            dump(t + 3_200_000)
                    busy = t
                while last_sample + 250_000_000 <= busy + 150_000_000:
                    last_sample += 250_000_000
                    active = last_sample <= busy + 60_000_000
                    rig(last_sample, ev="sample", cell=cell,
                        cpu=round(min(1.0, (rng.uniform(0.25, 0.7) if active else cpu_base)
                                      * (1 + 8 / (cond["cores"] * cond["cpu_quota"]))), 3),
                        loop_lag_ms=round(rng.uniform(0.3, 2.0) * (1 + cond["load"] / 6)
                                          + (rng.uniform(5, 30) if rng.random() < 0.04 else 0), 2))
                ns = max(ns, busy)
            ns += 120_000_000
            rig(ns, ev="action_end", cell=cell, action=action["id"], ok=True)
            p50, p95 = _pct(lats, 0.5), _pct(lats, 0.95)
            p95s.setdefault(action["id"], []).append(p95)
            rig(ns + 1_000_000, ev="result", cell=cell, action=action["id"], n=len(lats),
                p50_ms=round(p50, 2), p95_ms=round(p95, 2), max_ms=round(max(lats), 2))
            ns += 1_000_000
        ns += 300_000_000
        rig(ns, ev="cell_end", cell=cell)
        rig(ns + 1_000_000, ev="score", **score(p95s))
        ns += 1_000_000
    ns += 500_000_000
    rig(ns, ev="score", **score(p95s), final=True)
    rig(ns + 1_000_000, ev="run_end")
    out.sort(key=lambda r: r[0])
    return out


def score(p95s: dict[str, list[float]]) -> dict[str, Any]:
    """Marks from each action's p95s so far: 1000 for one 60 Hz frame, higher is faster."""
    groups = []
    for g in GROUPS:
        values = [v for a in g["actions"] for v in p95s.get(a, [])]
        mark = round(1000 * REFERENCE_MS / _geomean(values)) if values else None
        groups.append({**g, "mark": mark})
    marks = [g["mark"] for g in groups if g["mark"]]
    return {"overall": round(_geomean(marks)) if marks else None, "unit": "marks", "groups": groups}


def _geomean(values: list[float]) -> float:
    return math.exp(sum(math.log(v) for v in values) / len(values))


def _emit(run_dir: Path, record: tuple[int, str, dict, tuple], handles: dict[str, Any]) -> None:
    _, rel, rec, side = record
    if side:
        path = run_dir / side[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(side[1], encoding="utf-8")
    if rel not in handles:
        path = run_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        handles[rel] = path.open("a", encoding="utf-8")
    handles[rel].write(json.dumps(rec, separators=(",", ":")) + "\n")


def write(run_dir: Path, seed: int = 7) -> Path:
    """The whole sample run, written at once."""
    run_dir.mkdir(parents=True, exist_ok=True)
    handles: dict[str, Any] = {}
    try:
        for record in generate(seed):
            _emit(run_dir, record, handles)
    finally:
        for fh in handles.values():
            fh.close()
    return run_dir


def write_live(run_dir: Path, speed: float = 1.0, seed: int = 7) -> Path:
    """The sample run written as it happens, `speed` times real time."""
    run_dir.mkdir(parents=True, exist_ok=True)
    start = time.monotonic_ns()
    records = generate(seed, t0_ns=start)
    handles: dict[str, Any] = {}
    try:
        for record in records:
            due = start + (record[0] - start) / speed
            delay = (due - time.monotonic_ns()) / 1e9
            if delay > 0:
                for fh in handles.values():
                    fh.flush()
                time.sleep(delay)
            _emit(run_dir, record, handles)
    finally:
        for fh in handles.values():
            fh.close()
    return run_dir


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--live", action="store_true", help="write it as it happens")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args(argv)
    if args.live:
        write_live(args.out, args.speed, args.seed)
    else:
        write(args.out, args.seed)
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
