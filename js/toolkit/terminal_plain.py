"""js-term in Python, for a js without that binary: its requests and answers
(`rust/term/README.md`), started in its place by `js.toolkit.terminal`. pyte is
the screen. It has no mouse, no kitty keyboard, no recording and no picture."""

from __future__ import annotations

import codecs
import contextlib
import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from itertools import groupby
from pathlib import Path
from typing import Any

import pyte

from .. import capped_process, tool_binaries

# What pyte would misread or print: private sequences it knows no private form
# of, SGR with colons, and strings to the terminal; and one not all here yet.
_ODD = re.compile(r"\x1b\[(?![\d;]*[@-~]|\?[\d;]*[hlJK])([?<=>]?)([\d;:]*)([ -/]*[@-~])"
                  r"|\x1b\](1[01]);\?(?:\x07|\x1b\\)|\x1b[PX^_][^\x1b]*\x1b\\")
_PART = re.compile(r"\x1b(?:\[[ -?]*|[]PX^_][^\x07\x1b]*\x1b?|[()#%])?\Z")
_ALT = {47, 1047, 1049}
_NAMED = {"app-cursor": 1, "paste": 2004, "focus": 1004, "sync": 2026}
_QUIET_S = 0.15
_INPUT = re.compile(r"poll_schedule_timeout|do_select|core_sys_select|do_pselect|do_sys_poll|do_poll|do_epoll_wait"
                    r"|ep_poll|wait_woken|n_tty_read|tty_read|0?")    # 0 and nothing: a kernel that does not tell

_KEYS = {"enter": 13, "return": 13, "tab": 9, "esc": 27, "escape": 27, "backspace": 127, "bs": 127, "space": 32,
         "up": "A", "down": "B", "right": "C", "left": "D", "home": "H", "end": "F",
         "f1": "P", "f2": "Q", "f3": "R", "f4": "S",
         "insert": "2~", "ins": "2~", "delete": "3~", "del": "3~", "pgup": "5~", "pageup": "5~", "pgdn": "6~",
         "pagedown": "6~",
         **{f"f{n}": f"{code}~" for n, code in enumerate((15, *range(17, 22), 23, 24, 25, 26, 28, 29, *range(31, 35)), 5)}}
_MODS = {"shift": 1, "s": 1, "alt": 2, "meta": 2, "m": 2, "ctrl": 4, "control": 4, "c": 4}
_CTRL = dict(zip("0123456789 /?~\x7f\\]^_", "01\0\x1b\x1c\x1d\x1e\x1f\x7f9\0\x1f\x7f\x1e\b\x1c\x1d\x1e\x1f", strict=True))


class _Refused(Exception):
    pass


def _key(spec: str, app_cursor: bool = False) -> str:
    """What a terminal sends for a chord like `ctrl-r`, `shift-tab` or `f5`."""
    *before, name = re.split(r"[-+](?=.)", spec)
    mods = 0
    for word in before:
        if word.lower() not in _MODS:
            raise _Refused(f"unknown modifier {word!r} in key {spec!r}")
        mods |= _MODS[word.lower()]
    key = _KEYS.get(name.lower()) if len(name) > 1 else ord(name) if name else None
    if key is None:
        raise _Refused(f"unknown key {name!r} in {spec!r}; use a name (enter, tab, esc, backspace, delete, insert, home, "
                       "end, pgup, pgdn, up, down, left, right, space, f1-f20) or one character, and send words with `text`")
    if isinstance(key, str):
        if mods and key == "R":
            key = "13~"    # as a cursor's place is reported ends in R too
        if key[-1] == "~":
            return f"\x1b[{key[:-1]}{f';{mods + 1}' if mods else ''}~"
        return f"\x1b[1;{mods + 1}{key}" if mods else f"\x1b{'O' if app_cursor or key in 'PQRS' else '['}{key}"
    if key in (9, 13, 27) and mods & 5:
        return "\x1b[Z" if (key, mods) == (9, 1) else f"\x1b[27;{mods + 1};{key}~"
    alt, char = "\x1b" if mods & 2 else "", chr(key)
    if not mods & 4:
        return alt + (char.upper() if mods & 1 else char)
    char = char.lower()
    if char in "im[" or char not in _CTRL and not "a" <= char <= "z":
        shift = mods & 1 and char in "',-.;=`im["    # the others are typed with it
        return f"\x1b[{ord(char)};{(mods & 6) + shift + 1}u"    # the plain byte is another key's
    return alt + _CTRL.get(char, chr(ord(char) & 31))


class _Screen(pyte.Screen):
    """pyte's screen with the alternate screen, and the rows that went off its top."""

    def __init__(self, cols: int, rows: int, answer: Callable[[str], None]) -> None:
        self.past: deque[str] = deque(maxlen=10_000)
        self.main: Any = None
        self.write_process_input = answer
        super().__init__(cols, rows)

    def index(self) -> None:
        top, bottom = self.margins or (0, self.lines - 1)
        if top == 0 and self.cursor.y == bottom and self.main is None:
            self.past.append(self.row(0))
        super().index()

    def set_mode(self, *modes: int, **kind: Any) -> None:
        if kind.get("private") and not _ALT.isdisjoint(modes) and self.main is None:
            self.save_cursor()
            self.main, self.buffer = self.buffer, type(self.buffer)(self.buffer.default_factory)
        super().set_mode(*modes, **kind)

    def reset_mode(self, *modes: int, **kind: Any) -> None:
        if kind.get("private") and not _ALT.isdisjoint(modes) and self.main is not None:
            self.main, self.buffer = None, self.main
            self.restore_cursor()
        super().reset_mode(*modes, **kind)

    def on(self, mode: int) -> bool:
        return mode << 5 in self.mode    # as pyte keeps a private one

    def row(self, y: int) -> str:
        return "".join([self.buffer[y][x].data for x in range(self.columns)]).rstrip()

    def rows(self) -> list[str]:
        return [self.row(y) for y in range(self.lines)]


def _stat(path: str) -> list[str]:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
    except OSError:
        return []


class _Session:
    def __init__(self, given: dict[str, Any]) -> None:
        self.name = given.get("name") or "main"
        cols, rows = max(10, given.get("cols") or 80), max(3, given.get("rows") or 24)
        env = {**(given.get("env") or os.environ), "TERM": "xterm-256color", "COLORTERM": "truecolor",
               "COLUMNS": str(cols), "LINES": str(rows), **given.get("set_env", {})}
        self.tty, inside = pty.openpty()
        self.size(cols, rows)
        try:
            self.child = subprocess.Popen(
                given["argv"], cwd=given["cwd"], env={name: env[name] for name in env.keys() - {"TMUX", "NVIM", "TERM_PROGRAM"}},
                stdin=inside, stdout=inside, stderr=inside, start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        finally:
            os.close(inside)
        os.set_blocking(self.tty, False)
        self.screen, self.lock = _Screen(cols, rows, lambda text: self.write(text, 1)), threading.Lock()
        self.stream, self.part, self.seen = pyte.Stream(self.screen), "", []
        self.began = self.last = time.monotonic()
        self.hung_up, self.got = False, 0
        threading.Thread(target=self.drain, daemon=True).start()

    def size(self, cols: int, rows: int) -> None:
        fcntl.ioctl(self.tty, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, cols * 10, rows * 20))

    def write(self, text: str, wait_s: float = 10) -> None:
        left, until = text.encode(), time.monotonic() + wait_s
        while left and not self.hung_up:
            try:
                left = left[os.write(self.tty, left):]
            except BlockingIOError:
                if time.monotonic() > until:
                    raise _Refused("input was not written within the time limit (is the program reading?)") from None
                select.select([], [self.tty], [], 0.05)
            except OSError:
                return

    def drain(self) -> None:
        decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        while not self.hung_up:
            select.select([self.tty], [], [])
            try:
                data = os.read(self.tty, 1 << 16)
            except OSError:
                data = b""
            with self.lock:
                self.feed(decode(data, not data))
                self.last, self.got, self.hung_up = time.monotonic(), self.got + 1, not data

    def feed(self, text: str) -> None:
        text, at = self.part + text, 0
        whole = found.start() if (found := _PART.search(text)) else len(text)
        self.part = text[whole:]
        for odd in _ODD.finditer(text, 0, whole):
            self.stream.feed(text[at:odd.start()])
            at = odd.end()
            mark, args, end, colour = odd.groups()
            if colour:
                self.write(f"\x1b]{colour};rgb:{'dddd/dddd/dddd' if colour == '10' else '1010/1010/1414'}\x1b\\", 1)
            elif mark == ">" and end in "cq":
                self.write("\x1b[>1;10;0c" if end == "c" else "\x1bP>|js-term (pyte)\x1b\\", 1)
            elif mark == "?" and end == "$p" and args.isdecimal():
                known = 2 * (int(args) in {7, 25, *_ALT, *_NAMED.values()})
                self.write(f"\x1b[?{args};{1 if self.screen.on(int(args)) else known}$y", 1)
        self.stream.feed(text[at:whole])

    def ended(self) -> str | None:
        code = self.child.poll()
        return None if code is None else f"exit {code}" if code >= 0 else f"killed by {signal.Signals(-code).name}"

    def group(self) -> int | None:
        try:
            group = os.tcgetpgrp(self.tty)
        except OSError:
            return None
        return group if group > 1 and group != os.getpgrp() else None

    def foreground(self) -> tuple[str, int, str, int] | None:
        """The program in the foreground: its name, its pid, what it does, and
        the CPU time its process group has used."""
        group, members = self.group(), []
        for pid in [self.child.pid, *(pid for pid, _ in capped_process.descendants(self.child.pid))]:
            stat = _stat(f"/proc/{pid}/stat")
            if stat and stat[0] != "Z" and int(stat[2]) == group:
                members.append((int(stat[19]), pid, int(stat[11]) + int(stat[12])))
        if not members:
            return None
        pid, does = max(members)[1], "sleeping"
        for task in [task for member in members for task in Path(f"/proc/{member[1]}/task").glob("*")]:
            state = (_stat(f"{task}/stat") or "Z")[0]
            if state in "RD":
                does = "busy"
                break
            waits = " ".join(_stat(f"{task}/wchan")).partition(".")[0]
            if state != "Z" and _INPUT.fullmatch(waits):
                does = "waiting for input"
        name = " ".join(_stat(f"/proc/{pid}/comm"))
        return name, pid, does, sum(member[2] for member in members)

    def wait(self, until: dict[str, Any] | None, timeout_ms: int | None) -> str:
        """Wait for ``until``, None for the program to settle; why it is over."""
        until, begun, used, seen, met_at = until or {}, time.monotonic(), None, -1, None
        limit, gone = min(10_000 if timeout_ms is None else timeout_ms, 600_000) / 1000, bool(until.get("gone"))
        pattern = re.compile(until.get("regex") or re.escape(until.get("text") or ""))
        what = ("exit" if until.get("exit") else f"foreground {until['foreground']}" if until.get("foreground")
                else f"{pattern.pattern!r} {'gone' if gone else 'on screen'}" if pattern.pattern
                else f"quiet {until['quiet_ms']}ms" if "quiet_ms" in until else "settle")
        while True:
            now, ended, program = time.monotonic(), self.ended(), None
            quiet = now - max(self.last, begun)
            still = quiet >= _QUIET_S and not self.screen.on(2026)
            if pattern.pattern:
                if seen != self.got:
                    seen = self.got
                    with self.lock:
                        met = bool(pattern.search("\n".join(self.screen.rows()))) != gone
                    met_at = (met_at or now) if met else None
                if met_at and (still or now - met_at > 0.3):
                    return f"{what} after {now - begun:.1f}s"
            elif until.get("quiet_ms") is not None and quiet * 1000 >= until["quiet_ms"]:
                return f"quiet for {quiet * 1000:.0f}ms"
            elif still and not ended:
                program = self.foreground()
                if program and until.get("foreground") == program[0]:
                    return f"{program[0]} {program[2]}"
                if program and what == "settle" and program[2] == "waiting for input" and used == program[3]:
                    return f"{program[0]} {program[2]}"
                used = program and program[3]
            if ended and still and "quiet_ms" not in until and not met_at:
                return ended if what in ("exit", "settle") else f"{ended} before {what}"
            if now - begun >= limit:
                program = program or self.foreground()
                return f"timed out after {now - begun:.1f}s waiting for {what}" + (f": {program[0]} {program[2]}" if program else "")
            time.sleep(0.02)

    def view(self, mode: str, reason: str = "") -> str:
        screen, ended, program = self.screen, self.ended(), self.foreground()
        with self.lock:
            rows, at = screen.rows(), f"{screen.cursor.y + 1},{min(screen.cursor.x, screen.columns - 1) + 1}"
            modes = " ".join([*["alt-screen"] * (screen.main is not None),
                              *(name for name, number in _NAMED.items() if screen.on(number))])
            marked = self.marked() if mode != "none" else []
        before, self.seen = self.seen, rows
        status = [f"[{self.name}] {ended or (f'fg {program[0]} (pid {program[1]})' if program else '')}".rstrip(),
                  f"{screen.columns}x{screen.lines}", f"cursor {'hidden at ' if screen.cursor.hidden else ''}{at}", modes,
                  f"title {json.dumps(screen.title, ensure_ascii=False)}" if screen.title else "",
                  (reason or (program[2] if program else "")) if reason != ended else ""]
        out, wanted = [" · ".join(filter(None, status))], range(len(rows))
        if mode == "none":
            return out[0]
        changed = [y for y in wanted if len(before) != len(rows) or rows[y] != before[y]]
        if mode == "diff" and len(changed) * 2 <= len(rows):
            out.append(f"changed {len(changed)} of {len(rows)} rows:" if changed else "(screen text unchanged)")
            wanted = changed
        for blank, some in groupby(wanted, key=lambda y: not rows[y]):
            some = list(some)
            if blank and len(some) == some[-1] - some[0] + 1 > 1:
                out.append(f"{some[0] + 1:>{len(str(len(rows)))}}│ (rows {some[0] + 1}-{some[-1] + 1} blank)")
            else:
                out += [f"{y + 1:>{len(str(len(rows)))}}│{rows[y]}" for y in some]
        return "\n".join([*out, *marked]) + "\n"

    def marked(self) -> list[str]:
        """What plain rows do not show: text on another background, such as a
        menu's chosen item, and coloured or bold text by its style."""
        def ground(y: int, x: int) -> tuple[bool, str] | None:
            cell = self.screen.buffer[y][x] if 0 <= y < self.screen.lines else None
            return cell and (cell.reverse, cell.fg if cell.reverse else cell.bg.replace("black", "default"))

        lights: list[str] = []
        styles: dict[str, list[str]] = {}
        for y in range(self.screen.lines):
            row, x = self.screen.buffer[y], 0
            for look, some in groupby(range(self.screen.columns), key=lambda x: row[x][1:]):
                x, width = x + (count := len(list(some))), count
                text = "".join([row[at].data for at in range(x - width, x)]).strip()
                fg, bg, bold, *_, reverse, _blink = look
                named = {"reverse": reverse, "bold": bold, f"fg={fg}": fg != "default", f"bg={bg}": bg != "default"}
                style = " ".join(name for name, on in named.items() if on).replace("=brown", "=yellow")
                if text and ground(y, x - 1) not in (ground(y - 1, x - 1), ground(y + 1, x - 1), (False, "default")):
                    lights.append(f"  r{y + 1} c{x - width + 1}-{x} {style} {json.dumps(text, ensure_ascii=False)}")
                elif text and style and text[:40] not in styles.setdefault(style, []):
                    styles[style].append(text[:40])
        said = [f"{style} {' '.join(json.dumps(text, ensure_ascii=False) for text in texts[:4])}" for style, texts in styles.items()]
        return [*["highlights:"] * bool(lights), *lights[:30], *[f"styles: {' · '.join(said[:8])}"] * bool(said)]

    def do(self, steps: list[dict[str, Any]]) -> None:
        for number, step in enumerate(steps, 1):
            if len(step) != 1 or not step.keys() <= {"text", "key", "keys", "paste", "click", "scroll", "resize", "signal", "pause_ms"}:
                raise _Refused(f"action {number}: give exactly one of text, key, keys, paste, click, scroll, resize, signal, pause_ms")
            for spec in [step["key"]] if "key" in step else step.get("keys", []):
                _key(spec)
            if "signal" in step:
                _signal(step["signal"])
            if step.keys() & {"click", "scroll"}:
                raise _Refused(f"action {number}: no mouse here: {tool_binaries.not_built('js-term')}")
        for step in steps:
            [(kind, value)] = step.items()
            if kind == "text":
                self.write(value.replace("\r\n", "\r").replace("\n", "\r"))
            elif kind in ("key", "keys"):
                for spec in [value] if kind == "key" else value:
                    self.write(sent := _key(spec, self.screen.on(1)))
                    time.sleep(0.12 if sent == "\x1b" else 0.008)    # else it is the start of an Alt key
            elif kind == "paste":
                self.write(f"\x1b[200~{value.replace(chr(27), ' ')}\x1b[201~" if self.screen.on(2004) else value.replace("\n", "\r"))
            elif kind == "resize":
                with self.lock:
                    self.screen.resize(value["rows"], value["cols"])
                self.size(value["cols"], value["rows"])
            elif kind == "signal":
                os.killpg(self.group() or self.child.pid, _signal(value))
            else:
                time.sleep(min(value, 60_000) / 1000)
            time.sleep(0.008)    # a key that follows is a key of its own

    def past(self, lines: int | None, search: str | None) -> str:
        with self.lock:
            kept = [line for line in "\n".join([*self.screen.past, *self.screen.rows()]).rstrip().split("\n")
                    if not search or re.search(search, line)]
        shown = kept[-(lines or 200):]
        more = f", showing the last {len(shown)}" if len(shown) < len(kept) else ""
        return "\n".join([f"[{self.name}] {len(kept)} lines{more}", *shown]) + "\n"

    def stop(self, name: str = "HUP") -> str:
        how, group = self.ended() or f"stopped with SIG{name}", self.group()
        for leader in {self.child.pid, group or self.child.pid}:
            with contextlib.suppress(OSError):
                os.killpg(leader, _signal(name))
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.child.wait(0.3)
        capped_process.kill_pids(capped_process.session_members(self.child.pid))
        self.child.wait()
        return f"[{self.name}] {how}"


def _signal(name: str) -> signal.Signals:
    try:
        return signal.Signals[f"SIG{name.strip().upper().removeprefix('SIG')}"]
    except KeyError:
        raise _Refused(f"unknown signal {name!r}") from None


def _answer(session: _Session, kind: str, given: dict[str, Any]) -> str:
    if kind == "do":
        if session.hung_up and (ended := session.ended()):
            raise _Refused(f"session {session.name} has ended ({ended}); input goes nowhere")
        refused = None
        try:
            session.do(given["actions"])
        except _Refused as exc:
            refused = exc
        shown = session.view(given.get("view") or "diff", session.wait(given.get("until"), given.get("timeout_ms")))
        if refused:
            raise _Refused(f"input error: {refused}\n{shown}")
        return shown
    if kind == "wait":
        return session.view(given.get("view") or "diff", session.wait(given.get("until"), given.get("timeout_ms")))
    if kind == "view":
        if given.get("mode") == "scrollback":
            return session.past(given.get("lines"), given.get("search"))
        return session.view(given.get("mode") or "full")
    if kind == "status":
        program = session.foreground()
        return session.ended() or (f"fg {program[0]} {program[2]}" if program else "running")
    if kind == "screenshot":
        raise tool_binaries.not_built("js-term")
    raise _Refused(f"bad request: {kind}")


def serve(requests: Iterable[str]) -> None:
    session: _Session | None = None
    for line in requests:
        [(kind, given)] = json.loads(line).items()
        reply: dict[str, Any] = {"ok": True}
        try:
            if kind == "start":
                session = _Session(given)
                reply["pid"] = session.child.pid
                shown = session.view("full", session.wait(given.get("until"), given.get("timeout_ms")))
                reply["text"] = f"{shown}no recording: {tool_binaries.not_built('js-term')}\n"
            elif session is None:
                raise _Refused("no session yet: the first request is start")
            else:
                reply["text"] = session.stop(given.get("signal") or "HUP") if kind == "stop" else _answer(session, kind, given)
        except (_Refused, OSError, ValueError, re.error, tool_binaries.NotBuilt) as exc:
            reply |= {"ok": False, "text": str(exc)}
        print(json.dumps(reply | {"exit": session and session.ended()}), flush=True)
        if kind == "stop":
            return
    if session is not None:
        session.stop()


if __name__ == "__main__":
    serve(sys.stdin)
