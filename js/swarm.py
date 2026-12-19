"""The swarm bus: one inbox per agent, a message is a file, the room log is the blackboard.

  python -m js.swarm run SPEC.json                   # every agent in the spec, over SWARM_PROCESSES runners (js.swarm_run)
  python -m js.swarm send ROOT FROM TO "text"       # from the runner or the operator; TO is a name or *
  python -m js.swarm send ROOT steer kivu --kind stop   # end an agent after its current turn
  python -m js.swarm send ROOT steer kivu --kind cancel # end its current turn now
  python -m js.swarm send ROOT steer kivu "go on" --kind restart  # run an ended agent again
  python -m js.swarm members ROOT                    # who is on the bus, asleep or working, what each holds
  python -m js.swarm quiet ROOT                      # exit 0 when every agent is asleep with an empty inbox
  python -m js.swarm cells ROOT                      # the work board
  python -m js.swarm post ROOT steer "title" "body"  # the operator puts work on the board

ROOT/log.jsonl         every message ever sent, one JSON object per line, seq-numbered
ROOT/claims.json       what is claimed, by whom, until when (a task: since when)
ROOT/cells.json        the work board: tasks posted, taken and finished
ROOT/<name>/inbox/     one file per message not yet delivered to <name>
ROOT/<name>/subs       the kinds <name> subscribed to, one per line
ROOT/<name>/asleep     present while <name> waits on its inbox
ROOT/<name>/spawned    present when another agent's `recruit` started <name>
ROOT/hold              seconds an asleep agent lets messages that are not addressed to it pile up before it wakes
ROOT/<name>/ping       the stamp of the last rollcall
ROOT/<name>/pong       <name>'s answer to it: the stamp, pid, asleep or working, when it last stepped
ROOT/<name>/stderr     what <name> wrote to stderr while js.swarm_run ran it

An agent on the bus never spends a model call waiting:

- while a turn runs, its inbox is drained at every tool boundary and the messages
  ride in as a user message (``runtime.run_turn_async``'s ``steer``);
- when the model stops calling tools, the agent sleeps on the inbox and wakes
  into a new turn with whatever landed. The sleep is a harness-side poll every
  ``POLL_S`` seconds; the model is not called. A burst that lands within
  ``COALESCE_S`` of the first message is one wake. On a bus with a hold, a
  message addressed to the agent by name still wakes it at once; broadcasts
  and subscribed kinds wait in the inbox for the hold and wake it once.

A message of kind ``stop`` ends the agent after the turn it lands in. ``retire``
is the agent ending itself: it posts a handoff and leaves the bus. A message
sent to a name that has not joined yet waits in that name's inbox.

``cancel`` and ``restart`` (``RUNNER_KINDS``) are for the runner: the agent's
own inbox reads leave them, and `js.swarm_run` takes them. ``cancel`` ends the
agent's current turn at once; ``restart`` runs an agent that has ended again
from its spec, on its session, the body as its first message.

A rollcall is a ping file in every member's directory. The agent's process
answers it from a thread of its own; the model is not called and nothing lands
in an inbox or the log. A member whose process is gone stays silent.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import weakref
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import messages as msgs

POLL_S = 0.25
COALESCE_S = 0.3
PULSE_S = 1.0
ROLLCALL_WAIT_S = 3.0
CLAIM_TTL_S = 600.0
STOP = "stop"
TICK = "tick"
RETIRE = "retire"
RESTART = "restart"
CANCEL = "cancel"
# Kinds the runner acts on; the agent's own inbox reads leave them for it.
RUNNER_KINDS = frozenset({RESTART, CANCEL})
TASK = "task"
DONE = "done"
CLOCK = "clock"
BROADCAST = "*"
# The file in a bus's ROOT naming the text log its messages are echoed to.
ECHO_FILE = ".echo"
_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def check_name(name: str) -> str:
    if name in {".", ".."} or not _NAME.fullmatch(name or ""):
        raise ValueError(msgs.SWARM_SWARM_NAME_MUST_BE_ONE_WORD_OF.format(name=name))
    return name


def check_kind(kind: str) -> str:
    kind = (kind or "").strip() or "say"
    if not _NAME.fullmatch(kind):
        raise ValueError(msgs.SWARM_A_MESSAGE_KIND_IS_ONE_WORD_OF.format(kind=kind))
    return kind


@dataclass(frozen=True)
class Msg:
    seq: int
    ts: float
    sender: str
    to: str
    kind: str
    body: str
    # Dropped in the recipients' inboxes; False for a line logged for the
    # board alone (`Room.send`'s ``deliver``).
    delivered: bool = True

    def dumps(self) -> str:
        d = {"seq": self.seq, "ts": self.ts, "from": self.sender, "to": self.to, "kind": self.kind,
             "body": self.body}
        if not self.delivered:
            d["delivered"] = False
        return json.dumps(d, ensure_ascii=False)

    @classmethod
    def loads(cls, text: str) -> Msg:
        d = json.loads(text)
        return cls(int(d["seq"]), float(d["ts"]), str(d["from"]), str(d["to"]),
                   str(d.get("kind") or "say"), str(d.get("body") or ""), d.get("delivered") is not False)


@dataclass(frozen=True)
class Cell:
    """One piece of work on the board. `taken` is a live claim on `task:<id>`,
    which has no timer: it lasts until the holder finishes or releases the
    task, or the holder's run ends (`Room.release_all`)."""

    id: int
    title: str
    body: str
    by: str
    ts: float
    status: str = "open"      # open | taken | done
    holder: str = ""
    result: str = ""

    @property
    def key(self) -> str:
        return f"task:{self.id}"

    def as_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "body": self.body, "by": self.by, "ts": self.ts,
                "status": self.status, "holder": self.holder, "result": self.result}

    @classmethod
    def from_dict(cls, d: dict) -> Cell:
        return cls(int(d["id"]), str(d.get("title") or ""), str(d.get("body") or ""), str(d.get("by") or ""),
                   float(d.get("ts") or 0), str(d.get("status") or "open"), str(d.get("holder") or ""),
                   str(d.get("result") or ""))


class Room:
    """A bus root. Any process may send; an agent joins to get an inbox."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self.log = self.root / "log.jsonl"

    def join(self, name: str) -> Inbox:
        inbox = Inbox(self, check_name(name))
        inbox.path.mkdir(parents=True, exist_ok=True)
        return inbox

    def leave(self, name: str) -> None:
        """Drop <name> from the bus: its inbox, subscriptions and sleep marker. Its claims expire."""
        home = self.root / name
        shutil.rmtree(home / "inbox", ignore_errors=True)
        for marker in ("subs", "asleep", "ping", "pong"):
            (home / marker).unlink(missing_ok=True)

    def members(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if (p / "inbox").is_dir())

    def asleep(self, name: str) -> bool:
        return (self.root / name / "asleep").is_file()

    def quiet(self) -> bool:
        """True when every member is asleep with nothing waiting: the swarm has nothing to do."""
        members = self.members()
        return bool(members) and all(self.asleep(m) and not Inbox(self, m).pending() for m in members)

    # hold: how long an asleep agent lets messages not addressed to it pile up, so a run of them is one wake

    def hold_s(self) -> float:
        try:
            return max(0.0, float((self.root / "hold").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return 0.0

    def set_hold(self, seconds: float) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _replace_text(self.root / "hold", repr(max(0.0, float(seconds))))

    # rollcall: a ping file per member, answered by the member's process, never by its model

    def ping(self) -> float:
        """Call the roll: stamp every member's ping file. Returns the stamp."""
        stamp = time.time()
        for name in self.members():
            _replace_text(self.root / name / "ping", repr(stamp))
        return stamp

    def pinged(self, name: str) -> float | None:
        try:
            return float((self.root / name / "ping").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def pong(self, name: str) -> dict | None:
        """<name>'s last answer: ping (the stamp it answers), ts, pid, state, step."""
        try:
            answer = json.loads((self.root / name / "pong").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return answer if isinstance(answer, dict) else None

    def answered(self, name: str, stamp: float) -> dict | None:
        """<name>'s answer to the rollcall stamped `stamp`, or None while it has not answered."""
        answer = self.pong(name)
        return answer if answer is not None and answer.get("ping") == stamp else None

    def silent_since(self, name: str) -> float | None:
        """The stamp of a rollcall <name> has left unanswered past the wait, or None."""
        stamp = self.pinged(name)
        if stamp is None or time.time() - stamp < ROLLCALL_WAIT_S or self.answered(name, stamp):
            return None
        return stamp

    def rollcall(self, wait: float = ROLLCALL_WAIT_S) -> dict[str, dict | None]:
        """Ping every member and wait up to `wait` seconds: each member's answer, None for one that stayed silent."""
        stamp = self.ping()
        names = self.members()
        deadline = time.monotonic() + wait
        while True:
            answers = {name: self.answered(name, stamp) for name in names}
            if all(answers.values()) or time.monotonic() >= deadline:
                return answers
            time.sleep(POLL_S)

    @contextlib.contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    # messages

    def send(self, sender: str, to: str, body: str, kind: str = "say", *, deliver: bool = True) -> Msg:
        """Log the message and drop it in each recipient's inbox. ``deliver``
        off only logs it: a line for the board that nobody is handed."""
        check_name(sender)
        if to != BROADCAST:
            check_name(to)
        kind = check_kind(kind)
        with self._locked():
            msg = Msg(self._next_seq(), time.time(), sender, to, kind, body, deliver)
            with open(self.log, "a", encoding="utf-8") as f:
                f.write(msg.dumps() + "\n")
            self._echo(msg)
            if deliver:
                members = [m for m in self.members() if m != sender]
                named = members if to == BROADCAST else [to]
                subscribed = [m for m in members if kind in self.subs_of(m)]
                for name in dict.fromkeys(named + subscribed):
                    self._drop(name, msg)
        return msg

    # echo: every message also goes, as text, to the file ROOT/.echo names (the
    # home's board log, which `js board` follows), tagged with the bus's name

    def set_echo(self, path: str | os.PathLike[str]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _replace_text(self.root / ECHO_FILE, str(path))

    def _echo(self, msg: Msg) -> None:
        try:
            target = (self.root / ECHO_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            return
        if not target:
            return
        with contextlib.suppress(OSError):
            with open(target, "a", encoding="utf-8") as f:
                f.write(echo_line(self.root.name, msg))

    def _next_seq(self) -> int:
        """Under the lock. The counter file is the fast path; the log is the truth."""
        counter = self.root / ".seq"
        try:
            seq = int(counter.read_text()) + 1
        except (OSError, ValueError):
            seq = 1
            if self.log.is_file():
                with open(self.log, encoding="utf-8", errors="replace") as f:
                    seq = sum(1 for _ in f) + 1
        counter.write_text(str(seq))
        return seq

    def _drop(self, name: str, msg: Msg) -> None:
        inbox = self.root / name / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        tmp = inbox / f".{msg.seq:08d}.tmp"
        tmp.write_text(msg.dumps(), encoding="utf-8")
        os.replace(tmp, inbox / f"{msg.seq:08d}.json")

    # subscriptions: a message of a subscribed kind reaches the subscriber whoever it was sent to

    def subs_of(self, name: str) -> set[str]:
        try:
            return set((self.root / name / "subs").read_text(encoding="utf-8").split())
        except OSError:
            return set()

    def subscribe(self, name: str, kind: str, on: bool = True) -> set[str]:
        check_name(name)
        kind = check_kind(kind)
        with self._locked():
            kinds = self.subs_of(name)
            (kinds.add if on else kinds.discard)(kind)
            path = self.root / name / "subs"
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(".subs.tmp")
            tmp.write_text("".join(k + "\n" for k in sorted(kinds)), encoding="utf-8")
            os.replace(tmp, path)
        return kinds

    # claims: one holder per key, for a while

    def claim(self, key: str, who: str, ttl: float = CLAIM_TTL_S) -> tuple[bool, str, float]:
        """Take `key` for `who` for `ttl` seconds, or renew it. Returns (yours, holder, expires)."""
        check_name(who)
        with self._locked():
            return self._claim_locked(key, who, ttl)

    def _claim_locked(self, key: str, who: str, ttl: float | None) -> tuple[bool, str, float | None]:
        """``ttl`` None is a claim with no timer, held since it was first taken."""
        now = time.time()
        expires = None if ttl is None else expiry(ttl, now, minimum=1.0)
        claims = self._claims()
        held = claims.get(key)
        if held is not None and held["holder"] != who:
            return False, held["holder"], held.get("expires")
        claims[key] = {"holder": who, "expires": expires}
        if ttl is None:
            claims[key]["since"] = (held or {}).get("since") or now
        self._write_claims(claims)
        return True, who, expires

    def release(self, key: str, who: str) -> bool:
        with self._locked():
            claims = self._claims()
            if claims.get(key, {}).get("holder") != who:
                return False
            del claims[key]
            self._write_claims(claims)
            return True

    def release_all(self, who: str) -> list[str]:
        """Release every claim `who` holds, the tasks it took included. Returns the keys."""
        with self._locked():
            claims = self._claims()
            mine = [k for k, c in claims.items() if c["holder"] == who]
            if mine:
                self._write_claims({k: c for k, c in claims.items() if k not in mine})
            return mine

    def claims(self) -> dict[str, dict]:
        """Live claims: key -> {holder, expires}; a task's has expires None and since."""
        with self._locked():
            return self._claims()

    def _claims(self) -> dict[str, dict]:
        try:
            raw = json.loads((self.root / "claims.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        now = time.time()
        return {k: v for k, v in raw.items()
                if isinstance(v, dict) and (v.get("expires") is None or float(v["expires"]) > now)}

    def _write_claims(self, claims: dict[str, dict]) -> None:
        tmp = self.root / ".claims.tmp"
        tmp.write_text(json.dumps(claims, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.root / "claims.json")

    # the work board: cells posted, taken, finished

    def post_cell(self, by: str, title: str, body: str = "") -> Cell:
        """Put work on the board and tell everyone with a `task` message."""
        check_name(by)
        with self._locked():
            cells = self._cells()
            cell = Cell(max((c.id for c in cells), default=0) + 1, title.strip(), body, by, time.time())
            self._write_cells([*cells, cell])
        self.send(by, BROADCAST, f'task #{cell.id}: {cell.title}' + (f'\n{body}' if body.strip() else ""), TASK)
        return cell

    def take_cell(self, cell_id: int, who: str) -> tuple[bool, str, float | None]:
        """Take cell `cell_id` for `who`: a claim on its key with no timer."""
        check_name(who)
        with self._locked():
            cells = self._cells()
            cell = next((c for c in cells if c.id == cell_id), None)
            if cell is None:
                raise KeyError(cell_id)
            if cell.status == "done":
                return False, cell.holder, 0.0
            yours, holder, expires = self._claim_locked(cell.key, who, None)
            if yours:
                self._write_cells([replace(c, status="taken", holder=who) if c.id == cell_id else c
                                   for c in cells])
            return yours, holder, expires

    def finish_cell(self, cell_id: int, who: str, result: str = "") -> Cell:
        """Mark the cell done with `result`, free its claim, tell everyone with a `done` message."""
        check_name(who)
        with self._locked():
            cells = self._cells()
            done = next((c for c in cells if c.id == cell_id), None)
            if done is None:
                raise KeyError(cell_id)
            claims = self._claims()
            if done.status == "done":
                raise PermissionError(f'ERROR: task #{cell_id} is already done')
            if claims.get(done.key, {}).get("holder") != who:
                raise PermissionError(f'ERROR: task #{cell_id} is not held by you; take it before finishing')
            done = replace(done, status="done", holder=who, result=result)
            self._write_cells([done if c.id == cell_id else c for c in cells])
            if done.key in claims:
                del claims[done.key]
                self._write_claims(claims)
        self.send(who, BROADCAST, f'done #{done.id}: {done.title}' + (f'\n{result}' if result.strip() else ""), DONE)
        return done

    def cell(self, cell_id: int) -> Cell | None:
        return next((c for c in self.cells() if c.id == cell_id), None)

    def cells(self) -> list[Cell]:
        """The board as it stands: open and taken cells first, done ones last.
        A taken cell whose claim was released is open again."""
        with self._locked():
            claims = self._claims()
            cells = self._cells()
        live = []
        for c in cells:
            if c.status == "done":
                live.append(c)
            elif c.key in claims:
                live.append(replace(c, status="taken", holder=claims[c.key]["holder"]))
            else:
                live.append(replace(c, status="open", holder=""))
        return sorted(live, key=lambda c: (c.status == "done", c.id))

    def _cells(self) -> list[Cell]:
        try:
            raw = json.loads((self.root / "cells.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = []
        return [Cell.from_dict(d) for d in raw if isinstance(d, dict)]

    def _write_cells(self, cells: list[Cell]) -> None:
        tmp = self.root / ".cells.tmp"
        tmp.write_text(json.dumps([c.as_dict() for c in cells], ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.root / "cells.json")


class Inbox:
    def __init__(self, room: Room, name: str) -> None:
        self.room, self.name = room, name
        self.path = room.root / name / "inbox"

    def pending(self) -> bool:
        try:
            return any(n.endswith(".json") and not n.startswith(".") for n in os.listdir(self.path))
        except FileNotFoundError:
            return False

    def drain(self, *, skip: frozenset[str] = frozenset()) -> list[Msg]:
        """Every waiting message in seq order, each handed over once; those of
        a kind in ``skip`` stay in the inbox."""
        return self._read(take=True, keep=lambda m: m.kind not in skip)

    def peek(self, *, skip: frozenset[str] = frozenset()) -> list[Msg]:
        """Every waiting message in seq order, left in the inbox."""
        return self._read(take=False, keep=lambda m: m.kind not in skip)

    def take(self, kinds: frozenset[str]) -> list[Msg]:
        """The waiting messages of ``kinds``, in seq order, each handed over once."""
        return self._read(take=True, keep=lambda m: m.kind in kinds)

    def _read(self, take: bool, keep=lambda _m: True) -> list[Msg]:
        try:
            names = sorted(n for n in os.listdir(self.path) if n.endswith(".json") and not n.startswith("."))
        except FileNotFoundError:
            return []
        out = []
        for n in names:
            p = self.path / n
            try:
                msg = Msg.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not keep(msg):
                continue
            out.append(msg)
            if take:
                p.unlink(missing_ok=True)
        return out

    def wait(self, timeout: float | None = None) -> list[Msg]:
        """Block until something lands (or `timeout` seconds pass: then [])."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            msgs = self.drain()
            if msgs:
                return msgs
            if deadline is not None and time.monotonic() >= deadline:
                return []
            time.sleep(POLL_S)


def _replace_text(path: Path, text: str) -> None:
    """Write `path` whole: a reader sees the old text or the new, never half."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _pulse(ref: weakref.ref[Agent]) -> None:
    """The thread that answers rollcalls for one agent, for as long as the agent is on the bus."""
    while True:
        agent = ref()
        if agent is None or agent.retired:
            return
        with contextlib.suppress(OSError):
            agent.answer_ping()
        del agent
        time.sleep(PULSE_S)


def render(msgs: list[Msg], me: str) -> str:
    """The messages as the model reads them."""
    lines = ['--- messages ---']
    for m in msgs:
        to = 'you' if m.to == me else m.to
        kind = "" if m.kind == 'say' else f' {m.kind}'
        seq = f'#{m.seq}' if m.seq else ""
        stamp = time.strftime('%H:%M:%S', time.localtime(m.ts))
        lines.append(f'[{seq}{kind} {m.sender} -> {to} {stamp}]'.replace('[ ', '['))
        lines.append(m.body.rstrip())
        lines.append("")
    return "\n".join(lines).rstrip()


def echo_line(bus: str, msg: Msg) -> str:
    """``msg`` as one entry of the board log: its time, bus, sender, recipient
    and kind on the first line, a body of several lines indented under it."""
    kind = "" if msg.kind == "say" else f" {msg.kind}"
    lines = msg.body.rstrip().splitlines() or [""]
    head = f"{clock(msg.ts)} {bus} {msg.sender} -> {msg.to}{kind}: {lines[0]}"
    return "\n".join([head, *(f"    {line}" for line in lines[1:])]) + "\n"


def roster(room: Room, me: str | None = None) -> str:
    """One line per member: name, you, asleep or working or silent at rollcall, what it holds."""
    from .toolkit.presentation import BookkeepingText

    held: dict[str, list[str]] = {}
    for key, claim in room.claims().items():
        held.setdefault(claim["holder"], []).append(key)
    lines = []
    members = []
    for name in room.members():
        bits = [name]
        if name == me:
            bits.append(msgs.SWARM_ROSTER_YOU.format())
        silent = None if name == me else room.silent_since(name)
        state = "silent" if silent is not None else "asleep" if room.asleep(name) else "working"
        members.append({"name": name, "self": name == me, "state": state,
                        "silent_since": silent, "claims": sorted(held.get(name, []))})
        if silent is not None:
            bits.append(msgs.SWARM_ROSTER_SILENT.format(value=clock(silent)))
        else:
            bits.append(msgs.SWARM_ROSTER_ASLEEP.words() if state == "asleep" else msgs.SWARM_ROSTER_WORKING.words())
        if held.get(name):
            bits.append(msgs.SWARM_ROSTER_HOLDS.words(claims=", ".join(sorted(held[name]))))
        lines.append(" ".join(bits))
    bus_view(members=members)
    if not members:
        return msgs.SWARM_ROSTER_EMPTY
    return BookkeepingText("\n".join(lines), row=("", msgs.plural(len(members), "agent")))


def board(room: Room) -> str:
    """The work board as the model and the operator read it."""
    from .toolkit.presentation import BookkeepingText

    lines = []
    cells = room.cells()
    bus_view(tasks=[cell.as_dict() for cell in cells])
    for c in cells:
        state = {"open": msgs.SWARM_BOARD_OPEN.words(), "taken": msgs.SWARM_BOARD_TAKEN.format(holder=c.holder), "done": msgs.SWARM_BOARD_DONE.format(holder=c.holder)}[c.status]
        lines.append(msgs.SWARM_BOARD_ROW.format(id=c.id, state=state, title=c.title) + (msgs.SWARM_BOARD_FROM.format(by=c.by) if c.by else ""))
        first = (c.result if c.status == "done" else c.body).strip().splitlines()
        if first:
            lines.append(f'    {first[0][:160]}')
    if not cells:
        return msgs.SWARM_BOARD_EMPTY
    return BookkeepingText("\n".join(lines), row=("", msgs.plural(len(cells), "task")))


class Agent:
    """One agent on the bus at ROOT/NAME, as `js.swarm_run` runs it."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        p = Path(path).expanduser()
        self.name = check_name(p.name)
        self.room = Room(p.parent)
        self.inbox = self.room.join(self.name)
        self.stop_seen = False
        self.retired = False
        self.alarm: float | None = None
        # Set by the runner: what `recruit` calls to add an agent to its loop.
        self.recruiter: Any = None
        # The seat this one reports to (a subagent's parent's, `js.board`),
        # and what the seats of the subagents it starts begin with.
        self.up: str | None = None
        # A board-style worker (SUBAGENT_BOARD_LIVE): the pushes and outside
        # changes js posts for it are delivered, not kept on the board alone.
        self.live = False
        self.prefix = ""
        # When the agent last stepped: joined, crossed a tool boundary, went to sleep or woke.
        self.step = time.time()
        self._answered: float | None = None
        threading.Thread(target=_pulse, args=(weakref.ref(self),), name=f"swarm-pulse-{self.name}", daemon=True).start()

    def answer_ping(self) -> bool:
        """Answer the rollcall waiting in this agent's ping file. True when there was a new one."""
        stamp = self.room.pinged(self.name)
        if stamp is None or stamp == self._answered:
            return False
        home = self.room.root / self.name
        state = "asleep" if (home / "asleep").is_file() else "working"
        _replace_text(home / "pong", json.dumps(
            {"ping": stamp, "ts": time.time(), "pid": os.getpid(), "state": state, "step": self.step}))
        self._answered = stamp
        return True

    def _take(self, msgs: list[Msg]) -> list[Msg]:
        self.step = time.time()
        if any(m.kind == STOP for m in msgs):
            self.stop_seen = True
        return msgs

    def steer(self) -> dict | None:
        """``run_turn_async``'s steer: the inbox as a user message at a tool boundary."""
        msgs = self._take(self.inbox.drain(skip=RUNNER_KINDS))
        if not msgs:
            return None
        return {"role": "user", "content": render(msgs, self.name), "steered": True}

    async def sleep_async(self) -> list[Msg]:
        """Wait until something lands, or the alarm set by `wake_me` goes off.
        No model call is made while waiting. A burst is handed over as one wake."""
        import asyncio

        marker = self._asleep()
        try:
            first = None
            while True:
                first, landed = self._wake(first)
                if landed:
                    return landed
                await asyncio.sleep(POLL_S)
        finally:
            marker.unlink(missing_ok=True)

    def _wake(self, first: float | None) -> tuple[float | None, list[Msg]]:
        """One look at the inbox while asleep. `first` is when the oldest waiting message was
        first seen. Returns it, and what to wake with: nothing while the wait goes on."""
        now = time.monotonic()
        waiting = self.inbox.peek(skip=RUNNER_KINDS)
        if not waiting:
            if self.alarm is not None and now >= self.alarm:
                return None, [self._tick()]
            return None, []
        first = now if first is None else first
        for_me = any(m.to == self.name or m.kind == STOP for m in waiting)
        if now - first >= (COALESCE_S if for_me else max(COALESCE_S, self.room.hold_s())):
            return first, self._take(self.inbox.drain(skip=RUNNER_KINDS))
        return first, []

    def _asleep(self) -> Path:
        marker = self.room.root / self.name / "asleep"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.step = time.time()
        return marker

    def _tick(self) -> Msg:
        self.alarm = None
        return Msg(0, time.time(), CLOCK, self.name, TICK, 'The time you asked to be woken after has passed.')

    def wake_message(self, msgs: list[Msg]) -> dict:
        return {"role": "user", "content": render(msgs, self.name)}

    def send(self, to: str, body: str, kind: str = "say") -> Msg:
        return self.room.send(self.name, to, body, kind)

    def wake_me(self, seconds: float) -> None:
        """Wake after `seconds` even if nothing lands. Zero or less clears the alarm."""
        expires = expiry(seconds, time.monotonic())
        self.alarm = None if seconds <= 0 else expires

    def retire(self, handoff: str) -> Msg:
        """Post the handoff to everyone, leave the bus, end after this turn."""
        msg = self.send(BROADCAST, handoff, RETIRE)
        self.room.leave(self.name)
        self.stop_seen = True
        self.retired = True
        return msg



def bus_view(**fields: Any) -> None:
    # Here, not at the top: the toolkit needs js's third-party packages, and
    # the bus is imported by programs that have only the standard library.
    from .toolkit.core import view

    view(**fields)


def expiry(seconds: float, now: float, *, minimum: float = 0.0) -> float:
    """A finite deadline that the platform can represent before state is written."""
    try:
        duration = float(seconds)
        if not math.isfinite(duration):
            raise ValueError("duration must be finite")
        expires = now + max(minimum, duration)
        if not math.isfinite(expires):
            raise ValueError("deadline must be finite")
        time.localtime(expires)
    except (OverflowError, OSError) as exc:
        raise ValueError("deadline is outside the platform time range") from exc
    return expires


def clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


# ---------------------------------------------------------------- python -m js.swarm

def main(argv: list[str] | None = None) -> int:
    import argparse

    # The runner imports the bus tools, which import this module.
    from . import swarm_run


    ap = argparse.ArgumentParser(prog="python -m js.swarm", description=msgs.SWARM_CLI.words())
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send", help=msgs.SWARM_SEND.words())
    s.add_argument("root")
    s.add_argument("sender")
    s.add_argument("to", help=msgs.SWARM_SEND_TO.words())
    s.add_argument("text", nargs="?")
    s.add_argument("--kind", default="say", help=msgs.SWARM_SEND_KIND.words())
    m = sub.add_parser("members", help=msgs.SWARM_MEMBERS.words())
    m.add_argument("root")
    q = sub.add_parser("quiet", help=msgs.SWARM_QUIET.words())
    q.add_argument("root")
    c = sub.add_parser("cells", help=msgs.SWARM_CELLS.words())
    c.add_argument("root")
    p = sub.add_parser("post", help=msgs.SWARM_POST.words())
    p.add_argument("root")
    p.add_argument("by")
    p.add_argument("title")
    p.add_argument("body", nargs="?", default="")
    r = sub.add_parser("run", help=msgs.SWARM_RUN.words())
    r.add_argument("spec")
    a = ap.parse_args(argv)
    if a.cmd == "send":
        body = a.text if a.text not in (None, "-") else sys.stdin.read()
        msg = Room(a.root).send(a.sender, a.to, body, a.kind)
        print(msgs.SWARM_SENT.words(seq=msg.seq))
    elif a.cmd == "members":
        print(roster(Room(a.root)))
    elif a.cmd == "quiet":
        return 0 if Room(a.root).quiet() else 1
    elif a.cmd == "cells":
        print(board(Room(a.root)))
    elif a.cmd == "post":
        body = a.body if a.body != "-" else sys.stdin.read()
        cell = Room(a.root).post_cell(a.by, a.title, body)
        print(msgs.SWARM_POSTED.words(id=cell.id))
    else:
        return swarm_run.main(a.spec)
    return 0


if __name__ == "__main__":
    sys.exit(main())
