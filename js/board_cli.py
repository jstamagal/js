"""`js board [WHICH]`: the board log, followed live; `js say [TARGET] TEXT`:
a message to a running main agent or one of its subagents (`js.board`)."""
from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
import time
from pathlib import Path

from . import board, messages as msgs, swarm

# How often a followed log is looked at again.
FOLLOW_S = 0.25


def shown(path: Path) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text.startswith(home + "/") else text


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js board", allow_abbrev=False, description=msgs.BOARD_DESCRIPTION.words())
    p.add_argument("which", nargs="?", default="", metavar="WHICH", help=msgs.BOARD_OPT_WHICH.words())
    p.add_argument("-n", "--lines", type=int, default=40, metavar="N", help=msgs.BOARD_OPT_LINES.words())
    p.add_argument("--no-follow", action="store_true", help=msgs.BOARD_OPT_NO_FOLLOW.words())
    return p


def _entries(text: str) -> list[str]:
    """The log's entries: a line and the indented lines under it."""
    entries: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.startswith("    ") and entries:
            entries[-1] += line
        else:
            entries.append(line)
    return entries


# One entry's first line: its time, room, sender, recipient, kind and body.
_HEAD = re.compile(r"^(\S+) (\S+) (\S+) -> (\S+?)(?: (\S+))?: (.*)$", re.S)


def matches(entry: str, which: str) -> bool:
    """Whether ``entry`` is on the board ``which`` names: a room (or the
    start of its name), or a seat that sent or got it."""
    if not which:
        return True
    head = _HEAD.match(entry.partition("\n")[0])
    if head is None:
        return False
    _stamp, room, sender, to, _kind, _body = head.groups()
    return room.startswith(which) or which in (sender, to)


_KIND_STYLE = {"ask": "1;33", "git": "1;35", "changed": "1;31", "tool": "35", "brief": "2", "start": "36"}


def _styled(entry: str, colour: bool) -> str:
    head_line, newline, rest = entry.partition("\n")
    head = _HEAD.match(head_line) if colour else None
    if head is None:
        return entry
    stamp, room, sender, to, kind, body = head.groups()
    kind_text = f" \033[{_KIND_STYLE.get(kind, '0')}m{kind}\033[0m" if kind else ""
    return f"\033[2m{stamp} {room}\033[0m \033[1m{sender}\033[0m -> {to}{kind_text}: {body}{newline}{rest}"


def follow(log: Path, which: str, lines: int, keep: bool, out=sys.stdout) -> int:
    colour = out.isatty() and not os.environ.get("NO_COLOR")
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    at = len(text.encode("utf-8"))
    for entry in [e for e in _entries(text) if matches(e, which)][-lines:] if lines > 0 else []:
        out.write(_styled(entry, colour))
    out.flush()
    if not keep:
        return 0
    partial = ""
    with contextlib.suppress(KeyboardInterrupt):
        while True:
            time.sleep(FOLLOW_S)
            try:
                size = log.stat().st_size
            except OSError:
                continue
            if size < at:
                at = 0
            if size == at:
                continue
            with open(log, "rb") as f:
                f.seek(at)
                chunk = f.read()
            at += len(chunk)
            partial += chunk.decode("utf-8", errors="replace")
            ready, _, partial = partial.rpartition("\n")
            if not ready:
                continue
            for entry in _entries(ready + "\n"):
                if matches(entry, which):
                    out.write(_styled(entry, colour))
            out.flush()
    return 0


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    log = board.log_file()
    if not args.no_follow:
        msgs.warn(msgs.BOARD_FOLLOWING, log=shown(log))
    return follow(log, args.which, args.lines, not args.no_follow)


def say_parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js say", allow_abbrev=False, description=msgs.SAY_DESCRIPTION.words())
    p.add_argument("words", nargs="+", metavar="[TARGET] TEXT", help=msgs.SAY_OPT_WORDS.words())
    p.add_argument("--room", default="", metavar="ROOM", help=msgs.SAY_OPT_ROOM.words())
    return p


def say_main(argv: list[str]) -> int:
    p = say_parser()
    args = p.parse_args(argv)
    rooms = board.live_rooms()
    if args.room:
        rooms = [(root, seat) for root, seat in rooms if root.name.startswith(args.room)]
    if not rooms:
        msgs.warn(msgs.SAY_NO_ROOM, room=args.room) if args.room else msgs.warn(msgs.SAY_NO_RUN)
        return 1
    root = rooms[0][0]
    room = swarm.Room(root)
    members = room.members()
    words = list(args.words)
    target = board.MAIN
    if len(words) > 1 and words[0] in members:
        target = words.pop(0)
    elif len(words) > 1 and words[0] not in members and _looks_like_seat(words[0]):
        msgs.warn(msgs.SAY_NOT_THERE, target=words[0], room=root.name, members=", ".join(members))
        return 1
    text = " ".join(words)
    if not text.strip():
        p.error(msgs.SAY_EMPTY.text())
    msg = room.send(board.OWNER, target, text)
    msgs.say(msgs.SAY_SENT, seq=msg.seq, target=target, room=root.name)
    return 0


_SEAT = re.compile(r"(?:[A-Za-z0-9_-]+\.)?t[1-9][0-9]*(?:\.[1-9][0-9]*)?")


def _looks_like_seat(word: str) -> bool:
    """A word that names a seat rather than starts the message: `main` or a
    task handle, after a swarm agent's name on a swarm's bus."""
    return word == board.MAIN or bool(_SEAT.fullmatch(word))
