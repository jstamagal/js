"""Presence is a flock on ROOT/<name>, held until the agent retires or its run ends."""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import sys
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import atomic, oslock

POLL_S = 0.25
COALESCE_S = 0.3
SEAT_TRIES = 50
ROLLCALL_WAIT_S = 3.0
CLAIM_TTL_S = 600.0
STOP = "stop"
TICK = "tick"
RETIRE = "retire"
RESTART = "restart"
CANCEL = "cancel"
RUNNER_KINDS = frozenset({RESTART, CANCEL})
TASK = "task"
DONE = "done"
CLOCK = "clock"
# Who `jswarm` sends as when it wakes, restarts or stops an agent by itself.
LAUNCHER = "jswarm"
BROADCAST = "*"
ECHO_FILE = ".echo"
_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_json = json.JSONEncoder(ensure_ascii=False).encode


def check_name(name: str) -> str:
    if name in {".", ".."} or not _NAME.fullmatch(name or ""):
        from . import messages as msgs

        raise ValueError(msgs.SWARM_SWARM_NAME_MUST_BE_ONE_WORD_OF.format(name=name))
    return name


def check_kind(kind: str) -> str:
    kind = (kind or "").strip() or "say"
    if not _NAME.fullmatch(kind):
        from . import messages as msgs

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
    delivered: bool = True

    def as_dict(self) -> dict:
        return {"seq": self.seq, "ts": self.ts, "from": self.sender, "to": self.to, "kind": self.kind,
                "body": self.body}

    def dumps(self) -> str:
        return _json(self.as_dict() | ({} if self.delivered else {"delivered": False}))

    @classmethod
    def loads(cls, text: str) -> Msg:
        d = json.loads(text)
        return cls(int(d["seq"]), float(d["ts"]), str(d["from"]), str(d["to"]),
                   str(d.get("kind") or "say"), str(d.get("body") or ""), d.get("delivered") is not False)


@dataclass(frozen=True)
class Cell:
    """Taken claims have no timer: they end with the holder's finish, release, or run."""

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
        return dict(vars(self))


class Room:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self.log = self.root / "log.jsonl"

    def join(self, name: str) -> Inbox:
        """Membership is the seat; an inbox alone does not make a member."""
        inbox = Inbox(self, check_name(name))
        inbox.path.mkdir(parents=True, exist_ok=True)
        return inbox

    def take_seat(self, name: str) -> int:
        """Closing the returned descriptor gives up the seat."""
        self.join(name)
        home = self.root / name
        for _ in range(SEAT_TRIES):
            try:
                seat = oslock.take(home, oslock.EXCLUSIVE, wait=False)
            except oslock.Busy:  # an agent, or for microseconds a look at the lock (`present`)
                time.sleep(0.01)
                continue
            # What an agent that was killed in its sleep left.
            (home / "asleep").unlink(missing_ok=True)
            return seat
        raise ValueError(f"{name} is already on the bus")

    def present(self, name: str) -> bool:
        try:
            os.close(oslock.take(f"{self.root}/{name}", oslock.SHARED, wait=False))
        except oslock.Busy:
            return True
        except OSError:
            pass
        return False

    def leave(self, name: str) -> None:
        """Its timed claims expire on their own; task claims stay until released."""
        home = self.root / name
        shutil.rmtree(home / "inbox", ignore_errors=True)
        for marker in ("subs", "asleep"):
            (home / marker).unlink(missing_ok=True)

    def _names(self) -> list[str]:
        try:
            names = os.listdir(self.root)
        except OSError:
            return []
        return sorted(name for name in names if os.path.isdir(f"{self.root}/{name}/inbox"))

    def members(self) -> list[str]:
        return [name for name in self._names() if self.present(name)]

    def had_agent(self, name: str) -> bool:
        return os.path.exists(f"{self.root}/{name}/pid")

    def by_hand(self, msg: Msg) -> bool:
        """Whether a person sent ``msg``, under whatever name: no agent did, nor js itself."""
        return msg.sender not in (LAUNCHER, CLOCK) and not self.had_agent(msg.sender)

    def asleep(self, name: str) -> bool:
        return os.path.isfile(f"{self.root}/{name}/asleep")

    def quiet(self) -> bool:
        """With no members the bus is not quiet."""
        members = self.members()
        return bool(members) and all(self.asleep(m) and not Inbox(self, m).pending() for m in members)

    # hold: how long an asleep agent lets messages not addressed to it pile up, so a run of them is one wake

    def hold_s(self) -> float:
        try:
            return max(0.0, float((self.root / "hold").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return 0.0

    def set_hold(self, seconds: float) -> None:
        atomic.write(self.root / "hold", repr(max(0.0, float(seconds))).encode())

    def ping(self) -> float:
        return time.time()

    def answered(self, name: str, stamp: float) -> dict | None:
        """Returns None unless the name holds its seat; step is the pid file's mtime."""
        pid = self.root / name / "pid"
        try:
            if not self.present(name):
                return None
            return {"ping": stamp, "ts": time.time(), "pid": int(pid.read_text(encoding="utf-8")),
                    "state": "asleep" if self.asleep(name) else "working", "step": pid.stat().st_mtime}
        except (OSError, ValueError):  # it left as it was looked at
            return None

    @contextlib.contextmanager
    def _locked(self):
        path, flags = f"{self.root}/.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
        try:
            lock = os.open(path, flags, 0o666)
        except FileNotFoundError:
            self.root.mkdir(parents=True, exist_ok=True)
            lock = os.open(path, flags, 0o666)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
        finally:
            # Let go of by name: a child being forked may still hold a copy of the descriptor.
            fcntl.flock(lock, fcntl.LOCK_UN)
            os.close(lock)

    def _stored(self, name: str, empty: Any) -> Any:
        try:
            return json.loads(_read_text(f"{self.root}/{name}"))
        except (OSError, ValueError):
            return empty

    def send(self, sender: str, to: str, body: str, kind: str = "say", *, deliver: bool = True) -> Msg:
        check_name(sender)
        if to != BROADCAST:
            check_name(to)
        kind = check_kind(kind)
        with self._locked():
            msg = Msg(self._next_seq(), time.time(), sender, to, kind, body, deliver)
            text = msg.dumps().encode()
            with open(self.log, "ab") as f:
                f.write(text + b"\n")
            self._echo(msg)
            if deliver:
                names = {name for name in (self._names() if to == BROADCAST else self._subscribers(kind))
                         # Nobody reads what lands for an agent that ended.
                         if name != sender and (self.present(name) or not self.had_agent(name))}
                for name in sorted(names if to == BROADCAST else names | {to}):
                    atomic.write(f"{self.root}/{name}/inbox/{msg.seq:08d}.json", text)
        return msg

    # echo: every message also goes, as text, to the file ROOT/.echo names (the
    # home's board log, which `js board` follows), tagged with the bus's name

    def set_echo(self, path: str | os.PathLike[str]) -> None:
        atomic.write(self.root / ECHO_FILE, str(path).encode())

    def _echo(self, msg: Msg) -> None:
        try:
            target = _read_text(f"{self.root}/{ECHO_FILE}").strip()
        except OSError:
            return
        if not target:
            return
        with contextlib.suppress(OSError):
            with open(target, "ab") as f:
                f.write(echo_line(self.root.name, msg).encode())

    def _next_seq(self) -> int:
        """Call under the lock; without a counter file, count the log's lines."""
        counter = f"{self.root}/.seq"
        try:
            seq = int(_read_text(counter)) + 1
        except (OSError, ValueError):
            seq = 1
            if self.log.is_file():
                with open(self.log, encoding="utf-8", errors="replace") as f:
                    seq = sum(1 for _ in f) + 1
        with open(counter, "wb") as f:
            f.write(str(seq).encode())
        return seq

    # subscriptions: a message of a subscribed kind reaches the subscriber whoever it was sent to

    def subs_of(self, name: str) -> set[str]:
        try:
            return set(_read_text(f"{self.root}/{name}/subs").split())
        except OSError:
            return set()

    def _subscribers(self, kind: str) -> list[str]:
        root = str(self.root)
        try:
            names = os.listdir(root)
        except OSError:
            return []
        return [name for name in names if os.access(f"{root}/{name}/subs", os.F_OK)
                and kind in self.subs_of(name) and os.path.isdir(f"{root}/{name}/inbox")]

    def subscribe(self, name: str, kind: str, on: bool = True) -> set[str]:
        check_name(name)
        kind = check_kind(kind)
        with self._locked():
            kinds = self.subs_of(name)
            (kinds.add if on else kinds.discard)(kind)
            atomic.write(self.root / name / "subs", "".join(k + "\n" for k in sorted(kinds)).encode())
        return kinds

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
        now = time.time()
        return {k: v for k, v in self._stored("claims.json", {}).items()
                if isinstance(v, dict) and (v.get("expires") is None or float(v["expires"]) > now)}

    def _write_claims(self, claims: dict[str, dict]) -> None:
        atomic.write(self.root / "claims.json", json.dumps(claims, ensure_ascii=False).encode())

    def post_cell(self, by: str, title: str, body: str = "") -> Cell:
        check_name(by)
        with self._locked():
            rows = self._rows()
            cell = Cell(max((row["id"] for row in rows), default=0) + 1, title.strip(), body, by, time.time())
            self._write_rows([*rows, cell.as_dict()])
        self.send(by, BROADCAST, f'task #{cell.id}: {cell.title}' + (f'\n{body}' if body.strip() else ""), TASK)
        return cell

    def take_cell(self, cell_id: int, who: str) -> tuple[bool, str, float | None]:
        check_name(who)
        with self._locked():
            rows = self._rows()
            row = _row(rows, cell_id)
            cell = Cell(**row)
            if cell.status == "done":
                return False, cell.holder, 0.0
            yours, holder, expires = self._claim_locked(cell.key, who, None)
            if yours:
                row.update(status="taken", holder=who)
                self._write_rows(rows)
            return yours, holder, expires

    def finish_cell(self, cell_id: int, who: str, result: str = "") -> Cell:
        check_name(who)
        with self._locked():
            rows = self._rows()
            row = _row(rows, cell_id)
            done = Cell(**row)
            claims = self._claims()
            if done.status == "done":
                raise PermissionError(f'ERROR: task #{cell_id} is already done')
            if claims.get(done.key, {}).get("holder") != who:
                raise PermissionError(f'ERROR: task #{cell_id} is not held by you; take it before finishing')
            row.update(status="done", holder=who, result=result)
            done = Cell(**row)
            self._write_rows(rows)
            del claims[done.key]
            self._write_claims(claims)
        self.send(who, BROADCAST, f'done #{done.id}: {done.title}' + (f'\n{result}' if result.strip() else ""), DONE)
        return done

    def cell(self, cell_id: int) -> Cell | None:
        return next((c for c in self.cells() if c.id == cell_id), None)

    def cells(self) -> list[Cell]:
        """A cell's status comes from its claim, not cells.json, unless it is done."""
        with self._locked():
            claims = self._claims()
            rows = self._rows()
        for row in rows:
            if row.get("status") != "done":
                claim = claims.get(f"task:{row['id']}")
                row.update({"status": "taken", "holder": claim["holder"]} if claim else {"status": "open", "holder": ""})
        return sorted([Cell(**row) for row in rows], key=lambda c: (c.status == "done", c.id))

    def _rows(self) -> list[dict]:
        return self._stored("cells.json", [])

    def _write_rows(self, rows: list[dict]) -> None:
        atomic.write(self.root / "cells.json", json.dumps(rows, ensure_ascii=False).encode())


def _row(rows: list[dict], cell_id: int) -> dict:
    for row in rows:
        if row["id"] == cell_id:
            return row
    raise KeyError(cell_id)


class Inbox:
    def __init__(self, room: Room, name: str) -> None:
        self.room, self.name = room, name
        self.path = room.root / name / "inbox"
        # Waiting messages already parsed, by file name; a message file is written once.
        self._read_before: dict[str, Msg] = {}

    def _files(self) -> list[str]:
        try:
            return sorted([n for n in os.listdir(self.path) if n.endswith(".json") and not n.startswith(".")])
        except FileNotFoundError:
            return []

    def pending(self) -> bool:
        return bool(self._files())

    def drain(self, *, skip: frozenset[str] = frozenset()) -> list[Msg]:
        """Every waiting message in seq order, each handed over once; those of
        a kind in ``skip`` stay in the inbox."""
        return self._read(take=True, keep=lambda m: m.kind not in skip)

    def peek(self, *, skip: frozenset[str] = frozenset()) -> list[Msg]:
        return self._read(take=False, keep=lambda m: m.kind not in skip)

    def take(self, kinds: frozenset[str]) -> list[Msg]:
        return self._read(take=True, keep=lambda m: m.kind in kinds)

    def _read(self, take: bool, keep: Callable[[Msg], bool]) -> list[Msg]:
        out = []
        before, self._read_before = self._read_before, {}
        for n in self._files():
            p = f"{self.path}/{n}"
            try:
                msg = before.get(n) or Msg.loads(_read_text(p))
                wanted = keep(msg)
                if take and wanted:
                    os.unlink(p)
            except (OSError, ValueError):
                continue
            if wanted:
                out.append(msg)
            if not (take and wanted):
                self._read_before[n] = msg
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


def _read_text(path: str) -> str:
    with open(path, "rb") as f:
        return f.read().decode()


async def next_look(every: float = POLL_S) -> None:
    """Looks fall on multiples of `every` on the monotonic clock, so all processes look together."""
    import asyncio

    await asyncio.sleep(every - time.monotonic() % every)


def render(msgs: list[Msg], me: str) -> str:
    lines = ['--- messages ---']
    for m in msgs:
        to = 'you' if m.to == me else m.to
        kind = "" if m.kind == 'say' else f' {m.kind}'
        seq = f'#{m.seq}' if m.seq else ""
        lines.append(f'[{seq}{kind} {m.sender} -> {to} {clock(m.ts)}]'.replace('[ ', '['))
        lines.append(m.body.rstrip())
        lines.append("")
    return "\n".join(lines).rstrip()


def echo_line(bus: str, msg: Msg) -> str:
    kind = "" if msg.kind == "say" else f" {msg.kind}"
    lines = msg.body.rstrip().splitlines() or [""]
    head = f"{clock(msg.ts)} {bus} {msg.sender} -> {msg.to}{kind}: {lines[0]}"
    return "\n".join([head, *(f"    {line}" for line in lines[1:])]) + "\n"


def standing(room: Room, me: str | None = None) -> list[dict]:
    held: dict[str, list[str]] = {}
    for key, claim in room.claims().items():
        held.setdefault(claim["holder"], []).append(key)
    return [{"name": name, "self": name == me, "state": "asleep" if room.asleep(name) else "working",
             "claims": sorted(held.get(name, []))} for name in room.members()]


def roster_text(members: list[dict]) -> str:
    from . import messages as msgs

    lines = []
    for member in members:
        bits = [member["name"]]
        if member["self"]:
            bits.append(msgs.SWARM_ROSTER_YOU.format())
        bits.append((msgs.SWARM_ROSTER_ASLEEP if member["state"] == "asleep" else msgs.SWARM_ROSTER_WORKING).words())
        if member["claims"]:
            bits.append(msgs.SWARM_ROSTER_HOLDS.words(claims=", ".join(member["claims"])))
        lines.append(" ".join(bits))
    return "\n".join(lines) or msgs.SWARM_ROSTER_EMPTY


def roster(room: Room, me: str | None = None) -> str:
    return roster_text(standing(room, me))


def board_text(cells: list[Cell]) -> str:
    from . import messages as msgs

    lines = []
    states = {"open": msgs.SWARM_BOARD_OPEN.words(), "taken": msgs.SWARM_BOARD_TAKEN, "done": msgs.SWARM_BOARD_DONE}
    for c in cells:
        state = states[c.status] if c.status == "open" else states[c.status].format(holder=c.holder)
        lines.append(msgs.SWARM_BOARD_ROW.format(id=c.id, state=state, title=c.title) + (msgs.SWARM_BOARD_FROM.format(by=c.by) if c.by else ""))
        first = (c.result if c.status == "done" else c.body).strip().splitlines()
        if first:
            lines.append(f'    {first[0][:160]}')
    return "\n".join(lines) or msgs.SWARM_BOARD_EMPTY


def board(room: Room) -> str:
    return board_text(room.cells())


class Agent:
    def __init__(self, path: str | os.PathLike[str], seat: int | None = None) -> None:
        p = Path(path).expanduser()
        self.name = check_name(p.name)
        self.room = Room(p.parent)
        # Closing the seat when the agent is collected; the inbox stays for the next taker.
        self.vacate = weakref.finalize(self, os.close, self.room.take_seat(self.name) if seat is None else seat)
        self.inbox = Inbox(self.room, self.name)
        self._pid = p / "pid"
        self._pid.write_text(str(os.getpid()), encoding="utf-8")
        self.stop_seen = False
        self.retired = False
        self.alarm: float | None = None
        # Set by the runner: what `recruit` calls to add an agent to its loop.
        self.recruiter: Any = None
        # The seat this one reports to; None for a main agent or a swarm agent.
        self.up: str | None = None
        # A board-style worker (SUBAGENT_BOARD_LIVE): the pushes and outside
        # changes js posts for it are delivered, not kept on the board alone.
        self.live = False
        self.prefix = ""

    def leave(self) -> None:
        self.retired = True
        self.room.leave(self.name)
        self.vacate()

    def _step(self) -> None:
        os.utime(self._pid)

    def _take(self, msgs: list[Msg]) -> list[Msg]:
        self._step()
        if any(m.kind == STOP for m in msgs):
            self.stop_seen = True
        return msgs

    def steer(self) -> dict | None:
        """``run_turn_async``'s steer: the inbox as a user message at a tool boundary."""
        msgs = self._take(self.inbox.drain(skip=RUNNER_KINDS))
        return self.wake_message(msgs, steered=True) if msgs else None

    async def sleep_async(self, tasks: Callable[[], list[bool]] = list) -> list[Msg]:
        """Wait until something lands, the alarm set by `wake_me` goes off, or
        one of the agent's own ``tasks`` has ended, [] then: each is True once
        it has. No model call is made while waiting. A burst is handed over as
        one wake. An agent that has tasks is not marked asleep: they are the
        swarm's work still."""
        marker = self.room.root / self.name / "asleep"
        self._step()
        try:
            first, marked = None, False
            while True:
                out = tasks()
                if marked is bool(out):
                    marked = not out
                    marker.touch() if marked else marker.unlink(missing_ok=True)
                first, landed = self._wake(first)
                if landed or any(out):
                    return landed
                await next_look()
        finally:
            marker.unlink(missing_ok=True)

    def _wake(self, first: float | None) -> tuple[float | None, list[Msg]]:
        """One look at the inbox while asleep. `first` is when the oldest waiting message was
        first seen. Returns it, and what to wake with: nothing while the wait goes on."""
        now = time.monotonic()
        rung = self.alarm is not None and now >= self.alarm
        waiting = self.inbox.peek(skip=RUNNER_KINDS)
        if not waiting:
            return None, [self._tick()] if rung else []
        first = now if first is None else first
        for_me = any(m.to == self.name or m.kind == STOP for m in waiting)
        if now - first < (COALESCE_S if for_me else max(COALESCE_S, self.room.hold_s())):
            return first, []
        landed = self._take(self.inbox.drain(skip=RUNNER_KINDS))
        # An alarm that rang during the wait joins this wake, unless a stop landed.
        return first, [*landed, self._tick()] if rung and not self.stop_seen else landed

    def _tick(self) -> Msg:
        self.alarm = None
        return Msg(0, time.time(), CLOCK, self.name, TICK, 'The time you asked to be woken after has passed.')

    def wake_message(self, msgs: list[Msg], **flags: bool) -> dict:
        """``msgs`` as one user message, from their sender when they have one, else from js.
        One sent by hand lets a limited login be asked again, as a line typed in the REPL does."""
        from . import (  # `js.swarm send` never needs the SDK they load
            board,
            history_record,
            model_roles,
        )

        if any(map(self.room.by_hand, msgs)):
            model_roles.limited.clear()
        senders = {m.sender for m in msgs}
        return history_record.js_message(render(msgs, self.name) + board.asks(msgs, self), author=senders.pop() if len(senders) == 1 else "js", **flags)

    def send(self, to: str, body: str, kind: str = "say") -> Msg:
        return self.room.send(self.name, to, body, kind)

    def wake_me(self, seconds: float) -> None:
        """Wake after `seconds` even if nothing lands. Zero or less clears the alarm."""
        expires = expiry(seconds, time.monotonic())
        self.alarm = None if seconds <= 0 else expires

    def retire(self, handoff: str) -> Msg:
        """Post the handoff to everyone, leave the bus, end after this turn."""
        msg = self.send(BROADCAST, handoff, RETIRE)
        self.leave()
        self.stop_seen = True
        return msg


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


def main(argv: list[str] | None = None) -> int:
    import argparse

    from . import messages as msgs

    ap = argparse.ArgumentParser(prog="python -m js.swarm", description=msgs.SWARM_CLI.words())
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send", help=msgs.SWARM_SEND.words())
    s.add_argument("root")
    s.add_argument("sender")
    s.add_argument("to", help=msgs.SWARM_SEND_TO.words())
    s.add_argument("text", nargs="?")
    s.add_argument("--kind", default="say", help=msgs.SWARM_SEND_KIND.words())
    for name, about in ("members", msgs.SWARM_MEMBERS), ("quiet", msgs.SWARM_QUIET), ("cells", msgs.SWARM_CELLS):
        sub.add_parser(name, help=about.words()).add_argument("root")
    p = sub.add_parser("post", help=msgs.SWARM_POST.words())
    p.add_argument("root")
    p.add_argument("by")
    p.add_argument("title")
    p.add_argument("body", nargs="?", default="")
    r = sub.add_parser("run", help=msgs.SWARM_RUN.words())
    r.add_argument("spec")
    a = ap.parse_args(argv)
    if a.cmd == "send":
        # A stop or a cancel needs no words.
        body = "" if a.text is None and a.kind in (STOP, CANCEL) else a.text
        if body in (None, "-"):
            body = sys.stdin.read()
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
        # Here: it loads all of js, which no other command needs.
        from . import swarm_run

        return swarm_run.main(a.spec)
    return 0


if __name__ == "__main__":
    sys.exit(main())
