"""REPL Mark: the real REPL in a terminal, blasted with everything REPL mode
does, under three conditions:

- idle: js at its prompt, nothing else running;
- hammered: 16 scripted subagents streaming and running tools the whole time;
- deep: resumed on the deep chat (the standard chat 100 times over).

A case's time is key in to frame out: the key sent to the output that made
the screen show its effect (the pty backend), or key injected to the frame
committed (the eval terminal), with the model's time taken out where a turn
runs. The keys, commands, /window ops, settings and /fset entries come from
the js under test (`surface`); the completeness test fails for any key
action, command, op, setting or entry no case fires.

The conditions run side by side, idle in two halves (`_cells`), each a process
with a js, a scripted model and files of its own. Every case runs idle; of each
test the first FEW run hammered and deep too, which is enough to say what
those do to it. A case is sampled CASE_SAMPLES times a run, a slow one until
it has taken CASE_LONG_S, and the entries of a long list that all take the
same path through js (/help on each setting) once. A test
that needs what this build of js does not have, or what a terminal here
cannot give, has no cases and says why (`UNMEASURED`).
"""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from .. import (
    cases as case_mod,
    chat,
    counters,
    homes,
    jsapi,
    model as model_mod,
    profiles,
    results,
    score,
)
from ..cases import matches, slug
from ..terminal import BACKENDS, Screen
from .agent import WORKER_AGENT, install_workers
from .cli import MODELS_DEV

CASE_SAMPLES = 2
CASE_LONG_S = 1.5
ENTRY_SAMPLES = 1
FEW = 4
GAP_MS = 25            # an output burst ends after this long without a byte
WAIT_S = 10.0
HAMMER_WORKERS = 16
HAMMER_ROUNDS = 100_000
HAMMERED_SETTLE_S = 0.3
DEEP_FIRST_TURN_S = 900
PROMPT = "❯"

# Tests of the spec this build cannot be blasted with, and why.
UNMEASURED: dict[str, str] = {}

# The spec's REPL tests, by id, in its order.
TESTS = ("typing", "typing-burst", "cursor", "deleting", "multi-line-input", "ex-line", "paste", "image-paste",
         "attach", "completion-commands", "completion-settings", "completion-names", "history-recall",
         "history-search", "submit", "steering", "interrupt", "help", "settings", "fset-and-themes",
         "session-commands", "compaction", "model-commands", "agent-commands", "job-commands", "shell-commands",
         "demo", "window-open-and-close", "window-switching", "window-splits", "window-list", "many-windows",
         "fold-reasoning", "fold-results", "paging", "scrolling", "resize", "answer-text", "answer-structure",
         "answer-tables", "answer-code", "reasoning", "file-tool-rows", "shell-rows", "kernel-rows",
         "tool-row-states", "diffs", "images", "notices", "subagent-notices", "status-bar", "pickers",
         "agents-view", "startup-view")

KEY = {"enter": "\r", "escape": "\x1b", "tab": "\t", "backspace": "\x7f", "delete": "\x1b[3~", "left": "\x1b[D",
       "right": "\x1b[C", "up": "\x1b[A", "down": "\x1b[B", "home": "\x1b[H", "end": "\x1b[F",
       "pageup": "\x1b[5~", "pagedown": "\x1b[6~", "space": " ", "s-tab": "\x1b[Z"}


def key_bytes(name: str) -> str:
    """The bytes a terminal sends for prompt_toolkit key ``name``."""
    if name in KEY:
        return KEY[name]
    if name.startswith("c-") and len(name) == 3:
        return chr(ord(name[2]) & 0x1f)
    if name.startswith(("m-", "a-", "escape ")):
        return "\x1b" + name[-1]
    return name


# ------------------------------------------------------------------ the js surface

def surface() -> dict:
    """What the REPL can do, read from the js the runner imported (the js
    under test: run.py puts its checkout first on sys.path)."""
    from js import fset, keys, repl_window_commands, setting_choices, settings

    commands = jsapi.repl_commands()
    out = {"actions": [{"name": a.name, "context": a.context, "keys": [list(k) for k in a.keys]} for a in keys.ACTIONS],
           "commands": {verb: c.usage for verb, c in commands.items()},
           # What /NAME --help and most of /NAME hand to `js NAME`.
           "shell_commands": [verb for verb, c in commands.items() if getattr(c, "in_shell", False)],
           "help_ends": {} if jsapi.commands_were_flags() else {verb: jsapi.help_page(verb).split()[-1] for verb in commands},
           "completions": {verb: c.complete for verb, c in commands.items() if c.complete},
           "window_ops": {op: (o.arg or "") for op, o in repl_window_commands.OPS.items()},
           "themes": fset.themes(), "fset": {}, "settings": {}}
    for spec in settings.REGISTRY:
        doc = getattr(spec, "doc", "") or ""
        out["settings"][spec.key.upper()] = {"place": [spec.tab, spec.section], "doc": textwrap.wrap(doc, 72)[0] if doc else ""}
    for key, doc in settings.read_help(settings.FSET_HELP_FILE).items():
        out["fset"][key] = textwrap.wrap(doc, 72)[0] if doc else ""
    code = setting_choices.for_setting("CODE_STYLE")
    out["code_styles"] = list(getattr(code, "values", None) or ["monokai", "default"])[:2]
    from js import messages

    # Up to 66e41308 Esc stopped the running tool first, and a stopped turn said "Turn interrupted".
    out["escape_stops_tool"] = hasattr(messages, "TOOL_STOPPING")
    out["interrupted"] = (messages.TURN_INTERRUPTED.words().rstrip(".") if hasattr(messages, "TURN_ABORTED")
                          else messages.TURN_INTERRUPTED_KEPT.words())
    return out


# ------------------------------------------------------------------ the session

class Session:
    """js's REPL in a terminal, and the questions REPL Mark asks it."""

    def __init__(self, bench, setup: dict, condition: str, cell: Path) -> None:
        self.bench, self.setup, self.condition = bench, setup, condition
        backend = BACKENDS[bench.backend]
        kwargs = {"renderer": bench.profile.renderer} if bench.backend == "evalterm" else {"counting": bench.counting}
        self.prompt_cost = (0, 0)                      # js's count when its first prompt showed
        self.timed: list[tuple[float, int]] = []       # each time taken in this sample, and since when
        self.term = backend(cell / "timeline.jsonl", **kwargs)
        self.home = setup["home"]
        self.log = setup["model_log"]
        self.events = setup["events"]

    @property
    def screen(self) -> Screen:
        return self.term.screen

    def start(self, *words: str) -> float:
        profile = self.bench.profile
        argv = self.bench.scoped([self.bench.python, "-m", "jsmark.launch", "--home", str(self.home), *words])
        started = self.term.start(argv, env=self.setup["env"], cwd=self.setup["project"], cols=profile.cols,
                                  rows=profile.rows)
        seen = self.term.wait(at_prompt, since=started, timeout=600)
        if seen.effect is None:
            raise RuntimeError("the REPL never reached its prompt: " + self.screen.text()[-500:])
        if self.term.counter:
            self.prompt_cost = self.term.counter.read()
        self.term.quiet(300, 30)
        return self.js_ms(started, seen.effect)

    def close(self) -> None:
        self.term.close(3.0)

    def token(self) -> str:
        """A tag no earlier sample of this session used, so a check waits
        for this sample's text and never finds an earlier one's."""
        self.tokens = getattr(self, "tokens", 0) + 1
        return f"u{self.tokens:04d}"

    # timing
    def model_ns(self, since: int, until: int) -> int:
        """The conversation's own model time in [since, until]: the hammered
        condition's workers and a case's subagents are what js is doing
        meanwhile, not the model's time."""
        return model_mod.union_ns(model_mod.model_intervals(self.log, since, until, agent="main"))

    def js_ms(self, since: int, until: int) -> float:
        ms = (until - since - self.model_ns(since, until)) / 1e6
        self.timed.append((ms, since))
        return ms

    def settled(self) -> tuple[int, int]:
        """js's count now that it has done what it was asked. Hammered, it never rests."""
        counter = self.term.counter
        if self.term.alive() and self.condition != "hammered":
            return counter.settled(self.term.quiet)
        self.term.quiet(counters.SETTLE_MS, HAMMERED_SETTLE_S)
        return counter.read()

    def cost(self, case_id: str, got: list[float] | float) -> dict:
        """What the sample that took ``got`` cost js: from the key it was timed
        from to the next key sent after it, or to js at rest."""
        times = got if isinstance(got, list) else [got]
        end, costs = self.settled(), self.term.costs
        since = [t for ms, t in self.timed if ms in times] or [costs[-1][0]]
        start = [cost for t, cost in costs if t <= min(since)][-1]
        after = [cost for t, cost in costs if t > max(since)]
        return counters.row(f"{case_id}@{self.condition}", score.case_time(times), start, after[0] if after else end)

    def settle(self, gap_ms: float = 60, timeout: float = 5) -> None:
        """Let output stop. Hammered, js never stops drawing (its workers
        and spinner), so the wait is short and the cases sync on what
        their checks look for."""
        self.term.quiet(gap_ms, min(timeout, HAMMERED_SETTLE_S) if self.condition == "hammered" else timeout)

    def settle_view(self, gap_ms: float = 150, timeout: float = 5.0) -> bool:
        """Let what js draws above the input stop changing for ``gap_ms``.
        Unlike `settle`, the status bar is not waited for: hammered, its
        spinner and counters never stop, while a page key's redraw (slow
        under the hammer) must be read before the next timed key. False
        when the view never held still within ``timeout``."""
        deadline = time.monotonic() + timeout
        self.term.drain()
        last, still = transcript(self.screen.lines), time.monotonic()
        while time.monotonic() < deadline:
            chunk = self.term._next(min(deadline, time.monotonic() + gap_ms / 1000))
            if chunk is not None:
                self.term._take(chunk)
                now = transcript(self.screen.lines)
                if now != last:
                    last, still = now, time.monotonic()
            if time.monotonic() - still >= gap_ms / 1000:
                return True
        return False

    def clear(self, gap_ms: float = 40) -> None:
        """An empty input line, drawn, the screen quiet for ``gap_ms``."""
        self.term.drain()
        if input_text(self.screen):
            self.term.send("\x05\x15", "clear")
            self.term.wait(lambda sc: input_text(sc) == "" and cursor_at_input(sc), since=0, timeout=WAIT_S)
        self.settle(gap_ms, 3)

    def type(self, text: str) -> None:
        """``text`` on the input line, untimed. A long one is pasted, which js shows as a marker and sends whole."""
        if len(text) > 400:
            before = input_text(self.screen)
            self.term.send(f"\x1b[200~{text}\x1b[201~", "paste")
            self.term.wait(lambda s: input_text(s) != before, since=0, timeout=WAIT_S)
            return
        self.term.send(text, "type")
        # the input line's text is read stripped, so a trailing space is not looked for
        tail = text.splitlines()[-1][-20:].strip() if text.strip() else ""
        # a text taller than the input box has scrolled its prompt row away: its last rows are read, less their indent
        self.term.wait(lambda s: tail in input_text(s) or tail in "".join(row[2:] for row in s.lines[-3:]),
                       since=0, timeout=WAIT_S)

    def key(self, data: str, holds: Callable[[Screen], bool] | None = None, label: str = "",
            timeout: float = WAIT_S) -> float | None:
        """``data`` sent; ms to the output after which ``holds`` (else to the
        end of the burst of output it causes)."""
        self.term.drain()
        # mid-frame the cursor is wherever the last write left it: snapshot with it back in the input
        if at_prompt(self.screen) and not cursor_at_input(self.screen):
            self.term.wait(cursor_at_input, since=0, timeout=1)
            # what arrived while that waited is the last step's, not this key's
            self.term.drain()
        before = Snapshot(self.screen)
        if holds is not None:
            stale(holds, before, self.screen)
        # not drained again: output read after the baseline is judged by its stamp in the wait
        sent = self.term.send(data, label, drain=holds is None)
        if holds is None:
            if self.term.renders:      # the eval terminal: to the first frame committed after the key
                frame = self.term.frame
                holds = lambda sc, b: self.term.frame > frame  # noqa: E731
            else:
                return self.burst(sent)
        seen = self.waited(holds, before, sent, timeout)
        return None if seen.effect is None else self._timed(sent, seen)

    def _timed(self, sent: int, seen) -> float:
        """ms from ``sent`` to ``seen``'s effect, less the model's time. A
        result of no time is written to the timeline with how it came."""
        start = self.term.key_time(sent)
        ms = self.js_ms(start, seen.effect)
        if ms <= 0:
            self.term.timeline.record("zero_sample", sent=start, effect=seen.effect,
                                      model_ns=self.model_ns(start, seen.effect), **seen.extra)
        return ms

    def waited(self, holds, before: Snapshot, sent: int, timeout: float):
        """The wait for ``holds`` after what was sent at ``sent``. Output js
        wrote before that, read only now, is the last step's: the screen it
        leaves is the baseline the effect is judged by (`Terminal.wait`)."""
        baseline = [before]
        return self.term.wait(lambda s: holds_after(holds, baseline[0], s), since=sent, timeout=timeout,
                              rebase=lambda: baseline.__setitem__(0, Snapshot(self.screen)))

    def burst(self, sent: int) -> float | None:
        """ms from ``sent`` to the last byte of the output burst it caused
        (no byte for GAP_MS ends it)."""
        last = None
        deadline = time.monotonic() + (HAMMERED_SETTLE_S if self.condition == "hammered" else WAIT_S)
        while time.monotonic() < deadline:
            chunk = self.term._next(time.monotonic() + (GAP_MS / 1000 if last else WAIT_S))
            if chunk is None:
                break
            self.term._take(chunk)
            last = chunk[0]
        return None if last is None else self.js_ms(sent, last)

    def line(self, text: str, holds: Callable[[Screen], bool] | None = None) -> float | None:
        """``text`` typed (untimed), then Enter timed. A timed line is
        preceded by a marker line of its own (untimed), so an output that
        fills the screen the way the last sample's did still reads as new."""
        if holds is not None:
            if not at_prompt(self.screen):
                # a redraw (/new) or a closing picker still drawing; hammered, js is slow
                self.term.wait(at_prompt, since=0, timeout=WAIT_S)
            if not at_prompt(self.screen):
                raise WrongResult("the prompt was not on screen before the line: something the last step opened "
                                  "is still open")
            self.marker()
        self.clear(40 if holds is None else 15)
        self.type(text)
        return self.key("\r", holds, label=text[:40])

    def marker(self) -> None:
        """A line on the screen no sample drew: js's notice for an unknown
        command, which does nothing else."""
        tag = self.token()
        self.clear(15)
        self.type(f"/zz-jsmark-{tag}")
        self.term.send("\r", "marker")
        self.term.wait(lambda sc: sc.contains(f"zz-jsmark-{tag}") and input_text(sc) == "", since=0, timeout=WAIT_S)

    def stream(self, prompt: str) -> list[float]:
        """Each tagged chunk of a streamed answer: ms from the model sending
        it to the screen showing it. ``prompt`` is a directive; it gets a
        tag of its own, so only this sample's chunks are timed."""
        tag = self.token()
        prompt = f"{prompt} tag={tag}"
        end = f"{tag}-end"
        mine = re.compile(rf"\b{tag}r?-\d{{4}}\b")
        self.clear()
        self.type(prompt)
        sent = self.term.send("\r", "submit")
        seen: dict[str, list[int]] = {}
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            chunk = self.term._next(time.monotonic() + 1.0)
            if chunk is None:
                if end in self.screen.text():
                    break
                continue
            self.term._take(chunk)
            for found in mine.findall(self.screen.text()):
                seen.setdefault(found, []).append(chunk[0])
            if end in self.screen.text() and at_prompt(self.screen):
                break
        sends = {}
        for row in _rows(self.events):
            if row["t"] >= sent and mine.fullmatch(row["tag"]):
                sends.setdefault(row["tag"], row["t"])
        if end not in self.screen.text():
            raise WrongResult(f"the answer's end {end} never drew")
        # a tag on screen before it was sent is a row half drawn over: 0019 on its way to 0020 reads 0029
        first = ((next((at for at in seen.get(found, ()) if at > t), None), t) for found, t in sends.items())
        return [(at - t) / 1e6 for at, t in first if at is not None]

    def turn(self, prompt: str, holds: Callable[[Screen], bool], timeout: float = 60) -> float | None:
        """A turn from Enter to ``holds``, less the model's time."""
        self.clear()
        self.type(prompt)
        self.term.drain()
        before = Snapshot(self.screen)
        stale(holds, before, self.screen)
        sent = self.term.send("\r", "submit", drain=False)
        seen = self.waited(holds, before, sent, timeout)
        return None if seen.effect is None else self._timed(sent, seen)

    def no_turn_on_screen(self, timeout: float = 60) -> None:
        """Before a sample (untimed): no turn running in the window on screen.
        A subagent an earlier case started hands its result to the main agent
        when it ends, which starts a turn of its own; a key timed while that
        turn streams times the stream (or, with its model time taken out,
        nothing), and a typed line steers it. The status bar's spinner turns
        only for the window on screen (`repl._bar_turning`), so the hammer's
        hidden workers do not hold this up; one whose window the last sample
        left on screen never stops, and is not waited for."""
        self.term.drain()
        if self.condition == "hammered" and current_window(self.screen) not in (None, 1):
            return
        if busy(self.screen):
            self.term.wait(lambda sc: at_prompt(sc) and not busy(sc), since=0, timeout=timeout)
            self.settle(60, 2)

    def idle_prompt(self, timeout: float = 60) -> None:
        """Wait for the REPL's turn to end: the prompt back and no spinner
        in the status bar. Hammered, the workers keep a spinner going, so
        only the prompt is waited for and the spinner briefly."""
        self.term.wait(at_prompt, since=0, timeout=timeout)
        quiet = HAMMERED_SETTLE_S * 10 if self.condition == "hammered" else timeout
        self.term.wait(lambda sc: at_prompt(sc) and not busy(sc), since=0, timeout=quiet)
        self.settle(60, 5)


class WrongResult(Exception):
    """A sample whose result is wrong: the case scores 0 and names why."""


def stale(holds, before: Snapshot, screen: Screen) -> None:
    """A check that holds before the key is sent cannot time the key."""
    if holds_after(holds, before, screen):
        raise WrongResult("the check held before the key was sent")


def _rows(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except OSError:
        return []


def _tail_rows(path: Path, size: int = 1 << 16) -> list[dict]:
    """The last lines of a JSON Lines file (the model log grows long)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class Snapshot:
    def __init__(self, screen: Screen) -> None:
        self.lines = list(screen.lines)
        self.cursor = screen.cursor
        self.input = input_text(screen)


def holds_after(holds, before: Snapshot, screen: Screen) -> bool:
    try:
        return holds(screen, before)
    except TypeError:
        return holds(screen)


# ------------------------------------------------------------------ predicates

def at_prompt(screen: Screen) -> bool:
    row = min(screen.cursor[1], len(screen.lines) - 1)
    return screen.lines[row].lstrip().startswith(PROMPT) or any(line.lstrip().startswith(PROMPT)
                                                                 for line in screen.lines[-4:])


SPINNER = set("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")


def busy(screen: Screen) -> bool:
    """The status bar's spinner is going: a turn or a worker is running."""
    for row in range(len(screen.lines) - 1, -1, -1):
        if screen.lines[row].lstrip().startswith(PROMPT):
            return row > 0 and any(ch in SPINNER for ch in screen.lines[row - 1])
    return False


def input_text(screen: Screen) -> str:
    """The input box's text: the prompt row and the rows a long line wraps
    onto below it."""
    lines = screen.lines
    for row in range(len(lines) - 1, -1, -1):
        stripped = lines[row].lstrip()
        if stripped.startswith(PROMPT):
            text = stripped[len(PROMPT):].lstrip()
            for more in lines[row + 1:]:
                text = text.rstrip("\n") + more
            return text.strip()
    return ""


def shows(needle: str) -> Callable:
    """js drew something new above the input, and ``needle`` is on the
    screen: a command's output that says what it is."""
    def holds(screen: Screen, before: Snapshot) -> bool:
        return transcript(screen.lines) != transcript(before.lines) and screen.contains(needle)
    return holds


def shows_to(end: str, needle: str) -> Callable:
    """The output below the line's marker (`Session.marker`) is drawn to
    ``end`` and holds ``needle``. An output taller than the screen has
    scrolled the marker and its own first lines away: then its end is enough."""
    def holds(screen: Screen, before: Snapshot) -> bool:
        rows = transcript(screen.lines)
        marker = max((n for n, row in enumerate(rows) if "zz-jsmark-" in row), default=-1)
        below = rows[marker + 1:]
        return any(end in row for row in below) and (marker < 0 or any(needle in row for row in below))
    return holds


def help_page(sf: dict, verb: str) -> Callable:
    """The page of ``verb`` is drawn to its last word: below the line's marker,
    or on a screen it has filled, the marker scrolled away."""
    usage = f"js {verb}" if verb in sf["shell_commands"] else f"/{verb}"

    def holds(screen: Screen, before: Snapshot) -> bool:
        rows = transcript(screen.lines)
        marker = max((n for n, row in enumerate(rows) if "zz-jsmark-" in row), default=-1)
        below = [row for row in rows[marker + 1:] if row.strip(" ─")]
        return bool(below) and below[-1].split()[-1] == sf["help_ends"][verb] and (
            marker < 0 or any(usage in row for row in below))
    return holds


def input_is(text: str) -> Callable:
    return lambda screen, before: input_text(screen) == text


def input_changed() -> Callable:
    return lambda screen, before: input_text(screen) != before.input


def cursor_at_input(screen: Screen) -> bool:
    """The cursor is in the input box (the prompt row or a row below it),
    where js leaves it at the end of every frame."""
    for row in range(len(screen.lines) - 1, -1, -1):
        if screen.lines[row].lstrip().startswith(PROMPT):
            return screen.cursor[1] >= row
    return False


def cursor_moved() -> Callable:
    return lambda screen, before: cursor_at_input(screen) and screen.cursor != before.cursor


def advanced(n: int = 1) -> Callable:
    """The cursor ``n`` cells right of where it was, in the input box: a
    typed character drawn (a space included, which the screen's text cannot
    show at the end)."""
    return lambda screen, before: (cursor_at_input(screen) and screen.cursor[0] == before.cursor[0] + n
                                   and screen.cursor[1] == before.cursor[1])


def changed() -> Callable:
    return lambda screen, before: screen.lines != before.lines


def transcript(lines: list[str]) -> list[str]:
    """The rows above the status bar: what js has drawn, without the input
    box and the status bar (whose clock and counters change on their own)."""
    for row in range(len(lines) - 1, -1, -1):
        if lines[row].lstrip().startswith(PROMPT):
            return lines[:max(0, row - 1)]
    return lines


def output_changed() -> Callable:
    """js drew something above the input: a command's output, a notice,
    a pane or a scroll. Enter clearing the input line is not enough."""
    return lambda screen, before: transcript(screen.lines) != transcript(before.lines)


# ------------------------------------------------------------------ cases

@dataclass
class ReplCase:
    test: str
    name: str
    run: Callable[[Session], list[float] | float | None]     # one sample; None: the effect never came
    samples: int = CASE_SAMPLES
    reset: Callable[[Session], None] | None = None           # after each sample, untimed
    covers: dict = field(default_factory=dict)
    conditions: tuple[str, ...] = score.CONDITIONS

    @property
    def id(self) -> str:
        return f"repl.{self.test}/{self.name}"


def L(test: str, name: str, line: str, holds: Callable | None = None, **kw) -> ReplCase:
    """A command line typed, then Enter timed to its effect."""
    return ReplCase(test, name, lambda s: s.line(line, holds), **kw)


def A(test: str, name: str, text: str, **kw) -> ReplCase:
    """A prompt typed, then Enter timed to its one-line answer drawn: the
    answer carries this sample's token."""
    def run(s: Session):
        tag = s.token()
        ms = s.turn(f"{text} jsmark:answer n=1 tag={tag}", shows(f"{tag}-end"))
        s.idle_prompt()
        return ms
    return ReplCase(test, name, run, **kw)


def K(test: str, name: str, data: str, holds: Callable | None = None, *, before: str = "", **kw) -> ReplCase:
    """``before`` typed (untimed), then ``data`` timed to its effect."""
    def run(s: Session):
        s.clear()
        if before:
            s.type(before)
        return s.key(data, holds, label=name)
    return ReplCase(test, name, run, **kw)


def edit_cases(sf: dict) -> list[ReplCase]:
    word = "jsmark edits this line of text"
    out = [ReplCase("typing", f"char-{slug(name)}", lambda s, c=c: (s.clear(), s.key(c, advanced()))[1], samples=5)
           for c, name in (("a", "a"), ("Z", "capital"), ("5", "digit"), ("/", "slash"), (" ", "space"))]
    out.append(ReplCase("typing", "char-at-typing-speed", lambda s: _typing(s, "ten keys a second", 0.1),
                        samples=1))
    out += [
        K("typing-burst", "burst-60", "x" * 60, input_is("x" * 60)),
        K("typing-burst", "burst-500", "y" * 500, lambda s, b: input_text(s).count("y") >= 500),
        ReplCase("typing-burst", "held-key", lambda s: _held(s), samples=1),
    ]
    for name, data in (("left", "\x1b[D"), ("right", "\x1b[C"), ("char-back", "\x02"), ("char-forward", "\x06"),
                       ("word-back", "\x1bb"), ("word-forward", "\x1bf"), ("start", "\x01"), ("end", "\x05"),
                       ("home-key", "\x1b[H"), ("end-key", "\x1b[F")):
        pre = "\x1b[D" * 8 if name in ("right", "char-forward", "word-forward", "end", "end-key") else ""
        out.append(ReplCase("cursor", name, lambda s, d=data, p=pre: (_typed(s, word, p), s.key(d, cursor_moved()))[1]))
    for name, data in (("backspace", "\x7f"), ("delete", "\x1b[3~"), ("kill-word", "\x17"), ("kill-line", "\x0b"),
                       ("kill-to-start", "\x15"), ("kill-word-forward", "\x1bd")):
        pre = "\x01" if name in ("delete", "kill-line", "kill-word-forward") else ""
        out.append(ReplCase("deleting", name, lambda s, d=data, p=pre: (_typed(s, word, p), s.key(d, input_changed()))[1]))
    out.append(ReplCase("deleting", "yank", lambda s: (_typed(s, word, ""), s.key("\x17", input_changed()),
                                                      s.key("\x19", input_changed()))[2]))
    paste = lambda text: "\x1b[200~" + text + "\x1b[201~"  # noqa: E731
    out += [
        K("paste", "line", paste("jsmark pasted line"), input_is("jsmark pasted line")),
        K("paste", "page", paste("\n".join(f"pasted line {n}" for n in range(60))), changed()),
        K("paste", "large-block", paste("jsmark large paste line of text\n" * 6000), changed(), samples=2),
        K("image-paste", "clipboard-image", "\x16", changed(), covers={"setting": ["PASTE_IMAGE_COMMAND"]}),
        A("attach", "at-path", f"look at @{sf['files']}/text-1k.txt"),
        A("attach", "at-image", f"see @{sf['files']}/image.png"),
        L("attach", "at-missing", "read @/no/such/jsmark/file.txt", changed()),
    ]
    return out


def vi_cases(sf: dict) -> list[ReplCase]:
    """The vi-mode cases, each condition's last but /quit: each switches vi
    mode on and back off through the ex line, which works from any vi state."""
    out: list[ReplCase] = []
    # vi mode: a multi-line input and the ex line
    # said by js, or keys typed at once go to the mode before it
    vi = lambda s: s.line("/set EDITING_MODE vi", shows_to("to: vi", "to: vi"))  # noqa: E731
    # ggdG: every line a sample left in the input, where `clear` empties one
    emacs = lambda s: (s.term.send("\x1b"), s.settle(60, 2), s.term.send("ggdG"), s.settle(60, 2),  # noqa: E731
                       s.term.send(":"), s.settle(60, 2), s.term.send("set EDITING_MODE emacs\r"), s.settle(120, 3),
                       s.clear())
    out += [
        ReplCase("multi-line-input", "newline", lambda s: (vi(s), s.clear(), s.term.send("i"), s.type("first line"),
                                                          s.key("\r", changed()))[4], reset=emacs),
        ReplCase("multi-line-input", "grow-to-ten-lines", lambda s: (vi(s), s.clear(), s.type("i" + "\r".join(
            f"line {n}" for n in range(9))), s.key("\rline 9", changed()))[3], reset=emacs),
        ReplCase("multi-line-input", "between-lines", lambda s: (vi(s), s.clear(), s.type("ione\rtwo\rthree"),
                                                                s.key("\x1b[A", cursor_moved()))[3], reset=emacs),
        ReplCase("ex-line", "open", lambda s: (vi(s), s.clear(), s.key("\x1b"), s.key(":", changed()))[3],
                 reset=lambda s: (s.key("\x1b"), emacs(s)), covers={"action": ["ex_open"]}),
        ReplCase("ex-line", "cancel", lambda s: (vi(s), s.clear(), s.key("\x1b"), s.key(":"), s.key("\x1b", changed()))[4],
                 reset=emacs, covers={"action": ["ex_cancel"]}),
        ReplCase("ex-line", "run", lambda s: (vi(s), s.clear(), s.key("\x1b"), s.key(":"), s.type(f"set {a_setting()}"),
                                             s.key("\r", changed()))[5], reset=emacs, covers={"action": ["ex_run"]}),
        ReplCase("ex-line", "normal-mode-keys", lambda s: (vi(s), s.clear(), s.term.send("i"), s.type("word one two"),
                                                          s.key("\x1b"), s.key("b", cursor_moved()))[5], reset=emacs),
        ReplCase("ex-line", "insert-mode", lambda s: (vi(s), s.clear(), s.key("\x1b"), s.key("i"),
                                                     s.key("x", input_changed()))[4], reset=emacs),
    ]
    return out


def _typed(s: Session, text: str, then: str) -> None:
    """``text`` on the input line and the cursor moved by ``then`` (Lefts,
    or Ctrl-A), every byte of it drawn before the case's key goes: the
    cursor is waited for at the column the moves lead to."""
    s.clear()
    s.type(text)
    s.term.wait(lambda sc: cursor_at_input(sc), since=0, timeout=WAIT_S)
    end = s.screen.cursor[0]
    if then:
        target = end - len(text) if then == "\x01" else end - then.count("\x1b[D")
        s.term.send(then, "move")
        s.term.wait(lambda sc: cursor_at_input(sc) and sc.cursor[0] == target, since=0, timeout=WAIT_S)
    s.settle(50, 3)


def _typing(s: Session, text: str, gap: float) -> list[float]:
    s.clear()
    out = []
    for char in text:
        ms = s.key(char, advanced())
        if ms is not None:
            out.append(ms)
        time.sleep(gap)
    return out


def _held(s: Session) -> list[float]:
    """A held key: 'k' repeating at 30 a second for a second."""
    s.clear()
    out = []
    for n in range(1, 31):
        ms = s.key("k", lambda screen, before, n=n: input_text(screen).count("k") >= n)
        if ms is not None:
            out.append(ms)
        time.sleep(1 / 30)
    return out


# What Tab completes after a command of each completion kind js declares
# (`Command.complete`): the text typed before Tab.
COMPLETE_INPUT = {"set": ["/set WINDOW_CL", "/set ", "/set WINDOW_CLOSE "], "fset": ["/fset ", "/fset THE"],
                  "path": ["{verb} {files}/tr", "{verb} {files}/"], "events": ["{verb} ", "{verb} t"],
                  "agents": ["{verb} ", "{verb} sub"], "models": ["{verb} ", "{verb} jsm"]}
COMPLETION_TESTS = {"set": "completion-settings", "fset": "completion-settings",
                    "path": "completion-names", "events": "completion-names"}
# Name kinds the spec asks Tab to complete; a build that declares none of
# them for any command has nothing to time there (reported, not a case).
SPEC_NAME_KINDS = ("agents", "models", "sessions", "skills")


def completion_cases(sf: dict) -> list[ReplCase]:
    menu = changed()
    out = [
        K("completion-commands", "verb", "\t", menu, before="/he", covers={"completion": ["verb"]}),
        K("completion-commands", "verbs", "\t", menu, before="/", covers={"completion": ["verb"]}),
        K("completion-names", "attach-path", "\t", menu, before=f"read @{sf['files']}/text-",
          covers={"completion": ["attach"]}),
    ]
    for verb, kind in sf["completions"].items():
        if kind == "demo":
            out.append(K("completion-commands", "demo-group", "\t", input_is(f"/{verb} conversation"),
                         before=f"/{verb} conv", covers={"completion": [verb]}))
        for n, text in enumerate(COMPLETE_INPUT.get(kind, [])):
            line = text.format(verb="/" + verb, files=sf["files"])
            out.append(K(COMPLETION_TESTS.get(kind, "completion-names"), f"{slug(verb)}-{n}", "\t", menu, before=line,
                         covers={"completion": [verb]}))
    return [_tidy(c) for c in out]


def not_offered(sf: dict) -> dict[str, str]:
    """What the spec's REPL tests ask for that this build does not have."""
    out = {}
    kinds = set(sf["completions"].values())
    for kind in SPEC_NAME_KINDS:
        if kind not in kinds:
            out[f"completion of {kind}"] = f"no command declares {kind} completion (Command.complete)"
    if not any(verb == "window" for verb in sf["completions"]):
        out["completion of /window ops"] = "/window declares no completion"
    out["moving through the model picker"] = ("the picker lists the models of logged-in providers, and a login "
                                               "made for it becomes the session's provider")
    if "demo" not in sf["commands"]:
        out["/demo"] = "this build has no /demo command (repl.demo has no cases)"
    return out


def _tidy(case: ReplCase) -> ReplCase:
    """Close a completion menu after the sample."""
    case.reset = lambda s: (s.term.send("\x1b", "close"), s.settle(30, 2), s.clear())
    return case


def history_cases(sf: dict) -> list[ReplCase]:
    return [
        K("history-recall", "previous", "\x1b[A", input_changed(), covers={"key": ["up"]}),
        ReplCase("history-recall", "far-back", lambda s: (s.clear(), [s.term.send("\x1b[A") for _ in range(200)],
                                                          s.settle(30, 3), s.key("\x1b[A", input_changed()))[3]),
        ReplCase("history-recall", "next", lambda s: (s.clear(), s.term.send("\x1b[A\x1b[A"), s.settle(30, 2),
                                                      s.key("\x1b[B", input_changed()))[3]),
        K("history-search", "open", "\x12", changed(), covers={"action": ["history_search"]},
          reset=lambda s: (s.term.send("\x07"), s.settle(30, 2))),
        ReplCase("history-search", "search", lambda s: (s.clear(), s.term.send("\x12"), s.settle(30, 2),
                                                        s.key("jsmark history 7", changed()))[3],
                 reset=lambda s: (s.term.send("\x07"), s.settle(30, 2), s.clear())),
    ]


def turn_cases(sf: dict) -> list[ReplCase]:
    slow = "jsmark:answer n=200 rate=40"
    stopped = sf["interrupted"]
    return [
        A("submit", "prompt", "jsmark submit this", covers={"action": ["submit"]}),
        ReplCase("submit", "accepted", lambda s: s.turn("jsmark submit again", lambda sc, b: input_text(sc) == ""),
                 reset=lambda s: s.idle_prompt()),
        ReplCase("steering", "queued-line", lambda s: (s.clear(), s.type(slow), s.term.send("\r"), s.settle(200, 2),
                                                       s.line("jsmark steer this", shows("jsmark steer this")))[4],
                 reset=_interrupted),
        ReplCase("interrupt", "escape-streaming", lambda s: _interrupt(s, slow, "\x1b", stopped),
                 covers={"action": ["cancel_turn"]}),
        ReplCase("interrupt", "ctrl-c-streaming", lambda s: _interrupt(s, slow, "\x03", stopped), covers={"action": ["interrupt"]}),
        ReplCase("interrupt", "ctrl-c-running-tool", lambda s: _interrupt(s, _call("shell", command="sleep 30"), "\x03", stopped)),
        ReplCase("interrupt", "escape-stops-tool", lambda s: _interrupt(s, _call("shell", command="sleep 30"), "\x1b", "exit 137"))
        if sf["escape_stops_tool"] else
        ReplCase("interrupt", "escape-running-tool", lambda s: _interrupt(s, _call("shell", command="sleep 30"), "\x1b", stopped)),
        ReplCase("interrupt", "ctrl-c-reasoning", lambda s: _interrupt(s, "jsmark:reason n=300 rate=40", "\x03", stopped)),
    ]


def _call(name: str, **arguments) -> str:
    return "jsmark:call b64=" + model_mod.encode({"name": name, "arguments": arguments})


def _calls(*calls: tuple[str, dict]) -> str:
    return "jsmark:call b64=" + model_mod.encode([{"name": n, "arguments": a} for n, a in calls])


def _interrupt(s: Session, prompt: str, key: str, stopped: str) -> float | None:
    """A turn started; ``key`` timed to js saying the turn is interrupted:
    the notice below this turn's own prompt or answer, or its prompt back in
    the input line, not a notice an earlier sample left on screen (hammered, a running row's timer changes the screen before it)."""
    tid = s.token()
    tag = f"tag={tid}"
    mine = re.compile(rf"{tid}r?-\d{{4}}")
    s.clear()
    s.type(f"{prompt} {tag}")
    s.term.send("\r", "submit")

    def under_way(sc: Screen) -> bool:
        # the model has answered (a chunk of this turn sent: reasoning is not drawn), or a tool runs;
        # before that a key cancels a turn the model never answered, which says so differently
        if any(mine.fullmatch(str(row.get("tag", ""))) for row in _tail_rows(s.events)):
            return True
        text = "".join(transcript(sc.lines))
        asked = text.rfind(tag)
        return asked >= 0 and ("▌" if jsapi.has_setting("TOOLS_DISPLAY") else "…") in text[asked:]

    s.term.wait(lambda sc: input_text(sc) == "" and under_way(sc), since=0, timeout=3 * WAIT_S)
    time.sleep(0.15)
    s.term.drain()

    def interrupted(sc: Screen, before: Snapshot) -> bool:
        # its first mention on screen: each chunk of the answer names the turn too, and a slow js
        # has scrolled the prompt away
        text = "".join(transcript(sc.lines))
        asked = text.find(tid)
        return asked >= 0 and stopped in text[asked:] or tid in input_text(sc)

    ms = s.key(key, interrupted)
    s.idle_prompt()
    return ms


def _interrupted(s: Session) -> None:
    s.term.send("\x03", "stop")
    s.idle_prompt()
    s.clear()


def help_cases(sf: dict) -> list[ReplCase]:
    out = [L("help", "commands", "/help", shows("/" + list(sf["commands"].values())[-1].split()[0])),
           L("help", "window", "/help window", output_changed(), covers={"command": ["help"]})]
    # /help VERB prints the command's page; up to 9d9fe389 the whole command list, with the verb's line in it.
    # /help set and /help fset are topics that take a NAME: bare, they say so. /help window lists the window keys.
    for verb, usage in sf["commands"].items():
        listed = help_page(sf, verb) if sf["help_ends"] else shows_to("@path/to/file", "/" + usage.split()[0])
        drawn = {"set": shows("/help set NAME"), "fset": shows("/help fset NAME"), "window": shows("/window"),
                 "on": shows("/on") if sf["help_ends"] else listed}.get(verb, listed)
        out.append(L("help", f"command-{slug(verb)}", f"/help {verb}", drawn,
                     samples=ENTRY_SAMPLES, covers={"help_command": [verb]}))
    for key, info in sf["settings"].items():
        tab, section = info["place"]
        drawn = shows_to(f"In settings.json: tab {tab}, section {section}." if tab else key, info["doc"][:40] or key)
        out.append(L("help", f"set-{slug(key)}", f"/help set {key}", drawn, samples=ENTRY_SAMPLES,
                     covers={"help_setting": [key]}))
    for key, doc in sf["fset"].items():
        out.append(L("help", f"fset-{slug(key)}", f"/help fset {key}", shows(doc[:40] or key), samples=ENTRY_SAMPLES,
                     covers={"help_fset": [key]}))
    for op in sf["window_ops"]:
        out.append(L("help", f"window-op-{slug(op)}", f"/window help {op}", output_changed(), samples=ENTRY_SAMPLES,
                     covers={"window_op_help": [op]}))
    return out


def command_cases(sf: dict) -> list[ReplCase]:
    c = output_changed()
    viewed = Path(sf["files"]) / "viewed"
    name = a_setting().split()[0]
    group = "TOOLS" if name.startswith("TOOLS") else "TOOL"
    out = [
        L("settings", "dump", "/set", c, covers={"command": ["set"]}),
        L("settings", "show-one", f"/set {name}", shows(name)),
        L("settings", "set-one", "/set SHELL_LIVE_LINES_MAX 14", c),
        L("settings", "clear-one", "/set -SHELL_LIVE_LINES_MAX", c),
        L("settings", "wildcard", "/set *_FILE", shows("_FILE")),
        L("settings", "wildcard-group", f"/set {group}_*", shows(f"{group}_")),
        L("settings", "save", "/save", c, covers={"command": ["save"]}),
        L("settings", "load", f"/load {sf['files']}/script.jsrc", c, covers={"command": ["load"]}),
        L("fset-and-themes", "list", "/fset", c, covers={"command": ["fset"]}),
    ]
    for key in sf["fset"]:
        out.append(L("fset-and-themes", f"entry-{slug(key)}", f"/fset {key}", c, samples=ENTRY_SAMPLES,
                     covers={"fset": [key]}))
    # THEME and CODE_STYLE are /fset entries, not settings: set, js says `NAME: value`
    for theme in sf["themes"]:
        out.append(L("fset-and-themes", f"theme-{slug(theme)}", f"/fset THEME {theme}", shows(f"THEME: {theme}"), samples=ENTRY_SAMPLES,
                     covers={"theme": [theme]}))
    for style in sf["code_styles"]:
        out.append(L("fset-and-themes", f"code-style-{slug(style)}", f"/fset CODE_STYLE {style}",
                     shows(f"CODE_STYLE: {style}")))
    out += [
        L("session-commands", "session", "/sessions search" if "sessions" in sf["commands"] else "/session", c,
          covers={"command": ["session"]}, reset=_escape),
        L("session-commands", "name", "/name jsmark-named-chat", c, covers={"command": ["name"]}),
        L("session-commands", "stats", "/stats", c, covers={"command": ["stats"]}),
        L("session-commands", "copy", "/copy", c, covers={"command": ["copy"]}),
        *([ReplCase("session-commands", "view", lambda s: _viewed(s, viewed), covers={"command": ["view"]},
                    reset=lambda s: viewed.unlink(missing_ok=True))] if "view" in sf["commands"] else []),
        L("session-commands", "new-chat", "/new", c, covers={"command": ["new"]}, conditions=("idle", "hammered")),
        *([L("session-commands", "sessions", "/sessions", c, covers={"command": ["sessions"]}, reset=_escape)]
          if "sessions" in sf["commands"] else []),
        ReplCase("compaction", "compact", lambda s: (_chatted(s), s.line("/compact", c))[1],
                 covers={"command": ["compact"]}, samples=2),
        ReplCase("compaction", "compact-focus", lambda s: (_chatted(s), s.line("/compact keep the decisions", c))[1],
                 samples=2),
        L("compaction", "compact-auto-on", "/compact auto on", c),
        L("model-commands", "model", "/model", c, covers={"command": ["model"]}, reset=_escape),
        L("model-commands", "model-set", "/model fake", c),
        L("model-commands", "model-list", "/model list", c),
        L("model-commands", "model-refresh", "/model refresh", c),
        L("agent-commands", "agent", "/agent", c, covers={"command": ["agent"]}),
        L("agent-commands", "agent-prompt", "/agent prompt", c),
        L("agent-commands", "tools", "/tools", c, covers={"command": ["tools"]}),
        L("agent-commands", "skill", "/skill", c, covers={"command": ["skill"]},
          reset=_escape),
        L("job-commands", "jobs", "/jobs", c, covers={"command": ["jobs"]}),
        L("job-commands", "cancel", "/cancel", c, covers={"command": ["cancel"]}),
        L("job-commands", "agents", "/agents" if "TOOLS_DISPLAY" in sf["settings"] else "/jobs open",
          lambda sc, b: agents_open(sc), covers={"command": ["agents"]},
          reset=_close_agents),
        *(L("job-commands", f"shell-{verb}", f"/{verb} --help", help_page(sf, verb), covers={"command": [verb]})
          for verb in sf["shell_commands"]),
        L("shell-commands", "cd", f"/cd {sf['files']}", c, covers={"command": ["cd"]}),
        L("shell-commands", "jail-add", f"/jail add {sf['files']}/text-1k.txt", c, covers={"command": ["jail"]}),
        L("shell-commands", "jail-drop", f"/jail drop {sf['files']}/text-1k.txt", c),
        L("shell-commands", "exec", "/exec echo jsmark-exec", shows("jsmark-exec"), covers={"command": ["exec"]}),
        L("shell-commands", "alias", f"/alias jt /set {name}", c, covers={"command": ["alias"]}),
        L("shell-commands", "alias-run", "/jt", c),
        L("shell-commands", "on", "/on", c, covers={"command": ["on"]}),
    ]
    return out


def window_cases(sf: dict) -> list[ReplCase]:
    c = output_changed()
    W = "\x17"
    reopen = lambda s: (s.line("/window new name jsmark-w", None), s.line("/window kill", None))  # noqa: E731
    out = [
        L("window-open-and-close", "new", "/window new", c, reset=lambda s: s.line("/window kill", None),
          covers={"op": ["new"], "command": ["window"]}),
        ReplCase("window-open-and-close", "kill", lambda s: (s.line("/window new", None), s.line("/window kill", c))[1],
                 covers={"op": ["kill"]}),
        ReplCase("window-open-and-close", "kill-others", lambda s: (s.line("/window new", None),
                                                                     s.line("/window new", None),
                                                                     s.line("/window kill_others", c))[2],
                 covers={"op": ["kill_others"]}),
        L("window-open-and-close", "kill-finished", "/window kill_finished", c, covers={"op": ["kill_finished"]}),
        ReplCase("window-open-and-close", "closed", lambda s: (reopen(s), s.line("/window closed", c))[1],
                 covers={"op": ["closed"]}),
        ReplCase("window-open-and-close", "reopen", lambda s: (reopen(s), s.line("/window reopen 1", c))[1],
                 reset=lambda s: s.line("/window kill", None), covers={"op": ["reopen"]}),
        # /window agent sets the current window's agent: a window of its own, not the main one
        ReplCase("window-open-and-close", "agent", lambda s: (s.line("/window new", None),
                                                             s.line(f"/window agent subagents/{WORKER_AGENT}",
                                                                    shows(f"subagents/{WORKER_AGENT}")))[1],
                 reset=lambda s: (s.line("/window kill", None), s.line("/window 1", None)), covers={"op": ["agent"]}),
        ReplCase("window-open-and-close", "key-kill", lambda s: (s.line("/window new", None), s.key(W + "k", c))[1],
                 covers={"action": ["window_kill"]}),
    ]
    with_two = _with_two
    for name, keys_ in (("next", W + "n"), ("previous", W + "p"), ("back", W + "b"), ("up", W + "u")):
        out.append(ReplCase("window-switching", f"key-{name}", lambda s, k=keys_: (with_two(s), s.key(k, c))[1],
                            covers={"action": [f"window_{name}"]}))
    out.append(ReplCase("window-switching", "key-active", lambda s: (_active_two(s), s.key(W + "+", lambda sc, b: current_window(sc) not in (None, 1)))[1],
                        covers={"action": ["window_active"]}, reset=_worker_done))
    for n in range(1, 10):
        out.append(ReplCase("window-switching", f"key-window-{n}", lambda s, n=n: (
            _windows(s, 10), s.line(f"/window {2 if n == 1 else 1}", None), s.key(W + str(n), on_window(n)))[2],
            covers={"action": [f"window_{n}"]}, samples=ENTRY_SAMPLES))
    for op in ("next", "previous", "back", "up"):
        out.append(ReplCase("window-switching", f"op-{op}", lambda s, op=op: (with_two(s), s.line(f"/window {op}", c))[1],
                            covers={"op": [op]}))
    out += [
        ReplCase("window-switching", "goto", lambda s: (with_two(s), s.line("/window goto 1", c))[1], covers={"op": ["goto"]}),
        ReplCase("window-switching", "key-goto", lambda s: (with_two(s), s.key(W + "g", changed()))[1],
                 covers={"action": ["window_goto"]}, reset=_escape),
        ReplCase("window-switching", "by-number", lambda s: (with_two(s), s.line("/window refnum 1", on_window(1)))[1],
                 covers={"op": ["refnum"]}),
        ReplCase("window-switching", "by-name", lambda s: (with_two(s), s.line("/window 1", None),
                                                            s.line("/window refnum jsmark-two", lambda sc, b: current_window(sc) == s.two))[2]),
    ]
    # each split op from a state it changes: two windows with rows of their own
    splits = {
        "show": lambda s: (_two_filled(s), s.line("/window 2", None), s.line("/window hide", None),
                           s.line("/window show 2", c))[3],
        "hide": lambda s: (_two_filled(s), s.line("/window hide", c))[1],
        "hide_others": lambda s: (_two_filled(s), s.line("/window hide_others", c))[1],
        "swap": lambda s: (_two_filled(s), s.line("/window 2", None), s.line("/window hide", None),
                           s.line("/window swap 2", c))[3],
        "grow": lambda s: (_two_filled(s), s.line("/window grow 3", c))[1],
        "shrink": lambda s: (_two_filled(s), s.line("/window shrink 3", c))[1],
        "size": lambda s: (_two_filled(s), s.line("/window size 6", None), s.line("/window size 12", c))[2],
        "balance": lambda s: (_two_filled(s), s.line("/window grow 6", None), s.line("/window balance", c))[2],
    }
    for op, run in splits.items():
        out.append(ReplCase("window-splits", op, run, covers={"op": [op]}))
    # a marker first, as for key-list: without it the check holds before the key goes
    out.append(ReplCase("window-splits", "key-hide", lambda s: (_two_filled(s), s.marker(), s.key(W + "h", c))[2],
                        covers={"action": ["window_hide"]}))
    out.append(ReplCase("window-splits", "key-focus-next",
                        lambda s: (_two_filled(s), s.marker(), s.key(W + "w", c))[2],
                        covers={"action": ["window_focus_next"]}))
    out += [
        ReplCase("window-list", "list", lambda s: (with_two(s), s.line("/window list", c))[1], covers={"op": ["list"]}),
        ReplCase("window-list", "key-list", lambda s: (with_two(s), s.marker(), s.key(W + "l", c))[2],
                 covers={"action": ["window_list"]}),
        ReplCase("window-list", "keys", lambda s: s.line("/window keys", c), covers={"op": ["keys"]}),
        ReplCase("window-list", "key-keys", lambda s: (s.marker(), s.key(W + "?", c))[1], covers={"action": ["window_keys"]}),
        ReplCase("window-list", "name", lambda s: (with_two(s), _silent(s, f"/window name jsmark-renamed-{s.token()}",
                                                                         lambda sc, line: line.split()[-1] in sc.text()))[1],
                 covers={"op": ["name"]}),
        ReplCase("window-list", "number", lambda s: (with_two(s), s.line("/window number 5", on_window(5)))[1],
                 covers={"op": ["number"]}),
        ReplCase("window-list", "move", lambda s: (_two_filled(s), s.line("/window move 1", c))[1], covers={"op": ["move"]}),
        ReplCase("window-list", "help", lambda s: s.line("/window help", c), covers={"op": ["help"]}),
        L("window-list", "model", "/window model fake", c, covers={"op": ["model"]}),
        ReplCase("window-list", "overview-32", lambda s: (_windows(s, 32), s.line("/window list", c))[1], samples=2),
        ReplCase("many-windows", "list-100", lambda s: (_windows(s, 100), s.line("/window list", c))[1], samples=2),
        ReplCase("many-windows", "switch-100", lambda s: (_windows(s, 100), s.line("/window refnum 99", on_window(99)))[1],
                 samples=2),
        ReplCase("many-windows", "next-100", lambda s: (_windows(s, 100), s.key(W + "n", on_window(2)))[1], samples=2),
    ]
    return out


STATUS_WINDOW = re.compile(r"^\[\d\d:\d\d\] \[(\d+)\]")


def current_window(screen: Screen) -> int | None:
    """The window the status bar says is current."""
    for line in reversed(screen.lines):
        found = STATUS_WINDOW.match(line.strip())
        if found:
            return int(found[1])
    return None


def on_window(n: int) -> Callable:
    return lambda screen, before: current_window(screen) == n


def _one_window(s: Session) -> None:
    """Back to the main conversation alone on screen: every later case
    draws in the whole screen. Hammered, the hammer's windows stay open
    (killing a worker's window stops the worker): the bench's own windows
    are killed and the rest hidden."""
    if getattr(s, "board_hidden", False):
        s.line("/set -BOARD_LINES_MAX", None)
        s.board_hidden = False
    s.many = 0
    if s.condition == "hammered" and len(getattr(s, "bench_windows", ())) > 20:
        # closing so many one by one takes longer than a new hammer
        s.bench_windows = set()
        s.line("/window 1", None)
        s.line("/window kill_others", None)
        _hammer(s)
        return
    if s.condition == "hammered":
        for number in sorted(getattr(s, "bench_windows", set()), reverse=True):
            # waited for: hammered, the status bar names the window late, and a window
            # not killed here keeps its name, which the next `_with_two` cannot take
            s.line(f"/window refnum {number}", None)
            if s.term.wait(lambda sc, n=number: current_window(sc) == n, since=0, timeout=WAIT_S).effect is not None:
                s.line("/window kill", None)
        s.bench_windows = set()
        s.line("/window 1", None)
        s.line("/window hide_others", None)
        return
    s.line("/window 1", None)
    s.line("/window kill_others", None)
    s.windows_open, s.windows_known = 1, True


def _with_two(s: Session) -> None:
    """Window 1 and a new window (current), nothing else of the bench's
    open; ``s.two`` is its number (2 but under the hammer)."""
    _one_window(s)
    s.two = _new_window(s, "jsmark-two")
    s.windows_open, s.windows_known = 2, True


def _two_filled(s: Session) -> None:
    """Two windows on screen, each with rows of output, window 1 current."""
    _with_two(s)
    tag = s.token()
    s.clear()
    s.type(f"jsmark:answer n=12 tag={tag}")
    s.term.send("\r", "fill")
    s.term.wait(lambda sc: sc.contains(f"{tag}-end"), since=0, timeout=8)
    s.idle_prompt(10)
    s.line("/window 1", None)
    s.line("/help", None)


def _active_two(s: Session) -> None:
    """A hidden window with output not yet seen, window 1 current: a
    worker the main conversation started, still streaming in its own
    window (a finished worker's window has nothing new)."""
    _one_window(s)
    # a turn still running (a last step's) would take this line as steering, not as a turn
    s.idle_prompt()
    tag = s.token()
    s.active_worker = f"act{tag}"
    s.turn("jsmark:call b64=" + model_mod.encode({"name": "task", "arguments": {"agent_id": WORKER_AGENT,
        "tasks": [f"jsmark:worker id={s.active_worker} rounds=6 chunks=5 rate=10"]}}) + f" tag={tag}",
        shows(f"{tag}-done"))
    # not idle_prompt: the running worker keeps the spinner going, and it has to be running
    time.sleep(1.0)
    s.term.drain()


def _worker_done(s: Session) -> None:
    """The worker _active_two started ended (idle, its window closing
    cancelled it), and the turn its result starts in the main conversation too."""
    _one_window(s)
    name = getattr(s, "active_worker", "")
    s.term.wait(lambda sc: any(name in line and (" ok:" in line or " cancelled:" in line) for line in sc.lines), since=0, timeout=10)
    s.idle_prompt(30)


def _silent(s: Session, line: str, verify: Callable) -> float | None:
    """An op that draws nothing: timed from Enter to the prompt back and
    empty, then checked untimed in /window list."""
    s.clear()
    s.type(line)
    ms = s.key("\r", lambda sc, b: input_text(sc) == "")
    # waited for, not looked at once: hammered, js draws the list late
    if s.line("/window list", lambda sc, b: verify(sc, line)) is None:
        raise WrongResult(f"{line!r} left no trace in /window list")
    return ms


def _windows(s: Session, count: int) -> None:
    """At least ``count`` windows open (exactly, but for the hammer's own),
    window 1 current (untimed)."""
    if getattr(s, "many", 0) >= count:
        have = s.many                      # the last case's, left open for this one
    elif s.condition == "hammered":
        have = _open_windows(s)
    else:
        have = getattr(s, "windows_open", 1)
        if have > count or not getattr(s, "windows_known", False):
            s.line("/window kill_others", None)
            have = 1
        s.windows_known = True
    if count > 20 and have < count:
        # the board panel hidden until `_one_window`: 9d9fe389 has no room for its prompt with 28 windows under one
        s.line("/set BOARD_LINES_MAX 0", None)
        s.board_hidden = True
    for _ in range(have, count):
        if _new_window(s) is None:
            break                  # WINDOW_MAX: js made no window
    s.windows_open = max(have, count)
    s.many = s.windows_open if count > 20 else 0
    s.line("/window 1", None)
    # hammered, the status bar names window 1 late: a key timed before it does reads the old one
    s.term.wait(lambda sc: current_window(sc) == 1, since=0, timeout=WAIT_S)


OPEN_WINDOWS = re.compile(r"(\d+) windows? open of WINDOW_MAX")


def _open_windows(s: Session) -> int:
    """How many windows /window list says are open: its count line waited
    for (hammered, js draws the list late)."""
    def listed(sc: Screen, before: Snapshot) -> bool:
        # below the marker line `Session.line` draws first: not a list an earlier step left
        rows = transcript(sc.lines)
        marker = max((n for n, line in enumerate(rows) if "zz-jsmark-" in line), default=-1)
        return any(OPEN_WINDOWS.search(line) for line in rows[marker + 1:])

    s.line("/window list", listed)
    found = [int(m[1]) for line in s.screen.lines if (m := OPEN_WINDOWS.search(line))]
    return found[-1] if found else 1


def _new_window(s: Session, name: str = "") -> int | None:
    """A new window, current; the bench's own, closed by _one_window."""
    s.clear()
    s.type("/window new" + (f" name {name}" if name else ""))
    before = current_window(s.screen)
    s.term.send("\r", "new window")
    # WAIT_S: hammered, js is seconds late, and a window made after this gave up is one nobody closes
    seen = s.term.wait(lambda sc: current_window(sc) not in (None, before), since=0, timeout=WAIT_S)
    number = current_window(s.screen) if seen.effect is not None else None
    if number is not None:
        s.bench_windows = getattr(s, "bench_windows", set()) | {number}
    s.settle(20, 2)
    return number


def a_setting() -> str:
    """A setting both this js and its /set have, and a value for it."""
    return "TOOLS_DISPLAY 2" if jsapi.has_setting("TOOLS_DISPLAY") else "DEBUG off"


# How much js shows of a tool's exchange, of reasoning and of a kernel cell: what each look is called
# in a case, and what sets it. Up to 9d9fe389 each was a setting of its own, whose default is the calm look
# js has now, and whose fullest is the one /debug turns on.
LEVELS = {"TOOLS_DISPLAY": (0, 1, 2, 3), "REASONING_DISPLAY": (0, 1, 2, 3),
          "KERNEL_VERBOSITY": ("quiet", "normal", "verbose")}


def looks(setting: str) -> list[tuple[int | str, str]]:
    levels = LEVELS[setting]
    if jsapi.has_setting(setting):
        return [(level, f"/set {setting} {level}") for level in levels]
    return [(levels[1], "/debug off"), (levels[-1], "/debug on")]


def screen_cases(sf: dict) -> list[ReplCase]:
    c = output_changed()
    files = sf["files"]
    sessions = "/sessions search" if "sessions" in sf["commands"] else "/session"      # the picker
    calm, full = looks("TOOLS_DISPLAY")[jsapi.has_setting("TOOLS_DISPLAY")][1], looks("TOOLS_DISPLAY")[-1][1]
    actions = {action["name"] for action in sf["actions"]}
    out = fold_cases(sf) if "fold_toggle" in actions else [
        ReplCase("fold-reasoning", "toggle", lambda s: (_reasoned(s), s.key("\x0f", c))[1],
                 covers={"action": ["reasoning_toggle"]}),
        ReplCase("fold-reasoning", "toggle-back", lambda s: (_reasoned(s), s.key("\x0f", c), s.key("\x0f", c))[2]),
    ]
    out += [
        ReplCase("fold-results", "tools-display", lambda s: (_tooled(s), s.line(full, c))[1],
                 covers={"command": ["debug"], "setting": ["DEBUG"]}, reset=_calm),
        ReplCase("fold-results", "tools-quiet", lambda s: (_tooled(s), s.line(calm, c))[1]),
        ReplCase("fold-results", "long-result-fold", lambda s: (_tooled(s), s.key("\x0f", c))[1]),
        # a page key moves js's scrollback cursor a page and the view follows only once the cursor
        # leaves it, so a press can move nothing on screen: the press that moves the view is timed
        ReplCase("paging", "page-up", lambda s: (_scrollback(s), _page(s, "\x1b[5~", c))[1],
                 covers={"action": ["scroll_up"]}, reset=lambda s: (s.term.send("\x1b[6~" * 40), s.settle_view())),
        ReplCase("paging", "page-down", lambda s: (_scrollback(s), _paged_up(s, 6), _page(s, "\x1b[6~", c))[2],
                 covers={"action": ["scroll_down"]}, reset=lambda s: (s.term.send("\x1b[6~" * 40), s.settle_view())),
        *(ReplCase("paging", name, lambda s, key=key, up=up: (_scrollback(s), None if up else _paged_up(s, 6), s.key(key, c))[2],
                   covers={"action": [action]}, reset=lambda s: (s.term.send("\x1b[6~" * 40), s.settle_view()))
          for name, action, key, up in (
              ("half-page-up", "scroll_half_up", "\x1b[5;3~", True), ("half-page-down", "scroll_half_down", "\x1b[6;3~", False),
              ("line-up", "scroll_line_up", "\x1b[1;5A", True), ("line-down", "scroll_line_down", "\x1b[1;5B", False)) if action in actions),
        *([ReplCase("paging", "top-of-reply", _to_reply, covers={"action": ["scroll_reply"]},
                    reset=lambda s: (s.term.send("\x1b[6~" * 40), s.settle_view()))] if "scroll_reply" in actions else []),
        # a redraw draws what was there: timed to the end of its output (the frame it commits)
        K("scrolling", "redraw", "\x0c", None, covers={"action": ["redraw"]}),
        ReplCase("scrolling", "page-to-top", lambda s: (_scrollback(s), s.key("\x1b[5~" * 40, c))[1]),
        # the view moved up and its redraw read before the timed key: a redraw
        # still coming would be read in the key's wait and time nothing
        ReplCase("scrolling", "back-to-bottom", lambda s: (_scrollback(s), _paged_up(s, 10),
                                                          s.key("\x1b[6~" * 40, c))[2]),
        ReplCase("scrolling", "suspend-and-resume", _suspend, covers={"action": ["suspend"]}),
        ReplCase("scrolling", "eof-in-line", lambda s: (s.clear(), s.type("abc"), s.key("\x01"), s.key("\x04", input_changed()))[3],
                 covers={"action": ["eof"]}),
    ]
    for name, size in (("smaller", (120, 40)), ("larger", (240, 70)), ("narrow", (40, 60)), ("short", (200, 10))):
        out.append(ReplCase("resize", name, lambda s, size=size: _resize(s, size)))
    for rate in (20, 100):
        out.append(ReplCase("answer-text", f"plain-{rate}", lambda s, r=rate: s.stream(f"jsmark:answer n=60 rate={r}"),
                            samples=1))
    for kind, test in (("structure", "answer-structure"), ("table", "answer-tables"), ("wide-table", "answer-tables"),
                       ("code", "answer-code"), ("code-plain", "answer-code")):
        out.append(ReplCase(test, kind, lambda s, k=kind: s.stream(f"jsmark:answer n=40 rate=50 kind={k}"),
                            samples=1))
    for look, switch in looks("REASONING_DISPLAY"):
        out.append(ReplCase("reasoning", f"display-{look}", lambda s, on=switch: (
            s.line(on, None), s.stream("jsmark:reason n=40 rate=50"))[1], samples=1, reset=_calm))
    for look, switch in looks("TOOLS_DISPLAY"):
        for tool, args in (("read", {"file_path": f"{files}/text-100k.txt", "start_line": 1, "end_line": 300}),
                           ("write", {"file_path": f"{files}/scratch-out.txt", "content": "x\n" * 50, "overwrite": True}),
                           ("patch", {"file_path": f"{files}/patch-me.py", "old_string": "alpha = 1", "new_string": "alpha = 1"}),
                           ("fs_search", {"pattern": "needle_marker", "path": f"{files}/tree", "output_mode": "content"})):
            out.append(ReplCase("file-tool-rows", f"{tool}-display-{look}", lambda s, t=tool, a=args, on=switch: (
                s.line(on, None), _row(s, _call(t, **a)))[1], covers={"tool": [tool]}, reset=_calm,
                conditions=score.CONDITIONS if look == (2 if jsapi.has_setting("TOOLS_DISPLAY") else 1) else ("idle",)))
    out += [
        ReplCase("shell-rows", "live-output", lambda s: _row(s, _call(
            "shell", command="for i in 1 2 3 4 5; do echo jsmark-live-$i; sleep 0.1; done"))),
        ReplCase("shell-rows", "handle", lambda s: _row(s, _call("shell", command="sleep 3; echo late", timeout=1))),
        ReplCase("shell-rows", "long-result", lambda s: _row(s, _call("shell", command=f"cat {files}/text-1m.txt"))),
    ]
    for look, switch in looks("KERNEL_VERBOSITY"):
        for name, code in (("code", "x = 21 * 2\nx"), ("output", "for i in range(50): print('jsmark', i)"),
                           ("error", "1 / 0")):
            out.append(ReplCase("kernel-rows", f"{name}-{look}", lambda s, code=code, on=switch: (
                s.line(on, None), _row(s, _call("kernel", code=code)))[1], reset=_calm,
                conditions=score.CONDITIONS if look == "normal" else ("idle",)))
    out += [
        ReplCase("tool-row-states", "ok", lambda s: _row(s, _call("shell", command="echo ok"))),
        ReplCase("tool-row-states", "no", lambda s: _row(s, _call("shell", command=f"grep -q zz_nothing {files}/text-1k.txt"))),
        ReplCase("tool-row-states", "failed", lambda s: _row(s, _call("read", file_path="/no/such/jsmark"))),
        ReplCase("tool-row-states", "cancelled", lambda s: _interrupt(s, _call("shell", command="sleep 20"), "\x03", sf["interrupted"])),
        ReplCase("tool-row-states", "refused", lambda s: _row(s, _call("zz_no_such_tool", x=1))),
        ReplCase("tool-row-states", "timed-out", lambda s: _row(s, _call("shell", command="sleep 2", timeout=1))),
        ReplCase("diffs", "small", lambda s: _row(s, _call("patch", file_path=f"{files}/patch-me.py",
                                                            old_string="alpha = 1", new_string="alpha = 1"))),
        ReplCase("diffs", "large", lambda s: _row(s, _call("write", file_path=f"{files}/big-diff.txt",
                                                            content="changed line\n" * 3000, overwrite=True))),
        ReplCase("images", "image-result", lambda s: _row(s, _call("read", file_path=f"{files}/image.png"))),
        A("images", "attached-image", f"see @{files}/image.png"),
        L("notices", "unknown-command", "/zzunknown", c),
        L("notices", "setting-error", f"/set {a_setting().split()[0]} notavalue", c),
        L("notices", "message-line", "/exec echo jsmark-message", c),
        ReplCase("notices", "model-error", lambda s: s.turn("jsmark:fail", c)),
    ]
    for count in (1, 8, 32):
        out.append(ReplCase("subagent-notices", f"workers-{count}", lambda s, n=count: s.turn(
            "jsmark:call b64=" + model_mod.encode({"name": "task", "arguments": {"agent_id": WORKER_AGENT,
                "tasks": [f"jsmark:worker id=sn{n}x{k}" for k in range(n)]}}), shows("started")),
            reset=lambda s: s.idle_prompt(), samples=2))
    out += [
        ReplCase("status-bar", "running", lambda s: s.turn("jsmark:answer n=100 rate=30", c),
                 reset=_interrupted),
        ReplCase("status-bar", "tool-running", lambda s: s.turn(_call("shell", command="sleep 1"), c),
                 reset=lambda s: s.idle_prompt()),
        ReplCase("status-bar", "idle-again", _idle_again),
        # a picker is timed to its first frame (c); a key for it waits until it has the screen
        # (`_picker`): under the hammer js opens it late, and a key sent before goes to the input line
        ReplCase("pickers", "session-open", lambda s: s.line(sessions, c), reset=_escape),
        ReplCase("pickers", "session-move", lambda s: (_picker(s, sessions), s.key("\x1b[B", c))[1], reset=_escape),
        ReplCase("pickers", "session-close", lambda s: (_picker(s, sessions),
                                                        s.key("\x1b", lambda sc, b: at_prompt(sc)))[1]),
        ReplCase("pickers", "model-open", lambda s: s.line("/model", c), reset=_escape),
        ReplCase("pickers", "skill-open", lambda s: s.line("/skill", c), reset=_escape),
        ReplCase("pickers", "skill-move", lambda s: (_picker(s, "/skill"), s.key("\x1b[B", changed()))[1],
                 reset=_escape),
        ReplCase("agents-view", "open", lambda s: (_close_agents(s), s.key("\x17a", lambda sc, b: agents_open(sc)))[1], covers={"action": ["agents"]},
                 reset=_close_agents),
        ReplCase("agents-view", "with-32", lambda s: (_agents(s, 32), _close_agents(s), s.key("\x17a", lambda sc, b: agents_open(sc)))[2],
                 reset=_close_agents, samples=2),
        ReplCase("agents-view", "move", lambda s: (_agents(s, 32), _open_agents(s), s.key("\x1b[B", c))[2],
                 reset=_close_agents),
        ReplCase("agents-view", "close", lambda s: (_close_agents(s), _open_agents(s),
                                                     s.key("q", lambda sc, b: not agents_open(sc)))[2]),
        ReplCase("agents-view", "complete-key", lambda s: (s.clear(), s.type("/hel"), s.key("\t", input_changed()))[2],
                 covers={"action": ["complete"]}, reset=lambda s: (s.term.send("\x1b"), s.clear())),
    ]
    return out


def _paged_up(s: Session, pages: int) -> None:
    """The view ``pages`` pages up from where it is, its redraw done:
    synced on the view moving (untimed), then on it holding still."""
    s.key("\x1b[5~" * pages, output_changed(), label="page up")
    s.settle_view()


def _page(s: Session, key: str, holds, tries: int = 3) -> float | None:
    """The first press of ``key`` that moves the view, timed."""
    for _ in range(tries):
        ms = s.key(key, holds, label="page", timeout=2.0)
        if ms is not None:
            return ms
    return None


def _to_reply(s: Session) -> float | None:
    """From the end of an answer longer than the screen to its first line."""
    tag = s.token()
    s.turn(f"jsmark:answer n=200 tag={tag}", shows(f"{tag}-end"))
    s.idle_prompt()
    if s.screen.contains(f"{tag}-0000"):
        raise WrongResult("the answer fits on the screen")
    return s.key("\x1b[1;3H", lambda sc, b: sc.contains(f"{tag}-0000"))


def _scrollback(s: Session) -> None:
    """Pages of output above the screen, the view at the bottom."""
    if not getattr(s, "scrolled", False):
        for _ in range(3):
            s.line("/set", None)
        s.scrolled = True
    s.term.send("\x1b[6~" * 40, "bottom")
    # seen only once js has handled the keys before it: hammered, that can take longer than a settle
    s.marker()
    s.settle_view()


def _suspend(s: Session) -> float | None:
    """Ctrl-Z to the screen redrawn: js gives the terminal back and takes it
    again. No shell is above js on the bench's terminals, so the kernel
    drops the stop between the two."""
    s.clear()
    ms = s.key("\x1a", label="suspend")
    s.settle(60, 3)
    if ms is not None and not at_prompt(s.screen):
        raise WrongResult("after Ctrl-Z the prompt is not on screen")
    return ms


def _quit(s: Session) -> float | None:
    """/quit typed; Enter to js gone."""
    s.clear()
    s.type("/quit")
    t = s.term.send("\r", "quit")
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline and s.term.alive():
        s.term.drain()
        time.sleep(0.001)
    return None if s.term.alive() else (time.monotonic_ns() - t) / 1e6


def _picker(s: Session, command: str) -> None:
    """``command``'s picker open and drawn, its keys its own (untimed): the
    prompt gone from the screen, then the picker's drawing done."""
    s.line(command, None)
    s.term.wait(lambda sc: not at_prompt(sc), since=0, timeout=WAIT_S)
    s.settle(100, 2)


def _escape(s: Session) -> None:
    """Close a picker or pane: Esc until the prompt is back. An Esc that
    reaches js before the picker has the keys goes to the input line."""
    for _ in range(3):
        s.term.send("\x1b", "escape")
        if s.term.wait(at_prompt, since=0, timeout=5).effect is not None:
            break
    s.settle(50, 2)
    s.clear()


AGENTS_VIEW = "── agents ──"      # the agents pane's title rule, on screen while it is open


def agents_open(screen: Screen) -> bool:
    return screen.contains(AGENTS_VIEW)


def _open_agents(s: Session) -> None:
    if not agents_open(s.screen):
        s.term.send("\x17a", "agents")
        s.term.wait(agents_open, since=0, timeout=5)
    s.settle(50, 2)


def _close_agents(s: Session) -> None:
    """Close the agents view (its key toggles it): the prompt back."""
    # q closes the view while it has the keys; Ctrl-W a gives it them (Esc gives them back to the input)
    for keys_ in ("q", "\x05\x15\x17a", "q"):
        if not agents_open(s.screen):
            break
        s.term.send(keys_, "close agents")
        s.term.wait(lambda sc: not agents_open(sc), since=0, timeout=1.5)
    s.clear()
    s.settle(50, 2)


def _chatted(s: Session, turns: int = 2) -> None:
    """A few turns in the chat since the last sample, so a compaction has
    something to summarize."""
    for _ in range(turns):
        tag = s.token()
        s.turn(f"jsmark:answer n=3 tag={tag}", shows(f"{tag}-end"))
        s.idle_prompt()


def _viewed(s: Session, viewed: Path) -> float | None:
    """An answer in the chat, then /view timed to the editor having run on
    it: the editor touches ``viewed``."""
    _chatted(s, 1)
    s.line(f"/set EDITOR_PROGRAM touch {viewed}", None)
    return s.line("/view", lambda sc, b: viewed.exists())


def recover(s: Session) -> bool:
    """After a wrong case: close whatever is open and get the prompt back,
    so the next case starts where every case starts. False: it did not
    come back, and the session is ended (the next case starts a new one)."""
    s.term.timeline.dump(s.screen, s.term.cell_dir)
    for data in ("\x1b", "\x07", "\x03"):
        s.settle(100, 1)
        if at_prompt(s.screen):
            break
        s.term.send(data, "recover")
        s.term.wait(at_prompt, since=0, timeout=3)
    if at_prompt(s.screen):
        s.clear()
        return True
    s.close()
    return False


def _row(s: Session, prompt: str) -> float | None:
    """A turn whose one tool call's row is drawn: Enter to the turn's end
    (this sample's closing answer drawn), less the model's time."""
    tag = s.token()
    ms = s.turn(f"{prompt} tag={tag}", lambda sc, b: sc.contains(f"{tag}-done") and at_prompt(sc), timeout=60)
    s.idle_prompt()
    return ms


def _idle_again(s: Session) -> float | None:
    """A turn's answer drawn and the status bar back at the prompt."""
    tag = s.token()
    ms = s.turn(f"jsmark:answer n=1 tag={tag}", lambda sc, b: at_prompt(sc) and sc.contains(f"{tag}-end"))
    s.idle_prompt()
    return ms


def _reasoned(s: Session) -> None:
    if not getattr(s, "reasoned", False):
        tag = s.token()
        s.turn(f"jsmark:reason n=30 tag={tag}", lambda sc, b: sc.contains(f"{tag}-end"))
        s.idle_prompt()
        s.reasoned = True


def _calm(s: Session) -> None:
    for line in dict.fromkeys(looks(setting)[jsapi.has_setting(setting)][1] for setting in LEVELS):
        s.line(line, None)


def _fold_setup(s: Session) -> tuple[str, str]:
    """Two answers on screen, each with its thinking folded, both tagged."""
    tags = (s.token(), s.token())
    for tag in tags:
        if s.turn(f"jsmark:reason n=3 answer=1 tag={tag}", shows(f"{tag}-end")) is None:
            raise WrongResult(f"the fold fixture's answer {tag} never drew")
        s.idle_prompt()
    if not all(s.screen.contains(f"{tag}-end") and not s.screen.contains(f"{tag}r-0001") for tag in tags):
        raise WrongResult("the fixture did not leave two answers on screen with their thinking folded")
    return tags


def _fold_mark(screen: Screen, tag: str) -> bool:
    """The fold mark is on this answer, folded: its first row carries it, or
    (up to 9d9fe389) the nearest `reasoning` row above it does."""
    if jsapi.has_setting("REASONING_DISPLAY"):
        for row, line in enumerate(screen.lines):
            if f"{tag}-end" in line:
                heading = next((up for up in reversed(screen.lines[:row]) if up.lstrip().startswith("reasoning")), "")
                return "▸" in heading and " to choose" not in heading and (" to expand" in heading or " to fold" in heading)
        return False
    return any(f"{tag}-0000" in line and "▸" in line and "shows the reasoning" in line for line in screen.lines)


def fold_cases(sf: dict) -> list[ReplCase]:
    def detail(tags: tuple[str, ...], visible: bool) -> Callable:
        return lambda sc, before: all(sc.contains(f"{tag}-end") and sc.contains(f"{tag}r-0001") == visible
                                      for tag in tags)

    def toggle(s: Session, collapse: bool = False) -> float | None:
        _, tag = _fold_setup(s)
        if collapse and s.key("\x0f", detail((tag,), True)) is None:
            raise WrongResult("opening the marked fold failed")
        return s.key("\x0f", detail((tag,), not collapse))

    previous, following = "\x1b" + KEY["up"], "\x1b" + KEY["down"]

    def move(s: Session, down: bool) -> float | None:
        first, last = _fold_setup(s)

        def marked(tag: str) -> Callable:
            # one mark on screen: a frame read half-way shows the new mark with the old one not yet repainted
            other = last if tag == first else first
            return lambda sc: _fold_mark(sc, tag) and not _fold_mark(sc, other)

        # The answer can arrive a frame before it takes the mark.
        if s.term.wait(marked(last), since=0, timeout=WAIT_S).effect is None:
            raise WrongResult("the last answer never took the mark")
        if down and s.key(previous, marked(first)) is None:
            raise WrongResult("the mark did not move to the first answer")
        return s.key(following if down else previous, marked(last if down else first))

    def every(s: Session, command: str | None) -> float | None:
        tags = _fold_setup(s)
        if command == "close" and s.line("/fold open", detail(tags, True)) is None:
            raise WrongResult("opening both answers failed")
        if command is None:
            return s.key("\x1bo", detail(tags, True))
        return s.line(f"/fold {command}".rstrip(), detail(tags, command != "close"))

    out = [
        ReplCase("fold-reasoning", "toggle", toggle, covers={"action": ["fold_toggle"]}),
        ReplCase("fold-reasoning", "toggle-back", lambda s: toggle(s, collapse=True)),
        ReplCase("fold-reasoning", "select-previous", lambda s: move(s, False), covers={"action": ["fold_previous"]}),
        ReplCase("fold-reasoning", "select-next", lambda s: move(s, True), covers={"action": ["fold_next"]}),
        ReplCase("fold-reasoning", "toggle-all", lambda s: every(s, None), covers={"action": ["fold_all"]}),
    ]
    if "fold" in sf["commands"]:
        out.extend(ReplCase("fold-reasoning", f"command-{word or 'toggle'}", lambda s, word=word: every(s, word),
                            covers={"command": ["fold"]}) for word in ("", "open", "close"))
    return out


def demo_cases(sf: dict) -> list[ReplCase]:
    if "demo" not in sf["commands"]:
        return []

    def chat_prompt(sc: Screen) -> bool:
        # The demo has its own input line and omits the live chat's status bar.
        for row in range(len(sc.lines) - 1, 0, -1):
            if sc.lines[row].lstrip().startswith(PROMPT):
                return bool(re.match(r"^\[\d\d:\d\d\].*\bctx ", sc.lines[row - 1]))
        return False

    def show(s: Session, group: str) -> float | None:
        s.clear()
        s.type(f"/demo {group}".rstrip())

        def drawn(sc: Screen) -> bool:
            if chat_prompt(sc) or not at_prompt(sc):
                return False
            if group == "colors":
                return sc.contains("━━ colors ━━") or sc.contains("── palette slots")
            return any(line.startswith(("━━ ", "── ")) for line in transcript(sc.lines))

        # the demo draws one of everything, and closing it redraws the chat: hammered or on the
        # deep chat each takes longer than a key's usual wait
        ms = s.key("\r", drawn, label="open demo", timeout=60)
        if not chat_prompt(s.screen):
            # The first demo frame is timed, but the examples are still being drawn, and up to
            # 9d9fe389 js can lose a key typed meanwhile: q goes once the view has settled, and again.
            for _ in range(3):
                s.settle_view(timeout=60)
                s.clear()
                s.type("q")
                if s.key("\r", chat_prompt, label="close demo", timeout=20) is not None:
                    break
            else:
                raise WrongResult("closing the demo did not return to the original window")
        return ms

    return [ReplCase("demo", group or "all", lambda s, group=group: show(s, group), covers={"command": ["demo"]})
            for group in ("", "colors")]


def _tooled(s: Session) -> None:
    if not getattr(s, "tooled", False):
        tag = s.token()
        s.turn(_call("shell", command=f"cat {s.setup['files']}/text-100k.txt") + f" tag={tag}",
               lambda sc, b: sc.contains(f"{tag}-done"))
        s.idle_prompt()
        s.tooled = True


def _agents(s: Session, count: int) -> None:
    if getattr(s, "agents_started", 0) < count:
        tag = s.token()
        s.turn("jsmark:call b64=" + model_mod.encode({"name": "task", "arguments": {"agent_id": WORKER_AGENT,
            "tasks": [f"jsmark:worker id=av{k} sleep=600" for k in range(count)]}}) + f" tag={tag}",
            lambda sc, b: sc.contains(f"{tag}-done"))
        s.idle_prompt()
        s.agents_started = count


def _resize(s: Session, size: tuple[int, int]) -> float | None:
    """A resize is a redraw of what was there (as Ctrl-L is): timed to the
    end of the output it causes, or with the eval terminal to the first frame
    committed after it; the prompt must be on screen after. The screen's own
    lines change the moment the bench resizes it, so they say nothing of js."""
    profile = s.bench.profile
    s.term.drain()
    frame = s.term.frame if s.term.renders else None
    t = s.term.resize(*size)
    if frame is not None:
        seen = s.term.wait(lambda sc: s.term.frame > frame and at_prompt(sc), since=t, timeout=WAIT_S)
        ms = None if seen.effect is None else s.js_ms(t, seen.effect)
    else:
        ms = s.burst(t)
        if ms is not None and not at_prompt(s.screen):
            ms = None if s.term.wait(at_prompt, since=0, timeout=WAIT_S).effect is None else ms
    s.term.resize(profile.cols, profile.rows)
    s.settle(100, 3)
    return ms


def startup_cases(sf: dict) -> list[ReplCase]:
    """Startup runs in a session of its own per sample (`run`)."""
    return [ReplCase("startup-view", "banner", lambda s: None, samples=2),
            ReplCase("startup-view", "resume-standard", lambda s: None, samples=2)]


def all_cases(sf: dict) -> list[ReplCase]:
    # /quit ends the session, so it is each condition's last case
    quit_ = ReplCase("session-commands", "quit", _quit, samples=1, covers={"command": ["quit"]})
    cases = (edit_cases(sf) + completion_cases(sf) + history_cases(sf) + turn_cases(sf) + help_cases(sf)
             + command_cases(sf) + window_cases(sf) + screen_cases(sf) + demo_cases(sf) + vi_cases(sf)
             + [quit_] + startup_cases(sf))
    repeated: Counter = Counter()
    for case in cases:
        repeated[case.test] += len(case.conditions) > 1
        if repeated[case.test] > FEW:
            case.conditions = ("idle",)
    return cases


# ------------------------------------------------------------------ running

def prepare(bench) -> dict:
    """The homes and files a REPL run uses."""
    root = bench.work_root / "repl"
    if "repl_setup" in bench.services:
        return bench.services["repl_setup"]
    from .. import data

    root.mkdir(parents=True, exist_ok=True)
    files = data.workspace(root / "files")
    user = homes.user_home(root / "user")
    project = root / "project"
    project.mkdir(parents=True, exist_ok=True)
    home = homes.make_home(root / "home")
    # the agent the bench's task calls run (a task call must name one)
    install_workers(home / "etc" / "agents")
    with open(home / "jsrc", "a") as rc:
        rc.write(f"set PASTE_IMAGE_COMMAND cat {files}/image.png\nset SUBAGENT_WORKERS_MAX 64\n"
                 "set SUBAGENT_TREE_MAX 64\n")
    # a long prompt history to recall and search
    history = home / "var" / "sessions" / "history.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text("".join(json.dumps({"text": f"jsmark history {n}", "cwd": str(project)}) + "\n" for n in range(2000)))
    # a model list for /model to complete; its provider has no login, so no run is on it
    cache = home / "var" / "cache" / "models-cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"jsmark-cached": {"models": [f"model-{n}" for n in range(200)]}}))
    env = homes.child_env(bench.js_root, home, user)
    for which in ("standard", "deep"):
        chat.install(bench.python, env, home, project, f"jsmark-{which}", which)
    shutil.copytree(home, root / "home-pristine", symlinks=True)
    setup = {"root": root, "files": files, "user": user, "project": project, "pristine": root / "home-pristine",
             "models_dev": root / "models-dev.json"}
    setup["models_dev"].write_text(json.dumps(MODELS_DEV))
    bench.services["repl_setup"] = setup
    return setup


def _session(bench, setup: dict, condition: str, name: str) -> Session:
    """js's REPL not started yet, on a home of its own; ``name`` is its cell's directory."""
    home = setup["root"] / f"home-{name}"
    if home.exists():
        shutil.rmtree(home)
    shutil.copytree(setup["pristine"], home, symlinks=True)
    env = homes.child_env(bench.js_root, home, setup["user"], setup["model_port"],
                          {"JSMARK_HTTP_PORT": str(bench.services.get("http_port", "")),
                           "JSMARK_MODELS_DEV": str(setup["models_dev"]),
                           "PATH": os.environ.get("PATH", "/usr/bin")})
    if profiles.limits(bench.profile):
        env = profiles.scope_env(env)
    return Session(bench, {**setup, "home": home, "env": env}, condition, bench.run_dir / "cells" / name)


def hammer_running(s: Session, since: int, wait_s: float = 3.0) -> bool:
    """A hammer worker's request ended after ``since`` (the log has a
    request when it ends, so this waits a little for one)."""
    deadline = time.monotonic() + wait_s
    while True:
        for row in _tail_rows(s.log):
            if str(row.get("agent", "")).startswith("hw") and row.get("t1", 0) >= since:
                return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)


def _start(session: Session, condition: str) -> None:
    session.start(*(["-s", "jsmark-deep"] if condition == "deep" else []))
    if condition == "deep":
        # the deep chat is several contexts long: its first turn compacts it (CLI Mark's deep resume
        # times that), so one untimed turn goes first and every case runs on the deep chat after it
        tag = session.token()
        session.turn(f"jsmark:answer n=1 tag={tag}", shows(f"{tag}-end"), timeout=DEEP_FIRST_TURN_S)
        session.idle_prompt(DEEP_FIRST_TURN_S)
    if condition == "hammered":
        _hammer(session)


# Cases that end the chat's workers (a new chat), after which the hammer is started again.
ENDS_HAMMER = ("new-chat", "kill-others")


def _hammer(session: Session) -> None:
    """The hammer: HAMMER_WORKERS workers that outlast the session (it ends
    them when js exits), started with the task tool."""
    session.hammers = getattr(session, "hammers", 0) + 1
    tasks = [f"jsmark:worker id=hw{session.hammers}x{k} rounds={HAMMER_ROUNDS} chunks=20 rate=20"
             for k in range(HAMMER_WORKERS)]
    tag = session.token()
    session.turn("jsmark:call b64=" + model_mod.encode({"name": "task", "arguments": {"tasks": tasks, "agent_id": WORKER_AGENT}})
                 + f" tag={tag}", lambda sc, b: sc.contains(f"{tag}-done"), timeout=60)
    session.idle_prompt()


def _startup(bench, setup: dict, condition: str, name: str, case: ReplCase) -> tuple[list[float], str]:
    samples = []
    for n in range(case.samples):
        session = _session(bench, setup, condition, f"{name}-start{n}")
        try:
            words = ["-s", "jsmark-standard"] if case.name == "resume-standard" else []
            if condition == "deep" and case.name == "banner":
                words = ["-s", "jsmark-deep"]
            samples.append(session.start(*words))
            if bench.counting:
                bench.counts.append(counters.row(f"{case.id}@{condition}", samples[-1], (0, 0), session.settled()))
        except RuntimeError as exc:
            return samples, str(exc)[:300]
        finally:
            session.close()
    return samples, ""


# Two cases of a run that counts instructions, in no score: js to its first prompt, and js left alone at it.
COUNTED_ONLY = ("start-to-prompt", "idle-10s")


def _counted_only(bench, setup: dict, condition: str, name: str, case: ReplCase) -> tuple[list[float], str]:
    samples = []
    for n in range(case.samples):
        session = _session(bench, setup, condition, f"{name}-{case.name}{n}")
        try:
            ms, since, until = session.start(*(["-s", "jsmark-deep"] if condition == "deep" else [])), (0, 0), session.prompt_cost
            if case.name == "idle-10s":
                if condition == "hammered":
                    _hammer(session)
                ms, since = 10_000.0, session.settled()
                time.sleep(10)
                until = session.term.counter.read()
            bench.counts.append(counters.row(f"{case.id}@{condition}", ms, since, until))
            samples.append(ms)
        except RuntimeError as exc:
            return samples, str(exc)[:300]
        finally:
            session.close()
    return samples, ""


def selected(bench, sf: dict) -> list[ReplCase]:
    cases = all_cases(sf)
    if bench.counting:
        cases += [ReplCase("counting", name, lambda s: None, samples=case_mod.COUNTED_SAMPLES) for name in COUNTED_ONLY]
    return [c for c in cases if matches(f"repl.{c.test}", bench.tests) or matches(c.id, bench.tests)]


def run(bench, run_index: int) -> list[score.CaseRun]:
    """One run: its cells side by side, one after another when the profile
    limits the cores or the terminal draws on a compositor."""
    setup = prepare(bench)
    def job(cell: tuple) -> tuple[list[score.CaseRun], list[dict]]:
        own = replace(bench, counts=[])
        return _cell(own, setup, run_index, *cell), own.counts

    jobs = [lambda cell=cell: job(cell) for cell in _cells(bench)]
    alone = profiles.limits(bench.profile) or bench.backend != "pty"
    out: list[score.CaseRun] = []
    for cases, counts in [job() for job in jobs] if alone else side_by_side(jobs):
        out += cases
        bench.counts += counts
    return out


def _cells(bench) -> list[tuple[str, str, Callable[[ReplCase], bool]]]:
    """Each session of a run: its name, its condition and which cases it
    has. The idle cases take as long as two others, so they are two."""
    drawn = {c.test for c in (*window_cases({**surface(), "files": ""}), *screen_cases({**surface(), "files": ""}))}
    parts = {"idle": (("idle", lambda c: c.test not in drawn), ("idle-screen", lambda c: c.test in drawn))}
    return [(name, condition, has) for condition in bench.conditions
            for name, has in parts.get(condition, ((condition, lambda c: True),))]


def side_by_side(jobs: list[Callable]) -> list:
    """What each of ``jobs`` returns, each run in a fork of this process:
    a terminal is read and its screen parsed in Python, and one process
    doing that for several would stamp each one's output late."""
    fork = multiprocessing.get_context("fork")
    running = []
    for job in jobs:
        mine, theirs = fork.Pipe(duplex=False)

        def work(job=job, theirs=theirs) -> None:
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))      # so that it closes its js
            theirs.send(job())

        process = fork.Process(target=work)
        process.start()
        theirs.close()
        running.append((process, mine))
    try:
        out = [mine.recv() for _process, mine in running]
    except BaseException:
        for process, _mine in running:
            process.terminate()
        raise
    finally:
        for process, _mine in running:
            process.join()
    return out


def _model(bench, cell: Path) -> tuple[subprocess.Popen, dict]:
    """A scripted model of the cell's own, and where it answers and logs."""
    cell.mkdir(parents=True, exist_ok=True)
    log, events = cell / "model.jsonl", cell / "model-events.jsonl"
    pin = ["taskset", "-c", ",".join(map(str, profiles.bench_cores(bench.profile)))] if bench.profile.cores else []
    process = subprocess.Popen([*pin, sys.executable, "-m", "jsmark.model", "--log", str(log), "--events", str(events)],
                               stdout=subprocess.PIPE, text=True,
                               env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])})
    return process, {"model_port": int(process.stdout.readline()), "model_log": log, "events": events}


def _files(setup: dict, name: str) -> Path:
    """The run's files for one cell: js writes some, and the cells run side by side."""
    files = setup["root"] / f"files-{name}"
    if not files.exists():
        shutil.copytree(setup["files"], files, copy_function=os.link)
        (files / "script.jsrc").write_text("set EDITING_MODE emacs\nset SHELL_LIVE_LINES_MAX 6\n")
        (files / "patch-me.py").write_text("alpha = 1\n" * 3)
    return files


def _cell(bench, setup: dict, run_index: int, name: str, condition: str, has: Callable) -> list[score.CaseRun]:
    """The cases of ``condition`` that ``has`` picks, in one session of the REPL."""
    files = _files(setup, name)
    mine = [c for c in selected(bench, {**surface(), "files": str(files)}) if condition in c.conditions and has(c)]
    if not mine:
        return []
    cell = f"repl-{name}"
    bench.log.event("cell_start", cell=cell, conditions={"condition": condition, "profile": bench.profile.name})
    model, at = _model(bench, bench.run_dir / "cells" / f"{cell}-{run_index}")
    setup = {**setup, **at, "files": files}
    out: list[score.CaseRun] = []
    session = None
    try:
        for case, following in zip(mine, [*mine[1:], None], strict=True):
            if case.test in ("startup-view", "counting"):
                samples, wrong = (_startup if case.test == "startup-view" else _counted_only)(bench, setup, condition, f"{cell}-{run_index}", case)
            else:
                if session is None or not session.term.alive():
                    if session is not None:
                        session.close()
                    session = _session(bench, setup, condition, f"{cell}-{run_index}")
                    _start(session, condition)
                started = time.monotonic_ns()
                samples, wrong = _samples(session, case)
                # the many windows are opened once for the cases that need them
                if (case.test.startswith("window-") or case.test == "many-windows") and session.term.alive() and (
                        following is None or following.test != "many-windows"):
                    _one_window(session)
                if condition == "hammered" and session.term.alive():
                    if case.name in ENDS_HAMMER:
                        _hammer(session)
                    elif not hammer_running(session, started):
                        wrong = wrong or "the hammer stopped: no worker request reached the model during the case"
                        _hammer(session)
            wrong = results.anonymous(wrong)
            out.append(score.CaseRun(case.id, f"repl.{case.test}", samples, wrong, condition))
            bench.log.event("result", cell=cell, action=case.id, run=run_index, n=len(samples),
                            time_ms=score.case_time(samples) if samples else None, wrong=wrong)
    finally:
        if session is not None:
            session.close()
        model.terminate()
        model.wait()
    bench.log.event("cell_end", cell=cell)
    return out


def _samples(session: Session, case: ReplCase) -> tuple[list[float], str]:
    samples: list[float] = []
    session.term.mark(case.id)
    started = time.monotonic()
    for _ in range(min(case.samples, case_mod.COUNTED_SAMPLES) if session.bench.counting else case.samples):
        if samples and time.monotonic() - started > CASE_LONG_S:
            break
        try:
            session.no_turn_on_screen()
            session.timed.clear()
            session.term.costs.clear()
            got = case.run(session)
            if session.bench.counting and got:
                session.bench.counts.append(session.cost(case.id, got))
        except WrongResult as exc:
            if session.term.alive():
                recover(session)
            return samples, str(exc)[:300]
        except Exception as exc:  # noqa: BLE001 - a case that raises is wrong, named
            if session.term.alive():
                recover(session)
            return samples, f"raised {type(exc).__name__}: {exc}"[:300]
        finally:
            if case.test == "window-open-and-close":
                session.windows_known = False      # how many windows it left is not tracked
            if case.reset is not None and session.term.alive():
                try:
                    case.reset(session)
                except Exception:  # noqa: BLE001
                    pass
        if got is None or got == []:
            wrong = "the screen never showed the effect: " + session.screen.text()[-200:].replace("\n", " | ")
            if session.term.alive():
                recover(session)
            return samples, wrong
        samples.extend(got if isinstance(got, list) else [got])
        if not session.term.alive() and case.run is not _quit:
            return samples, "js exited"
    return samples, ""


def listing(bench) -> dict:
    sf = surface()
    sf["files"] = "/S/files"
    cases = all_cases(sf)
    return {"surface": {k: v for k, v in sf.items() if k != "files"},
            "cases": [{"id": c.id, "test": f"repl.{c.test}", "covers": c.covers, "conditions": list(c.conditions)}
                      for c in cases],
            "tests": list(TESTS), "unmeasured": UNMEASURED, "not_offered": not_offered(sf)}


def gaps(found: dict) -> list[str]:
    covers = [c["covers"] for c in found["cases"]]
    have = lambda kind, name: any(name in c.get(kind, []) for c in covers)  # noqa: E731
    sf = found["surface"]
    out = []
    for action in sf["actions"]:
        if not have("action", action["name"]):
            out.append(f"key action {action['name']}: no case")
    for verb in sf["commands"]:
        if not have("command", verb):
            out.append(f"command /{verb}: no case")
        if not have("help_command", verb):
            out.append(f"/help {verb}: no case")
    for op in sf["window_ops"]:
        if not have("op", op):
            out.append(f"/window {op}: no case")
    for key in sf["settings"]:
        if not have("help_setting", key):
            out.append(f"/help set {key}: no case")
    for key in sf["fset"]:
        if not have("help_fset", key):
            out.append(f"/help fset {key}: no case")
    for verb in sf["completions"]:
        if not have("completion", verb):
            out.append(f"Tab after /{verb}: no case")
    tests = {c["test"] for c in found["cases"]}
    for test in found["tests"]:
        if f"repl.{test}" not in tests and test not in found["unmeasured"] and not (
                test == "demo" and "demo" not in sf["commands"]):
            out.append(f"test repl.{test}: no case")
    return out
