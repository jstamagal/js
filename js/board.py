"""The agent board: every agent js runs has a seat on one bus, and each
worker's board is what it and js post there while it works.

The bus is the swarm's (`js.swarm`): a `Room` per tree of agents, a seat
(`swarm.Agent`) per agent in it, one inbox per seat, every message a line of
the room's log. Who sits where:

- the main agent of a REPL or `-p` run has the seat `main` of a room of its
  own under ``var/boards/`` (`open_main`); `js say` reaches it there;
- each subagent, at any depth, has its task handle (``t1.2``) as its seat in
  the room of the agent that started it, and reports to that agent's seat
  (``Agent.up``);
- a swarm agent has its name as its seat on the swarm's bus, and the subagents
  it starts sit there as ``<name>.t1.2``.

A worker's board opens with the exact brief it was given (`BRIEF`), then the
model and effort it runs on (`START`). js posts for it the commits, branch
moves and pushes it makes (`git_env`, `js.board_hook`), the files it changes
(`js.board_watch`), both through what every program its tools start carries
(`tool_env`), and each tool it loads that it did not start with (`Pickups`).

What is delivered goes to its parent's inbox: the parent reads it at its next
tool call, or wakes to it when it is idle (`notes`, `wake_due`). That is the
worker's own posts (`post`) and questions (`ask`); for a board-style worker
(SUBAGENT_BOARD_LIVE on) a push and a change to a file outside its own places
too. The rest is telemetry, posted undelivered: on the
board log, in `js board` and the agents pane, never in the parent's context.
Its result carries a digest of it (`digest`). Once it has ended, what the
observer found reading its chat (`js.observer`) is posted for it too: a
flag delivered, `flag: none` as telemetry.

Every room echoes its messages to one text log (`log_file`), which `js board`
follows and the owner can `tail -f`.
"""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import json
import os
import re
import shlex
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import atomic, paths, swarm
from .messages import duration
from .text_bytes import elide

MAIN = "main"
OWNER = "owner"
SEAT_FILE = "seat.json"

# What js posts for a worker, and what a worker posts itself.
BRIEF = "brief"
START = "start"
POST = "post"
ASK = "ask"
GIT = "git"
CHANGED = "changed"
TOOL = "tool"
# The observer's report on a worker that ended (`js.observer`): a flag is
# delivered, `flag: none` is telemetry.
OBSERVER = "observer"
OBSERVER_CLEAN = "observer-clean"
# How a worker's run ended, with the first line of its result: for the board
# alone, as the result itself reaches its parent with the task's (`ended`).
RESULT = "result"


def boards_dir() -> Path:
    """Where the rooms of the main agents of live runs are."""
    return paths.var_dir() / "boards"


def log_file() -> Path:
    """The one text log every room echoes its messages to: what `js board` follows."""
    return paths.var_dir() / "log" / "board.log"


def _room_id(cfg: Any) -> str:
    session = getattr(cfg, "session_file", None)
    if session is not None and str(session) != os.devnull:
        name = Path(session).parent.name
    else:
        name = getattr(cfg, "agent_id", "") or "run"
    name = "".join(c if c.isalnum() or c in "-_." else "-" for c in name.replace("/", "-")) or "run"
    return f"{name}-{os.getpid()}"


def open_main(context: Any, cfg: Any = None) -> swarm.Agent:
    """Give ``context`` (a main agent's) the seat `MAIN` in a room of its own,
    echoed to the board log. The room goes when the process ends."""
    first = root = boards_dir() / _room_id(cfg if cfg is not None else getattr(context, "config", None))
    n = 1
    while root.exists():
        n += 1
        root = first.with_name(f"{first.name}-{n}")
    room = swarm.Room(root)
    log = log_file()
    log.parent.mkdir(parents=True, exist_ok=True)
    room.set_echo(log)
    seat = swarm.Agent(root / MAIN)
    write_seat(seat, context, getattr(cfg, "agent_id", "") if cfg is not None else "")
    context.seat = seat
    atexit.register(close, seat)
    return seat


def write_seat(seat: swarm.Agent, context: Any, agent: str) -> None:
    """Say in the seat file who sits there: this process, as ``agent``."""
    atomic.write(seat.room.root / MAIN / SEAT_FILE, json.dumps({
        "pid": os.getpid(), "cwd": str(getattr(context, "cwd", "") or Path.cwd()), "started": time.time(),
        "agent": agent}).encode())


def close(seat: swarm.Agent | None) -> None:
    """End a main agent's seat and take its room away: the board log keeps what was said."""
    if seat is None or seat.retired:
        return
    seat.leave()
    shutil.rmtree(seat.room.root, ignore_errors=True)


def seat_of(context: Any) -> swarm.Agent:
    """``context``'s seat; a context that has none (a run with no REPL or
    `-p` around it) gets the seat `MAIN` of a room of its own."""
    seat = getattr(context, "seat", None)
    return seat if seat is not None else open_main(context)


@dataclasses.dataclass
class OwnerSeat:
    """Where the operator's own launches (a window's agent) report: to the
    owner, in the main agent's room, not to the main agent's model. Their
    posts are on the board; nobody's inbox gets them."""

    room: swarm.Room
    name: str = OWNER
    prefix: str = ""
    up: str | None = None
    retired: bool = False


def join(parent: swarm.Agent | OwnerSeat, handle: str, *, live: bool = False) -> swarm.Agent:
    """A seat for the worker ``handle`` in its parent's room, reporting to the
    parent; ``live`` makes it board-style (SUBAGENT_BOARD_LIVE)."""
    seat = swarm.Agent(parent.room.root / f"{parent.prefix}{handle}")
    seat.prefix, seat.up, seat.live = parent.prefix, parent.name, live
    return seat


# Called once, with the room, when the first subagent of the process takes
# its seat: a `--debug` run prints how to follow the board.
announce: Callable[[Path], None] | None = None


def first_worker(seat: swarm.Agent) -> None:
    global announce
    said, announce = announce, None
    if said is not None:
        said(seat.room.root)


def leave(seat: swarm.Agent | None) -> None:
    """A worker's seat is given up when its run ends."""
    if seat is not None and not seat.retired:
        seat.leave()


def post(seat: swarm.Agent, body: str, kind: str = POST, *, deliver: bool = True) -> swarm.Msg | None:
    """``body`` on ``seat``'s board, handed to the seat it reports to."""
    if seat.up is None:
        return None
    # A parent that has ended has no inbox to drop it in: the board keeps it.
    deliver = deliver and seat.room.present(seat.up)
    # A normal worker's pushes and outside changes are for the board alone;
    # its result's digest names them.
    if kind in (CHANGED, GIT) and not getattr(seat, "live", False):
        deliver = False
    return seat.room.send(seat.name, seat.up, body, kind, deliver=deliver)


def opening(seat: swarm.Agent, brief: str, model: str, effort: str) -> None:
    """A worker's board opens with its brief, then the model and effort it
    runs on: both for the board alone."""
    post(seat, brief, BRIEF, deliver=False)
    post(seat, f"runs on {model}" + (f", effort {effort}" if effort else ""), START, deliver=False)


# How `ended` names each way a worker's run can end (`Worker.state`).
ENDINGS = {"done": "finished", "error": "failed", "stopped": "stopped"}
# Characters of a result's first line its `RESULT` line keeps.
RESULT_CHARACTERS_MAX = 300


def ended(seat: swarm.Agent | None, state: str, seconds: float, result: str) -> None:
    """How a worker's run ended, after how long, and the first line of its
    result, on its board: telemetry, as its parent gets the result itself
    with its task's."""
    if seat is None:
        return
    first = next((line.strip() for line in result.splitlines() if line.strip()), "")
    first = elide(first, RESULT_CHARACTERS_MAX)
    said = f"{ENDINGS.get(state, state)} after {duration(seconds)}"
    post(seat, f"{said}: {first}" if first else said, RESULT, deliver=False)


def wake_due(seat: swarm.Agent | None, after: float = 0.0) -> bool:
    """Something sent later than ``after`` waits in ``seat``'s inbox that wakes it."""
    if seat is None or seat.retired:
        return False
    return any(msg.ts > after for msg in seat.inbox.peek(skip=swarm.RUNNER_KINDS))


# The key a steer message carries when js hands the model what came for it
# (task results, the board) and nobody typed it: the runtime takes it without
# announcing it (`runtime._take_steer`), and drops the key.
HANDOVER = "handover"


def handover(notes: list[str]) -> dict | None:
    """``notes`` as the steer message a tool boundary takes; None for none."""
    if not notes:
        return None
    from . import history_record  # it needs `js.toolkit.core`, whose loading starts here

    return history_record.js_message("\n\n".join(notes), steered=True, **{HANDOVER: True})


def asks(msgs: list[swarm.Msg], seat: swarm.Agent) -> str:
    """How ``seat``'s agent answers the questions from below among ``msgs``; "" for none."""
    waiting = [m.sender for m in msgs if m.kind == ASK]
    if not waiting:
        return ""
    names = ", ".join(dict.fromkeys(name.removeprefix(seat.prefix) for name in waiting))
    up = f" or ask the agent above you ({seat.up}) when it is theirs to decide" if seat.up else \
        " or put it to the owner when it is his to decide"
    return (f"\n{names} {'is' if len(set(waiting)) == 1 else 'are'} waiting on your answer: "
            f'reply with task action="send", handle="<its handle>", message="..."{up}.')


def render(msgs: list[swarm.Msg], seat: swarm.Agent) -> str:
    """Board messages as a <js-reminder>, with how to answer a question among them."""
    lines = swarm.render(msgs, seat.name).replace("--- messages ---", "").strip()
    return f"<js-reminder>On the board for you:\n{lines}{asks(msgs, seat)}</js-reminder>"


def notes(seat: swarm.Agent | None) -> list[str]:
    """What waits in ``seat``'s inbox, taken, as one reminder; [] when nothing does."""
    if seat is None or seat.retired:
        return []
    msgs = seat.inbox.drain(skip=swarm.RUNNER_KINDS)
    return [render(msgs, seat)] if msgs else []


async def ask(seat: swarm.Agent, question: str, told: Callable[[], bool] = lambda: False) -> list[swarm.Msg] | None:
    """Put ``question`` to the seat ``seat`` reports to and wait, with no model
    call, for an answer: a message from that seat or the owner, or a question
    from below that needs this agent. [] when the agent is ``told`` something
    off the board (a line typed in its window), None when the seat it asked is
    gone."""
    post(seat, question, ASK)
    while True:
        if urgent(seat) or told():
            return seat.inbox.drain(skip=swarm.RUNNER_KINDS)
        if seat.up != OWNER and not seat.room.present(seat.up):
            return None
        await swarm.next_look()


def urgent(seat: swarm.Agent) -> bool:
    """Something waits in ``seat``'s inbox that should cut a wait of its short:
    a question from below, or anything from above or from the owner."""
    return any(m.kind == ASK or m.sender in (seat.up, OWNER) for m in seat.inbox.peek(skip=swarm.RUNNER_KINDS))


# -- what js posts for a worker --------------------------------------------------

def tool_env(seat: swarm.Agent | None) -> dict[str, str]:
    """What the environment of every program a worker's tools start carries,
    so that js posts for it: its commits and pushes (`git_env`), and the files
    it changes (the board shim, `js.board_watch`). {} for an agent that
    reports to no one."""
    if seat is None or seat.up is None:
        return {}
    env = git_env(seat)
    from . import board_watch, jail

    # A jailed command cannot write outside its directory, and the jail hides the shim.
    library = None if jail.active() is not None else board_watch.shim()
    if library is not None:
        env["JS_BOARD_WRITES"] = str(board_watch.log_of(seat))
        env["LD_PRELOAD"] = " ".join(filter(None, (str(library), os.environ.get("LD_PRELOAD", ""))))
        # A sanitizer-built program accepts a library loaded ahead of its runtime.
        asan = os.environ.get("ASAN_OPTIONS", "")
        env["ASAN_OPTIONS"] = ":".join(filter(None, (asan, "verify_asan_link_order=0")))
    return env


def git_env(seat: swarm.Agent) -> dict[str, str]:
    """The environment that has git post a worker's commits, branch moves and
    pushes to its board, and name the worktrees it adds (`js.board_hook`):
    three hooks from config, added to the repository's own, which run
    whatever git is called from."""
    python = shlex.quote(sys.executable)
    ref = (f'case "$1" in committed) l=$(cat); case "$l" in *refs/heads/*|*refs/remotes/*) '
           f"printf '%s\\n' \"$l\" | {python} -P -m js.board_hook ref >/dev/null 2>&1;; esac;; esac; :")
    push = f'[ "$1" = "$2" ] && {python} -P -m js.board_hook push "$2" >/dev/null 2>&1; :'
    # A new working tree (`git worktree add`, `git clone`) checks out from no commit.
    own = f'[ "$1" = {"0" * 40} ] && {python} -P -m js.board_hook own </dev/null >/dev/null 2>&1; :'
    try:
        base = int(os.environ.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        base = 0
    pairs = [("hook.jsboardref.event", "reference-transaction"), ("hook.jsboardref.command", ref),
             ("hook.jsboardpush.event", "pre-push"), ("hook.jsboardpush.command", push),
             ("hook.jsboardown.event", "post-checkout"), ("hook.jsboardown.command", own)]
    env = {"GIT_CONFIG_COUNT": str(base + len(pairs)), "JS_BOARD": str(seat.room.root),
           "JS_BOARD_SEAT": seat.name, "JS_BOARD_TO": seat.up,
           "JS_BOARD_LIVE": "1" if getattr(seat, "live", False) else "0"}
    for n, (key, value) in enumerate(pairs, base):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
    return env


# How many lines of one kind a digest names.
DIGESTED = 6


def digest(seat: swarm.Agent | None) -> str:
    """What js posted for ``seat`` while it ran, for its result: the model
    and effort it ran on, its git lines, the files it changed outside its own
    places, and the tools it picked up. "" for a seat with no board."""
    if seat is None or seat.up is None:
        return ""
    from .board_watch import OUTSIDE

    kinds: dict[str, list[str]] = {START: [], GIT: [], CHANGED: [], TOOL: []}
    # The changes outside its folder its posts counted but did not name.
    unnamed = 0
    for msg in _logged(seat.room.log, sender=seat.name)[0]:
        if msg.sender != seat.name or msg.kind not in kinds:
            continue
        lines = msg.body.splitlines()
        if msg.kind == CHANGED:
            if lines[0].startswith(f"{OUTSIDE}: "):
                lines = [lines[0].removeprefix(f"{OUTSIDE}: ")]
            elif re.match(rf"\d+ changes {OUTSIDE}, ", lines[0]):
                lines = lines[1:]
                if (more := re.fullmatch(r"and (\d+) more", lines[-1])) is not None:
                    unnamed += int(more[1])
                    lines = lines[:-1]
            else:
                continue
        elif msg.kind == TOOL:
            lines = [line.removeprefix("picked up ").removesuffix(", which it did not start with")
                     for line in lines]
        kinds[msg.kind] += lines
    if not any(kinds.values()):
        return ""

    def listed(lines: list[str], unlisted: int = 0) -> list[str]:
        more = max(0, len(lines) - DIGESTED) + unlisted
        return [f"  {line}" for line in lines[:DIGESTED]] + ([f"  and {more} more"] if more > 0 else [])

    ran = kinds[START][-1].replace("runs on", "ran on", 1) if kinds[START] else ""
    said = [f"{seat.name}'s board" + (f": {ran}." if ran else ":")]
    if kinds[GIT]:
        said += ["git:", *listed(kinds[GIT])]
    if kinds[CHANGED]:
        said += ["changed outside its folder:", *listed(kinds[CHANGED], unnamed)]
    if kinds[TOOL]:
        said.append("picked up: " + ", ".join(kinds[TOOL]))
    return "\n".join(said)


class Pickups:
    """Posts each tool a worker loads through tool discovery, once: a tool it
    did not start with."""

    def __init__(self, seat: swarm.Agent, messages: list[dict], discovery: str) -> None:
        self.seat, self.messages, self.discovery = seat, messages, discovery
        self.seen = 0
        self.posted: set[str] = set()

    def __call__(self) -> None:
        from . import resume_view  # its history_record loads the SDK, which `js say` does without

        messages = self.messages
        results = {m.get("tool_call_id"): str(m.get("content") or "") for m in messages[self.seen:]
                   if m.get("role") == "tool"}
        loads: list[tuple[str, str]] = []
        for message in messages[self.seen:]:
            for call in message.get("tool_calls") or () if message.get("role") == "assistant" else ():
                if ((call.get("function") or {}).get("name") == self.discovery
                        and (load := resume_view.call_args(call)[1].get("load"))):
                    loads.append((str(load), call.get("id")))
        self.seen = len(messages)
        for load, call_id in loads:
            if load in self.posted or results.get(call_id, "").lstrip().startswith("ERROR"):
                continue
            self.posted.add(load)
            post(self.seat, f"picked up {load}, which it did not start with", TOOL, deliver=False)


# -- the board log ---------------------------------------------------------------

def grown(log: str | Path, at: int) -> tuple[bytes, int]:
    """The whole lines ``log`` holds from byte ``at`` on, and where the next
    read starts: a line still being written is left for it, and a log that was
    cut short is read from its start."""
    try:
        size = os.stat(log).st_size
        if size == at:
            return b"", at
        if size < at:
            at = 0
        with open(log, "rb") as f:
            f.seek(at)
            chunk = f.read()
    except OSError:
        return b"", at
    whole = chunk[:chunk.rfind(b"\n") + 1]
    return whole, at + len(whole)


def _logged(log: Path, at: int = 0, sender: str = "") -> tuple[list[swarm.Msg], int]:
    """The messages of a room's log from byte ``at`` on, and where the next
    read starts (`grown`). ``sender`` leaves the lines of others unparsed: a
    room's log is all its workers'."""
    lines, at = grown(log, at)
    found = []
    theirs = f'"from": "{sender}"'.encode() if sender else b""
    for raw in lines.splitlines():
        if theirs not in raw:
            continue
        with contextlib.suppress(ValueError, KeyError):
            found.append(swarm.Msg.loads(raw.decode("utf-8", "replace")))
    return found, at


class Recent:
    """The latest messages of one room's log by seat, read as the log grows:
    what the agents pane shows under a worker."""

    KEEP = 12

    def __init__(self) -> None:
        self.at: dict[Path, int] = {}
        self.by_seat: dict[tuple[Path, str], list[swarm.Msg]] = {}

    def of(self, seat: swarm.Agent | None) -> list[swarm.Msg]:
        """``seat``'s board: what it posted and what was said to it, oldest first."""
        if seat is None:
            return []
        root = seat.room.root
        messages, self.at[root] = _logged(seat.room.log, self.at.get(root, 0))
        for msg in messages:
            for name in {msg.sender, msg.to}:
                kept = self.by_seat.setdefault((root, name), [])
                kept.append(msg)
                del kept[:-self.KEEP]
        return list(self.by_seat.get((root, seat.name), ()))


class Received:
    """The newest message one seat received from each sender, read as its
    room's log grows: what the REPL's board panel shows of the main agent's
    seat. A message counts when it was dropped in the seat's inbox, or when
    it is a worker's `RESULT` line, whose result reaches the seat's agent
    with its task's, or a post or question for the owner, who has no inbox.
    Reading the log takes nothing from the inbox."""

    def __init__(self, seat: swarm.Agent) -> None:
        self.seat = seat
        self.at = 0
        self.newest: dict[str, swarm.Msg] = {}

    def counts(self, msg: swarm.Msg) -> bool:
        name = self.seat.name
        if msg.to == OWNER:
            return msg.kind in (POST, ASK)
        if msg.sender == name or msg.to not in (name, swarm.BROADCAST) or msg.kind in swarm.RUNNER_KINDS:
            return False
        return msg.delivered or msg.kind == RESULT

    def read(self) -> bool:
        """Take in what the log gained since the last read; whether the seat
        received anything in it."""
        messages, self.at = _logged(self.seat.room.log, self.at)
        came = {msg.sender: msg for msg in messages if self.counts(msg)}
        self.newest |= came
        return bool(came)


def live_rooms() -> list[tuple[Path, dict]]:
    """The rooms whose main agent's process is alive, newest first, with what its seat file says."""
    found = []
    with contextlib.suppress(OSError):
        for root in boards_dir().iterdir():
            try:
                seat = json.loads((root / MAIN / SEAT_FILE).read_text(encoding="utf-8"))
                os.kill(int(seat["pid"]), 0)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            found.append((root, seat))
    return sorted(found, key=lambda item: float(item[1].get("started") or 0), reverse=True)
