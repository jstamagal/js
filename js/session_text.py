"""The readable `.txt` transcript beside each session `.jsonl`.

The `.jsonl` is the record; the `.txt` is brought in step with it when a message, a turn
or a title is written, so the two stay in step while SESSION_TEXT_AUTO_REFRESH
is on (the default). Its shape is fixed so ripgrep and head work on it:

    agent: defaultagent   dir: /home/op/js   mode: repl
    models: deepseek-v4-flash → xiaomi/mimo-v2.6-pro (#0031)
    started: 2026-09-29 08:02   last: 2026-09-29 11:40   turns: 41
    branched-from: -

    #0001 08:02 you  APE
    #0015 08:31 tool:shell  look at the spill file  $ wc -lc result.txt  → exit 0, 91984B
    #0016 08:32 ape  the file has no real newlines

Four header lines and a blank line, then one line per message, numbered by the
message's position among the message records of the `.jsonl`; a multi-line
message continues on indented lines. An assistant message that calls tools is
not a line of its own: its text labels each of its calls, and each tool result
is one line with the tool's name, that label, the call's first line, and the
result's exit code and size. Tool output is only in the `.jsonl`, at the same
message number. A message a later rollback took back out of the conversation
(an aborted turn, results cleared by compaction and written again) is not
shown; compaction itself removes nothing from the `.txt`.

Each file's parse is kept in memory (`current`), so a write reads only the
records appended since the last one. It is also what js asks for a chat's
title, stamps and marks. A long chat opened again goes on from the `.txt` it
has, once that is seen to be js's own and the chat's (`_txt_of`,
`_Transcript.go_on`), and makes rows for its last messages and what is new only.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import os
import re
import sqlite3
import sys
import threading
import time
import zlib
from array import array
from collections import OrderedDict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from . import (
    archive,
    atomic,
    history_record,
    loading,
    memory,
    session_index,
    session_store,
    settings,
)
from .text_bytes import byte_size, elide, well_formed
from .toolkit import outcome as _outcomes

USER = "you"
ASSISTANT = "ape"


_INDENT = " " * 12
_START_FIELDS = ("agent", "cwd", "caller_key", "job_id", "model", "mode")
_HEADING_WIDTH = 200
_ARG_WIDTH = 200


def _operator_lines(lines: list[str]) -> list[str]:
    """A user message's lines without the blocks js wrote into it
    (`memory.HARNESS_USER_TAGS`)."""
    opens = memory.HARNESS_USER_PREFIXES
    if not any([line.lstrip().startswith(opens) for line in lines]):
        return lines
    closes = tuple(f"</{tag}>" for tag in memory.HARNESS_USER_TAGS)
    kept = []
    closing = None
    for line in lines:
        remaining = line
        while remaining:
            if closing is None:
                text = remaining.lstrip()
                for opening, end_tag in zip(opens, closes, strict=True):
                    if text.startswith(opening):
                        closing = end_tag
                        remaining = text[len(opening):]
                        break
                else:
                    kept.append(remaining)
                    break
            end = remaining.find(closing)
            if end < 0:
                break
            remaining = remaining[end + len(closing):]
            closing = None
    return kept


_CACHED_FILES = 64

# A chat of more bytes goes on from the `.txt` it has: with less, making the
# rows is as quick as comparing. So many of its last messages are compared.
_LONG = 1 << 20
_COMPARED = 64
_ROW = re.compile(rb"\n#(\d+) ")
_LAST = re.compile(rb"   last: \S+(?: \d\d:\d\d)?   ")


def _timestamp(value: Any) -> float | None:
    """``value`` as a record time, or None when it is not one a clock can
    show: not a number, a bool, NaN or infinite, or out of datetime's range
    (milliseconds by mistake, 1e20). One bad record must not poison the file."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        datetime.fromtimestamp(value)
    except (ValueError, OverflowError, OSError):
        return None
    return value


def _clock(ts: float | None) -> str:
    return _minute(int(ts // 60)) if ts is not None else "--:--"


@functools.lru_cache(maxsize=256)
def _minute(at: int) -> str:
    return time.strftime("%H:%M", time.localtime(at * 60))


def _day(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts is not None else "-"


def _lines(text: str) -> list[str]:
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return [line for line in map(str.rstrip, text.split("\n")) if line]


def _first_line(text: str) -> str:
    """The first of the `_lines` of ``text``, "" without one."""
    if "\n" not in text and "\r" not in text:
        return text.rstrip()
    return next(iter(_lines(text)), "")


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts = []
    for part in content:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif isinstance(part, dict) and part.get("type"):
            parts.append(f"[{part['type']}]")
        elif isinstance(part, str):
            parts.append(part)
    return "\n".join(parts)


def _call_line(arguments: Any) -> str:
    """The first line of a call with ``arguments`` (`_arguments`): `$ command`
    for a command, else its scalar arguments."""
    if isinstance(arguments, str):
        return _first_line(arguments)[:_ARG_WIDTH]
    if not isinstance(arguments, dict):
        return ""
    command = arguments.get("command")
    if isinstance(command, str) and command.strip():
        return elide("$ " + _first_line(command), _ARG_WIDTH)
    pairs = []
    for key, value in arguments.items():
        if isinstance(value, (str, int, float)):
            if line := _first_line(str(value)):
                pairs.append(f"{key}={line}")
        elif isinstance(value, list) and value and isinstance(value[0], str):
            pairs.append(f"{key}={_first_line(value[0])}")
    return elide(" ".join(pairs), _ARG_WIDTH)


def _calls(message: dict) -> list[dict]:
    calls = message.get("tool_calls")
    return [call for call in calls if isinstance(call, dict) and isinstance(call.get("function"), dict)] if isinstance(calls, list) else []


def _arguments(arguments: Any) -> Any:
    """A call's arguments, parsed when they are JSON text: well-formed, as
    the record is (`_Transcript.read`), since the text can spell half an emoji."""
    if isinstance(arguments, str):
        try:
            parsed = session_store.loads(arguments)
        except ValueError:
            return arguments
        return _well_formed(parsed) if "\\u" in arguments else parsed
    return arguments


@functools.lru_cache(maxsize=256)
def _runs_commands(name: str) -> bool:
    from .toolkit.tool_screen import declared

    return declared(name).result == "command"


def _outcome(name: str, content: Any, script: str = "") -> str:
    text = _content_text(content)
    size = f"{len(text) if text.isascii() else byte_size(text)}B"
    if _runs_commands(name) and (finished := _outcomes.shell_exit(text)) is not None:
        if finished[0] != 0:
            answered = _outcomes.of_text(text, False, command=True, script=script)
            if answered.state == _outcomes.NO:
                return f"{answered.words}, {size}"
        return f"exit {finished[0]}, {size}"
    if text.lstrip().startswith("ERROR"):
        return f"error, {size}"
    return size


@dataclass(slots=True)
class _Call:
    name: str
    label: str
    line: str
    rest: list[str] = field(default_factory=list)
    model: str | None = None
    # The assistant message that made the call: its number and its text.
    said: tuple[int, str] | None = None
    script: str = ""    # the command a command call ran


@dataclass(slots=True)
class Row:
    """One message as the transcript shows it.

    `lines` is a user, assistant or system message's text, one entry per
    non-blank line, held as the one string `text`. A tool row is the result of one call: `label` is the first
    line of the text the model wrote alongside the call, `lines` the rest of
    that text, `call` the call's first line and `outcome` its exit and size.
    `model` is the stamp of the assistant message that wrote the row."""

    number: int
    role: str
    ts: float | None
    who: str
    text: str = ""
    label: str = ""
    call: str = ""
    outcome: str = ""
    model: str | None = None
    # The message record's id: what a branch at this row splits at.
    id: str | None = None
    # A tool row's call's assistant message: its number and its text.
    said: tuple[int, str] | None = None
    # The user wrote it, not js or another agent, and it opened a turn.
    typed: bool = False
    turn: bool = False

    @property
    def lines(self) -> list[str]:
        return self.text.split("\n") if self.text or self.role != "tool" else []

    def first(self) -> str:
        """The row's first line in the `.txt`."""
        if self.role != "tool":
            return self.lines[0]
        parts = [part for part in (self.label, self.call) if part]
        parts.append(f"→ {self.outcome}")
        return "  ".join(parts)

    def rest(self) -> list[str]:
        return self.lines if self.role == "tool" else self.lines[1:]

    def txt(self) -> str:
        """The row's lines in the `.txt`."""
        head = f"#{self.number:04d} {_clock(self.ts)} {self.who}  {self.first()}".rstrip()
        return "".join([head, "\n", *(f"{_INDENT}{line}\n" for line in self.rest())])

    def heading(self) -> str:
        """What a list of messages shows for the row: the text's first line;
        for a tool row the model's accompanying text, else the call's first line."""
        if self.role == "tool":
            return self.label or self.call
        return self.lines[0]

    def searchable(self) -> str:
        """The row's text for search, on one line: what the operator and the
        model wrote, and for a tool row its label and call. Never tool output."""
        if self.role == "tool":
            words = [self.label, *self.lines, self.call]
        elif self.role in ("user", "assistant"):
            words = self.lines
        else:
            return ""
        return " ".join(word for word in words if word)


def stamp_model(stamp: Any) -> str | None:
    """The model a reply's ``stamp`` names, None when it is no stamp."""
    model = stamp.get("model") if isinstance(stamp, dict) else None
    return model if isinstance(model, str) and model else None


@dataclass
class _Transcript:
    # Where the last line taken in ends in the session file.
    offset: int = 0
    last_agent: str | None = None
    cwd: str | None = None
    mode: str | None = None
    command: list[str] | None = None
    parent: str | None = None
    branch: dict | None = None
    title: str | None = None
    last_title: dict | None = None    # its record
    # Whether js wrote the title, not the user, and how many messages the user
    # had written by then.
    title_auto: bool = False
    titled_at: int = 0
    first_model: str | None = None
    last_stamp: dict | None = None
    models: list[tuple[str, int]] = field(default_factory=list)
    # The first start record, and the marks js keeps notes in, in file order
    # (`js.memory` reads them): all but the rollbacks, compactions and events.
    first_start: dict | None = None
    marks: list[str] = field(default_factory=list)
    # What the last start record says, as `js session --json` reports it, and
    # how many turns the file holds, rolled back or not.
    start: dict | None = None
    user_records: int = 0
    # When the run the next records are from began, if a person started it.
    # Before js recorded that, a REPL was such a run and another is not known
    # to be one. A message from before then is only written again.
    by_hand: float | None = None
    # When a person last typed in the chat, undone since or not; 0 for never.
    typed_ts: float = 0.0
    # The numbers of the messages the conversation no longer holds.
    taken_out: set[int] = field(default_factory=set)
    first_ts: float | None = None
    started_ts: float | None = None
    last_ts: float | None = None
    count: int = 0
    # Message number -> row, for the messages the conversation still holds, in
    # order. A row does not change once it is made.
    entries: dict[int, Row] = field(default_factory=dict)
    # How many of them opened a turn.
    turns: int = 0
    # The numbers of the messages the conversation still holds that the user wrote.
    typed: set[int] = field(default_factory=set)
    # When each message was written and where its line starts in the session
    # file, by its number less one.
    times: list[float | None] = field(default_factory=list)
    starts: array[int] = field(default_factory=lambda: array("q"))
    # The last message the `.txt` shows (`_Parsed.show`), 0 when it shows some that are gone.
    shown_to: int = 0
    # Up to the message numbered `base` there are no rows, only their lines in
    # the `.txt` (`go_on`); `lost` once a mark takes one of those out and leaves
    # a later one of them, or a result comes for a call that is not found.
    # `recent` holds the last messages while a chat is read without rows, None
    # for one read with them.
    base: int = 0
    # How many messages there were when one was last taken out.
    cut_at: int = 0
    lost: bool = False
    recent: deque[tuple] | None = None
    # The session file, while it is read.
    file: IO[bytes] | None = None
    # The replayed history as `js.memory` rebuilds it, with one light dict per
    # message record replay reads: `_entry` is its message number, `_stamp` a
    # reply's stamp, `_agent` the agent that wrote it, `_turn` what its row
    # says. Marks rewrite it through `memory.rewrite_history`, and the entries
    # that takes out are superseded. Runs the old writer appended twice stay in
    # it: replay undoes those (`memory._Reappends`) over the whole file.
    replay: list[dict] = field(default_factory=list)
    # What each compaction summarized, oldest first (`memory.rewrite_history`).
    compacted: list[list[dict]] = field(default_factory=list)
    calls: dict[str, _Call] = field(default_factory=dict)
    # The records `toolkit.task_records` reads: the starts, what the `task`
    # calls and the reminders of their jobs say, and the events of subagents.
    tasks: list[dict] = field(default_factory=list)
    task_calls: set[str] = field(default_factory=set)
    # The ids of the tool calls in `replay`, and whether one came a second time.
    call_ids: set[str] = field(default_factory=set)
    repeats: bool = False
    # Record id -> message number, for naming a branch point by its number;
    # None for a record that is no message. `leaf` is the last path record's
    # (`session_store.on_path`).
    numbers: dict[str, int | None] = field(default_factory=dict)
    leaf: str | None = None

    def _mark(self, marker: str) -> None:
        held = len(self.replay)
        dropped = memory.rewrite_history(self.replay, marker, self.compacted)
        if dropped is not None:
            numbers = [light["_entry"] for light in dropped if "_entry" in light]
            for number in numbers:
                self.entries.pop(number, None)
                self.typed.discard(number)
                self.taken_out.add(number)
            for light in dropped:
                self.turns -= light.get("_turn", False)
            if numbers:
                self.cut_at, self.shown_to, first = self.count, 0, min(numbers)
                if first <= self.base:
                    self.lost = self.lost or not self.taken_out.issuperset(range(first, self.base + 1))
                    self.base = first - 1
            if dropped or len(self.replay) != held:
                self.call_ids = {call_id for light in self.replay for call_id in memory.tool_call_ids(light)}
        if (agent := memory.recorded_agent(marker)) is not None:
            self._agent(agent)
        if not marker.startswith((*memory.REWRITING_MARKS, memory.EVENT_MARK)):
            self.marks.append(marker)

    def reply_stamp(self) -> dict | None:
        """The stamp of the newest reply in the replayed history that has one."""
        return next((light["_stamp"] for light in reversed(self.replay) if "_stamp" in light), None)

    def replying_agent(self) -> str | None:
        """The agent that wrote the newest reply in the replayed history."""
        return next((light["_agent"] for light in reversed(self.replay) if "_agent" in light), None)

    def read(self, stream: IO[bytes], found: list[dict] | None = None, lost: memory.Lost | None = None) -> None:
        """Take in the records of ``stream`` from `offset` on; ``found`` gets
        each that replay reads, as the file holds it, ``lost`` the others."""
        raw, self.file = None, stream

        def mend(record: dict) -> dict:
            # A lone surrogate (surrogateescape tool output, half an emoji
            # pair) is read as `?`: neither the `.txt` nor sqlite takes one. A
            # mark keeps its own, which may name a file.
            nonlocal raw
            raw = record
            return record if record.get("kind") == "mark" else _well_formed(record)

        for end, line, record in session_store.records(stream, self.offset, mend):
            if record is not None and self.feed(record):
                if found is not None:
                    found.append(record if raw is None else raw)
            elif lost is not None:
                lost.add(end, line, record)
            raw, self.offset = None, end
        self.file = None

    def feed(self, record: dict[str, Any]) -> bool:
        """Take in ``record``. Whether replay reads it (`memory.replays`)."""
        kind = record.get("kind")
        if kind != "message":
            if isinstance(record_id := record.get("id"), str):
                self.numbers.setdefault(record_id)
                if kind == "mark":
                    self.leaf = record_id
            if kind == "tags":
                # Older sessions hold `tags` records written after the session
                # ended; their time is not the session's.
                return False
        ts = record.get("ts")
        if type(ts) is not float or not 0.0 < ts < 4294967296.0:
            ts = _timestamp(ts)
        if ts is not None:
            if self.last_ts is None:
                self.first_ts = self.last_ts = ts
            elif ts > self.last_ts:
                self.last_ts = ts
            elif ts < self.first_ts:
                self.first_ts = ts
        if kind == "message" or kind == "mark":
            replayed = memory.replays(record)
            if kind == "mark":
                if replayed and isinstance(record.get("marker"), str):
                    self._mark(record["marker"])
                    if record["marker"].startswith(memory.EVENT_MARK + '{"kind":"task_'):
                        self.tasks.append(record)
            elif replayed or isinstance(record.get("message"), dict):
                self._message(record["message"], ts, record, replayed)
            return replayed
        if kind == "session_metadata":
            self._metadata(record)
        elif kind == "model_switch":
            self._switched(record.get("stamp"))
        elif kind == "title" and isinstance(record.get("title"), str):
            self.title, self.last_title = record["title"], record
            self.title_auto, self.titled_at = record.get("auto") is True, len(self.typed)
        elif kind is None and record.get("role") in {"user", "assistant", "tool", "system"}:
            # Sessions predating the record envelope stored bare messages.
            self._message(record, None, record, False)
        return False

    def _switched(self, stamp: Any) -> None:
        """The chat goes on on the model of ``stamp``."""
        if stamp_model(stamp) is not None:
            self.last_stamp = dict(stamp)

    def _agent(self, mark: dict) -> None:
        """The chat goes on as another agent (`memory.agent_marks`)."""
        if isinstance(mark.get("agent"), str):
            self.last_agent = mark["agent"]
            if self.start is not None:
                self.start["agent"] = mark["agent"]
        self._switched(mark.get("stamp"))

    def _metadata(self, record: dict) -> None:
        self.tasks.append(record)
        self.start = {key: record.get(key) for key in _START_FIELDS}
        by_hand = record.get("by_hand", record.get("mode") == "repl") is True
        self.by_hand = _timestamp(record.get("ts")) if by_hand else None
        if self.first_start is None:
            self.first_start = record
        if self.started_ts is None:
            self.started_ts = _timestamp(record.get("ts"))
        if isinstance(record.get("agent"), str):
            self.last_agent = record["agent"]
        if self.cwd is None and isinstance(record.get("cwd"), str):
            self.cwd = record["cwd"]
        if self.mode is None and isinstance(record.get("mode"), str):
            self.mode = record["mode"]
        if self.command is None and isinstance(record.get("command"), list):
            self.command = [str(part) for part in record["command"]]
        if self.parent is None and isinstance(record.get("parent_session"), str):
            self.parent = str(session_store.linked_file(record["parent_session"]))
        if isinstance(record.get("model"), str) and record["model"]:
            started = {"model": record["model"]}
            if isinstance(record.get("provider"), str) and record["provider"]:
                started["provider"] = record["provider"]
            # Opened on the model it was on, a chat keeps the effort and the role of its stamp.
            if self.last_stamp is None or any(self.last_stamp.get(key) != started.get(key) for key in ("model", "provider")):
                self.last_stamp = started
            if self.first_model is None:
                self.first_model = record["model"]
        if self.branch is None and session_store.branch_parent(record) is not None:
            self.branch = record

    def _branch_point(self) -> tuple[str, int | None] | None:
        """The parent session of a branch and the number of the message it
        split at, as this file numbers it."""
        parent = session_store.branch_parent(self.branch) if self.branch is not None else None
        if parent is None:
            return None
        session, point = parent
        number = point if isinstance(point, int) else self.numbers.get(point) if isinstance(point, str) else None
        return session, number

    def _branched(self) -> str | None:
        parent = self._branch_point()
        if parent is None:
            return None
        session, number = parent
        label = session_store.display_name(Path(session))
        return f"{label} {session_store.point_label(number)}" if number is not None else label

    def _message(self, message: dict, ts: float | None, record: dict, replayed: bool) -> None:
        """Take in ``message``, which ``record`` holds or is."""
        self.count = number = self.count + 1
        self.times.append(ts)
        self.starts.append(self.offset)
        record_id = record.get("id")
        if isinstance(record_id, str):
            self.numbers[record_id] = number
            self.leaf = record_id
        else:
            record_id = None
        role = message.get("role")
        model, calls = None, []
        light: dict[str, Any] = {"role": role, "_entry": number}
        if role == "tool":
            light["tool_call_id"] = call_id = message.get("tool_call_id")
            if self.task_calls and call_id in self.task_calls:
                self.tasks.append(record)
            if self.base and str(call_id) not in self.calls:
                self.lost = self.lost or not self._recall(call_id)
        elif role == "assistant":
            if "kind" in record and (stamp := self._stamp(record.get("stamp"), number)) is not None:
                light["_stamp"] = stamp
                model = stamp["model"]
            if self.last_agent is not None:
                light["_agent"] = self.last_agent
            if calls := _calls(message):
                light["tool_calls"] = asked = []
                for call in calls:
                    call_id, name = call.get("id"), call["function"].get("name", "")
                    asked.append({"id": call_id, "function": {"name": name}})
                    if not call_id or not isinstance(call_id, str):
                        continue
                    if replayed:
                        self.repeats = self.repeats or call_id in self.call_ids
                        self.call_ids.add(call_id)
                    if name == "task":
                        self.task_calls.add(call_id)
                        self.tasks.append(record)
        elif role == "user":
            text = _content_text(message.get("content"))
            # Before js named an author, its own message was a reminder alone. A
            # prompt with no text (an image) is the user's.
            typed = history_record.author(message) is None and (
                "<" not in text or not (lines := _lines(text)) or bool(_operator_lines(lines)))
            light["_turn"] = turn = typed and history_record.opens_turn(message)
            if memory.user_wrote(message) is not None:
                light["_typed"] = True
            if typed:
                self.typed.add(number)
                if None not in (self.by_hand, ts) and ts >= self.by_hand:
                    self.typed_ts = max(self.typed_ts, ts)
            self.user_records += turn
            self.turns += turn
            if "Background task" in text:
                self.tasks.append(record)
        if replayed:
            self.replay.append(light)
        if self.recent is None:
            self._row(light, message, ts, record_id, model, calls)
        else:
            self.recent.append((light, message, ts, record_id, model, calls))

    def _recall(self, call_id: Any) -> bool:
        """Read the message again that made the call ``call_id``, one up to
        `base`, for the row of another result; False when there is none."""
        light = next((light for light in reversed(self.replay) if call_id in memory.tool_call_ids(light)), None)
        if light is None:
            return False
        start, end = self.starts[light["_entry"] - 1:light["_entry"] + 1]
        message = _well_formed(session_store.loads(os.pread(self.file.fileno(), end - start, start).partition(b"\n")[0]))["message"]
        self._row(light, message, None, None, light.get("_stamp", {}).get("model"),
                  _calls(message))
        return True

    def _row(self, light: dict, message: dict, ts: float | None, record_id: str | None, model: str | None,
             calls: list[dict]) -> None:
        """Make the row of ``message``, or what the rows of its ``calls`` will say."""
        number, role = light["_entry"], light["role"]
        if role == "user":
            text = "\n".join(_lines(_content_text(message.get("content"))))
            self.entries[number] = Row(number, role, ts, USER, text, id=record_id, typed=number in self.typed, turn=light["_turn"])
        elif role == "assistant":
            lines = _lines(_content_text(history_record.said(message)))
            if not calls:
                if lines:
                    self.entries[number] = Row(number, role, ts, ASSISTANT, "\n".join(lines), model=model, id=record_id)
                return
            said = number, "\n".join(lines)
            for index, call in enumerate(calls):
                function = call["function"]
                arguments = _arguments(function.get("arguments"))
                command = arguments.get("command") if isinstance(arguments, dict) else None
                self.calls[str(call.get("id"))] = _Call(
                    str(function.get("name") or "?"),
                    lines[0] if lines else "",
                    _call_line(arguments),
                    lines[1:] if index == 0 else [],
                    model,
                    said,
                    command if isinstance(command, str) else "",
                )
        elif role == "tool":
            # It stays: a result rolled back and written again (`microcompact`) answers it too.
            call = self.calls.get(str(message.get("tool_call_id")))
            name = call.name if call else str(message.get("name") or "?")
            self.entries[number] = Row(
                number, role, ts, sys.intern(f"tool:{name}"), "\n".join(call.rest) if call else "",
                label=call.label if call else "", call=call.line if call else "",
                outcome=_outcome(name, message.get("content"), call.script if call else ""), model=call.model if call else None,
                said=call.said if call else None, id=record_id)
        elif role == "system":
            text = "\n".join(_lines(_content_text(message.get("content"))))
            self.entries[number] = Row(number, role, ts, "system", text, id=record_id)

    def go_on(self, text: bytes) -> bool:
        """After a read without rows, go on from ``text``, the chat's `.txt`.
        False when it is not this chat's as it is now: its header but for the
        time of the last record, or the lines of the last messages, which bear
        their numbers, differ, or it has one the conversation no longer holds."""
        recent, self.recent = self.recent, None
        head, blank, shown = text.partition(b"\n\n")
        if _LAST.sub(b"", head + blank) != _LAST.sub(b"", self.head()):
            return False
        # A result whose call is not among them cannot be made here.
        for made in itertools.dropwhile(lambda made: made[0]["role"] == "tool", recent):
            self._row(*made)
        for number in self.taken_out.intersection(self.entries):
            del self.entries[number]
        ends = self.body()
        if not ends or not shown.endswith(b"\n" + ends) or (
                self.taken_out and not self.taken_out.isdisjoint(map(int, _ROW.findall(text)))):
            return False
        self.shown_to, self.base = self.count, next(iter(self.entries)) - 1
        return True

    def _stamp(self, stamp: Any, number: int) -> dict | None:
        model = stamp_model(stamp)
        if model is None:
            return None
        if stamp == self.last_stamp:
            stamp = self.last_stamp  # one dict for a stretch of replies
        self.last_stamp = stamp
        if not self.models or self.models[-1][0] != model:
            self.models.append((model, number))
        return stamp

    def rows(self, after: int = 0) -> list[Row]:
        """The rows of the messages numbered above ``after``; of a chat that
        went on from its `.txt`, none up to `base` (`_Parsed.make_rows`)."""
        if not after:
            return list(self.entries.values())
        return list(itertools.takewhile(lambda row: row.number > after, reversed(self.entries.values())))[::-1]

    def replayed(self) -> list[int]:
        """The numbers of the messages the user wrote that are in the history
        now: before a reset, a rollback or a compaction there are more."""
        return [light["_entry"] for light in self.replay if "_typed" in light]

    def prose(self) -> list[tuple[str, str]]:
        """What the user and the model wrote, as (role, text) in order: no
        tool call or result, and nothing js wrote. The model's text includes
        what it wrote beside tool calls, answered or not."""
        said: dict[int, tuple[str, str]] = {}
        # A copy: the chat is read here while a thread takes in its next records.
        for row in self.rows():
            if row.typed:
                said[row.number] = "user", "\n".join(_operator_lines(row.lines))
            elif row.role == "assistant":
                said[row.number] = "assistant", row.text
            elif row.said is not None:
                said[row.said[0]] = "assistant", row.said[1]
        said.update((call.said[0], ("assistant", call.said[1])) for call in list(self.calls.values())
                    if call.said is not None and call.said[0] not in self.taken_out)
        return [(role, text) for _number, (role, text) in sorted(said.items()) if text.strip("\n")]

    def header(self) -> list[str]:
        if self.models:
            chain = [self.models[0][0], *(f"{model} (#{number:04d})" for model, number in self.models[1:])]
            models = " → ".join(chain)
        else:
            models = self.first_model or "-"
        started = self.started_ts if self.started_ts is not None else self.first_ts
        return [
            f"agent: {self.last_agent or '-'}   dir: {self.cwd or '-'}   mode: {self.mode or '-'}",
            f"models: {models}",
            f"started: {_day(started)}   last: {_day(self.last_ts)}   turns: {self.turns}",
            f"branched-from: {self._branched() or '-'}",
            "",
        ]

    def head(self) -> bytes:
        """The `.txt` up to its first row."""
        return "\n".join([*self.header(), ""]).encode()

    def body(self, after: int = 0) -> bytes:
        """The rows' lines in the `.txt`, of the messages numbered above ``after``."""
        return "".join([row.txt() for row in self.rows(after)]).encode()

    def text(self) -> bytes:
        """The `.txt`."""
        return self.head() + self.body()

    def summary(self, before: dict[str, Any] | None = None) -> dict[str, Any]:
        """What the session catalog keeps for the session: where and how it
        started, its size in turns and calls, and its model stamps. ``before``
        is an earlier one, for what the messages up to `base` add to it."""
        rows = self.rows()
        final = next((row for row in reversed(rows) if row.role == "assistant"), None)
        parent = self._branch_point()
        models = [model for model, _ in self.models] or ([self.first_model] if self.first_model else [])
        return {
            "agent": self.last_agent,
            "cwd": self.cwd,
            "mode": self.mode,
            "command": self.command,
            "title": self.title,
            "parent": self.parent,
            "branch_of": parent[0] if parent else None,
            "branch_point": parent[1] if parent else None,
            "started": self.started_ts if self.started_ts is not None else self.first_ts,
            "last": self.last_ts,
            "turns": self.turns,
            "messages": len(rows),
            "tool_calls": sum(1 for row in rows if row.role == "tool"),
            "replied": any(row.role in ("assistant", "tool") for row in rows),
            "final_len": len(final.text) if final is not None else before["final_len"] if before else 0,
            "models": models,
            "model_changes": [[model, number] for model, number in self.models],
            "last_stamp": self.last_stamp,
            "preview": list(self.preview(before["preview"] if before else ("", ""))),
            "start": self.start,
            "user_records": self.user_records,
        }

    def preview(self, before: Sequence[str] = ("", "")) -> tuple[str, str]:
        """What the picker shows under the highlighted session: the operator's
        last text without the blocks js wrote into it, and the agent's last
        status line (one that begins with SESSION_STATUS_MARK), else the last
        line of its last text. Each on one line, cut to `_HEADING_WIDTH`; that
        of ``before``, what it was up to `base`, when there is none."""
        prose = self.prose()
        user = next((text for role, text in reversed(prose) if role == "user"), "")
        said = [text for role, text in prose if role == "assistant"]
        mark = settings.live_value("SESSION_STATUS_MARK")
        marked = [text for text in said if mark in text] if mark else []
        pinned = next((line for text in reversed(marked) for line in reversed(text.split("\n"))
                       if line.lstrip().startswith(mark)), None)
        if pinned is None and mark and before[1].startswith(mark):
            pinned = before[1]
        agent = pinned if pinned is not None else (said[-1].rpartition("\n")[2] if said else before[1])
        return " ".join((user or before[0]).split())[:_HEADING_WIDTH], " ".join(agent.split())[:_HEADING_WIDTH]

    def message_rows(self) -> list[list[Any]]:
        """[number, ts, who, heading, record id] of every row, for the
        picker's message list; the heading cut to `_HEADING_WIDTH`."""
        return [[row.number, row.ts, row.who, row.heading()[:_HEADING_WIDTH], row.id] for row in self.rows()]

    def search_lines(self) -> list[tuple[int, str, float | None, str]]:
        """(number, who, ts, text) for every row search reads, in order; the
        `/name` title first, as number 0."""
        lines: list[tuple[int, str, float | None, str]] = [(0, "name", None, self.title)] if self.title else []
        for row in self.rows():
            text = row.searchable()
            if text:
                lines.append((row.number, row.who, row.ts, text))
        return lines


def parse(session_file: Path) -> _Transcript:
    """The whole of `session_file`, live or rotated, parsed from the start."""
    transcript = _Transcript()
    with archive.open_read(session_file, binary=True) as stream:
        transcript.read(stream)
    return transcript


def _well_formed(value: Any) -> Any:
    """``value`` with each lone surrogate in its strings replaced by `?`."""
    if isinstance(value, str):
        return well_formed(value)
    if isinstance(value, dict):
        return {_well_formed(key): _well_formed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_well_formed(item) for item in value]
    return value


# Counts up when a row's lines in the `.txt` are written another way: the ones
# there are then made anew.
_TXT_FORMAT = 1


def _up_to(rows: bytes, number: int) -> bytes:
    """The lines of the messages up to ``number`` in ``rows``, which are in
    order and each start with their number."""
    end = len(rows)
    while end:
        row = rows.rfind(b"\n#", 0, end - 1) + 1
        if int(rows[row + 1:rows.index(b" ", row)]) <= number:
            break
        end = row
    return rows[:end]


@dataclass
class _Parsed:
    """A session file's kept parse: which file it read, and how much of it the
    `.txt` and the index show."""

    file: tuple[int, int] | None = None     # device, inode
    size: int = 0       # with a last line that is not whole yet
    mtime_ns: int = 0
    written: int | None = None
    indexed: int | None = None
    # The `.txt` as `show` left it: its inode, its size, that of its head, and
    # the checksum of its rows. The nanoseconds of its time are that checksum,
    # by which one that something else changed, or an older js wrote, is known.
    text: tuple[int, int, int, int] | None = None
    transcript: _Transcript = field(default_factory=_Transcript)
    lock: threading.RLock = field(default_factory=threading.RLock)

    def catch_up(self, session_file: Path, *, opening: bool = False) -> None:
        """Read what was appended since the last time, up to the last whole
        line. ``opening`` keeps the records of a first reading for the chat's
        history (`handed_over`)."""
        global _handed
        text = None
        info = os.stat(session_file)
        if self.file != (info.st_dev, info.st_ino) or info.st_size < self.transcript.offset:
            self.file = info.st_dev, info.st_ino
            self.written = self.indexed = None
            self.transcript = _Transcript()
        self.mtime_ns = info.st_mtime_ns
        if info.st_size != self.transcript.offset:
            found, lost = [] if opening and not self.transcript.offset else None, memory.Lost()
            if not self.transcript.offset and info.st_size > _LONG:
                if (text := self.shown_before(session_file)) is not None:
                    self.transcript.recent = deque(maxlen=_COMPARED)
            with open(session_file, "rb") as stream, loading.growing():
                self.transcript.read(stream, found, lost)
                if found is not None and self.transcript.offset:
                    session_store.know_ids(session_file, stream, self.transcript.offset, self.transcript.numbers, self.transcript.leaf)
            offset = self.transcript.offset
            # The `.txt` can be from before a line was damaged.
            if text is not None and (lost or not self.transcript.go_on(text)) or self.transcript.lost:
                self.make_rows(session_file)
            if found is not None:
                _handed = self.transcript, found, lost, offset
        self.size = max(info.st_size, self.transcript.offset)

    def shown_before(self, session_file: Path) -> bytes | None:
        """The chat's `.txt` when it is as js left it, else None."""
        with contextlib.suppress(OSError), open(session_store.text_path(session_file), "rb") as stream:
            text, info = stream.read(), os.fstat(stream.fileno())
            head = text.find(b"\n\n") + 2
            seal = zlib.crc32(memoryview(text)[head:], _TXT_FORMAT)
            if info.st_mtime_ns % 10**9 == seal % 10**9:
                self.text = info.st_ino, info.st_size, head, seal
                return text
        return None

    def make_rows(self, session_file: Path) -> None:
        """Read the file again, for the rows of all its messages."""
        self.transcript = _Transcript()
        with open(session_file, "rb") as stream, loading.growing():
            self.transcript.read(stream)
        self.size = max(self.size, self.transcript.offset)

    def show(self, session_file: Path) -> None:
        """Bring the `.txt` in step: the new rows go to its end and its head
        over the old one. It is written whole when it is not as this process
        left it, or when its head's size or an earlier row changed."""
        path, kept = session_store.text_path(session_file), b""
        head, base = self.transcript.head(), self.transcript.base
        with contextlib.suppress(FileNotFoundError), open(path, "r+b") as stream:
            info = os.fstat(stream.fileno())
            if self.text is not None and self.text[:2] == (info.st_ino, info.st_size):
                _, _, old, seal = self.text
                if self.transcript.shown_to and old == len(head):
                    stream.write(head)
                    stream.seek(0, os.SEEK_END)
                    stream.write(added := self.transcript.body(self.transcript.shown_to))
                    stream.flush()
                    self._shown(stream.fileno(), len(head), zlib.crc32(added, seal))
                    return
                if base:
                    stream.seek(old)
                    rows = stream.read()
                    kept = _up_to(rows, base) if zlib.crc32(rows, _TXT_FORMAT) == seal else b""
        if base and not kept:
            self.make_rows(session_file)
            head = self.transcript.head()
        body = kept + self.transcript.body()
        atomic.write(path, head + body)
        self._shown(path, len(head), zlib.crc32(body, _TXT_FORMAT))

    def _shown(self, text: Path | int, head: int, seal: int) -> None:
        second = time.time_ns() // 10**9 * 10**9
        os.utime(text, ns=(second, second + seal % 10**9))
        info = os.stat(text)
        self.text = info.st_ino, info.st_size, head, seal
        self.transcript.shown_to = next(reversed(self.transcript.entries), 0)


# Guards the table only: a chat's own lock covers its parse, so one chat's
# save does not wait for another's. Lock order: never the index's lock
# (`session_index._lock`) under a chat's, which the screen waits for.
_lock = threading.Lock()
_parsed: OrderedDict[str, _Parsed] = OrderedDict()


def _entry(session_file: Path) -> _Parsed:
    key = session_store.file_key(str(session_file))
    with _lock:
        if (parsed := _parsed.get(key)) is None:
            parsed = _parsed[key] = _Parsed()
        _parsed.move_to_end(key)
        while len(_parsed) > _CACHED_FILES:
            _parsed.popitem(last=False)
    return parsed


# The records of the chat `current` read last from its start, up to an offset,
# until its history takes them: opening a chat asks for its marks first.
_handed: tuple[_Transcript, list[dict], memory.Lost, int] | None = None


def handed_over(session_file: Path) -> tuple[list[dict], memory.Lost, int]:
    """The records replay reads that `current` has just found in
    ``session_file``, once, those it cannot read, and the offset they end at;
    none and 0 when it has not."""
    global _handed
    handed, _handed = _handed, None
    if handed is not None:
        transcript, found, lost, offset = handed
        parsed = _entry(session_file)
        with parsed.lock, contextlib.suppress(OSError):
            info = os.stat(session_file)
            if parsed.transcript is transcript and parsed.file == (info.st_dev, info.st_ino) and info.st_size >= offset:
                return found, lost, offset
    return [], memory.Lost(), 0


def forget(session_file: Path, *, text: bool = False) -> None:
    """Let go of the kept parse: the next look at the file reads all of it,
    with ``text`` whatever its `.txt` says (`_Parsed.shown_before`)."""
    if text:
        with contextlib.suppress(OSError):
            os.utime(session_store.text_path(session_file), ns=(0, 0))
    with _lock:
        _parsed.pop(session_store.file_key(str(session_file)), None)


def current(session_file: Path) -> _Transcript:
    """The parse of `session_file` as it is now. A rotated file is read from
    its archive each time; one that is not there reads as empty."""
    parsed = _entry(session_file)
    with parsed.lock:
        try:
            parsed.catch_up(session_file, opening=True)
        except OSError:
            try:
                return parse(session_file)
            except (OSError, EOFError):
                return _Transcript()
        return parsed.transcript


def last_prose(session_file: Path, exchanges: int) -> list[tuple[str, str]]:
    """The `prose` of ``session_file`` from the message on that the user wrote
    ``exchanges`` messages ago, or from an earlier one."""
    chat = current(session_file)
    first = next(iter(sorted(chat.typed)[-exchanges:]), 0)
    if not 0 < first <= chat.base:
        return chat.prose()
    tail = _Transcript(count=first - 1, taken_out=chat.taken_out)
    with open(session_file, "rb") as stream:
        for _, _, record in session_store.records(stream, chat.starts[first - 1], _well_formed):
            if record is not None and record.get("kind") == "message":
                tail.feed(record)
    for number in tail.taken_out.intersection(tail.entries):
        del tail.entries[number]
    return tail.prose()


def title_shown(session_file: Path) -> str | None:
    """The chat's title for a screen that is drawn now: while a thread takes
    in what the chat gained, which in a long one lasts, the title before that."""
    parsed = _entry(session_file)
    if parsed.lock.acquire(blocking=False):
        try:
            parsed.catch_up(session_file)
        except OSError:
            return None
        finally:
            parsed.lock.release()
    return parsed.transcript.title


def _index(session_file: Path, parsed: _Parsed) -> None:
    """Store the kept parse of ``session_file`` in the session index."""
    before = session_index.stored(session_file) if parsed.transcript.base else None
    with parsed.lock:
        found = session_index.entry(parsed.transcript, before)
        if found is None:
            parsed.make_rows(session_file)
            found = session_index.entry(parsed.transcript)
        size, mtime_ns = parsed.size, parsed.mtime_ns
    session_index.store(session_file, found, size=size, mtime_ns=mtime_ns)
    parsed.indexed = size


def index_kept(session_file: Path) -> bool:
    """Bring the session index in step with a session file whose parse this
    process keeps; False when it keeps none."""
    with _lock:
        parsed = _parsed.get(session_store.file_key(str(session_file)))
    if parsed is None:
        return False
    with parsed.lock:
        try:
            parsed.catch_up(session_file)
        except OSError:
            return False
    _index(session_file, parsed)
    return True


def refresh(session_file: Path, *, index: float | None = 0) -> None:
    """Bring the `.txt` beside `session_file` up to date with it, and its
    entry in the session index once the file has grown by more than the share
    ``index`` of what the entry covers; None leaves the entry as it is. A
    listing catches up with a file that is ahead of its entry
    (`session_index.catch_up`).

    Only a `.jsonl` gets one. A failure to read or write leaves the `.txt` as
    it was: it is derived, and the record is what matters."""

    global _handed
    _handed = None    # a chat that is written to has its history, or never will
    if not settings.live_value("SESSION_TEXT_AUTO_REFRESH") or not session_store.is_session_file(session_file):
        return
    parsed = _entry(session_file)
    with parsed.lock:
        try:
            parsed.catch_up(session_file)
            if parsed.written != parsed.transcript.offset:
                parsed.show(session_file)
                parsed.written = parsed.transcript.offset
        except OSError:
            pass
        covered = parsed.indexed
    if index is None:
        return
    if index and covered is None:
        covered = session_index.stored_size(session_file)
        if covered is None and parsed.transcript.base:
            # A long chat the index does not know: a listing makes its entry
            # with those of the others it does not know.
            return
    with parsed.lock:
        if parsed.indexed is None:
            parsed.indexed = covered
        indexed = parsed.indexed
        if indexed is not None and indexed <= parsed.size <= indexed * (1 + index):
            return
        # A save meanwhile leaves this entry to this thread.
        parsed.indexed = parsed.size
    try:
        _index(session_file, parsed)
    except (OSError, sqlite3.Error):
        # The index is derived; the next listing catches up.
        parsed.indexed = indexed


# SQLite takes a chat's text in whole each time: at every save, a long chat
# would cost its length a turn.
_GROWN = 1 / 8


def refresh_soon(session_file: Path, *, index: float | None = _GROWN, keep: bool = True) -> None:
    """`refresh` after a write; without ``keep`` the parse is let go after it.
    On a running loop a thread does it, so a long chat holds up neither
    typing nor drawing; the end of the loop waits for it."""
    def work() -> None:
        refresh(session_file, index=index)
        if not keep:
            forget(session_file)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        work()
    else:
        loop.run_in_executor(None, work)
