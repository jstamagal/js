#!/usr/bin/env python3
"""Print what happened in a js chat: what the user said and what the agent did.

Usage:
    js_session_mine.py CHAT_DIR_OR_SESSION_JSONL [--live] [--agents] [--width N] [--marks]

CHAT_DIR is a js chat directory (holding session.jsonl), or the session.jsonl
itself; a rotated `session.jsonl.xz` / `.gz` is read too.

Default view ("retained", like js.memory.retained_messages): every message
record in file order, minus the ones a `rollback_to:N` mark took back out.
Compaction and /reset take nothing out of this view (the history before them
was really said).  --live prints instead the history js would send the model
on resume (js.memory.load_replay_messages): reset clears, compaction replaces
the prefix with the summary (+ reattached files) and keeps the tail.

Skipped: harness-written user text (<js-reminder>…</js-reminder> blocks,
<compaction-summary>, <post-compaction-files>, the output-limit resume_nudge,
restart_thinking_turn's flush-context message).  Steered user messages
(typed mid-turn, or background-task / swarm notes) are shown as `you*`.

Not reproduced: js's undo of runs the pre-2026-08-14 writer appended twice
(js.memory._Reappends); the retained view warns, and --live stops when a file repeats a tool-call id.
Stdlib only.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import gzip
import io
import json
import lzma
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROLES = {"user", "assistant", "tool", "system"}
HARNESS_PREFIXES = ("<js-reminder>", "<compaction-summary>", "<post-compaction-files>",
                    "Continue from this previous assistant context")
REMINDER = re.compile(r"<js-reminder>.*?</js-reminder>", re.S)
EXIT = re.compile(r"^exit=(-?\d+)$", re.M)


class Entry:
    """One message in the replayed history; `index` is its record's position
    among message records, None for one replay made (summary, heal)."""
    __slots__ = ("index", "message", "ts", "stamp")

    def __init__(self, index, message, ts=None, stamp=None):
        self.index, self.message, self.ts, self.stamp = index, message, ts, stamp


class _CommittedPrefix(io.RawIOBase):
    def __init__(self, stream, size: int):
        self.stream = stream
        self.remaining = size

    def readable(self) -> bool:
        return True

    def readinto(self, target) -> int:
        size = self.stream.readinto(memoryview(target)[:self.remaining])
        self.remaining -= size
        return size


@contextmanager
def open_standalone_record(path: Path):
    """Read the same committed prefix as js when the skill runs on its own."""
    for _ in range(3):
        with path.open("rb", buffering=0) as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
            info = os.fstat(stream.fileno())
            try:
                named = path.stat()
            except FileNotFoundError:
                # Rotation removes an already recovered journal.
                named = None
            source = stream
            if named is not None:
                if not os.path.samestat(info, named):
                    continue
                checkpoint = path.with_name(f".{path.name}.pending")
                try:
                    offset = int(checkpoint.read_bytes())
                except FileNotFoundError:
                    pass
                except ValueError as exc:
                    raise OSError(errno.EIO, "invalid journal checkpoint", str(path)) from exc
                else:
                    if not 0 <= offset <= info.st_size:
                        raise OSError(errno.EIO, "journal checkpoint outside file", str(path))
                    source = _CommittedPrefix(stream, offset)
            with io.TextIOWrapper(io.BufferedReader(source), encoding="utf-8", errors="replace") as text:
                yield text
            return
    raise OSError(errno.ESTALE, "journal kept being replaced", str(path))


def open_record(path: Path):
    if path.is_dir():
        for name in ("session.jsonl", "session.jsonl.xz", "session.jsonl.gz"):
            if (path / name).exists():
                path = path / name
                break
        else:
            sys.exit(f"no session.jsonl in {path}")
    if path.suffix == ".xz":
        return path, lzma.open(path, "rt", encoding="utf-8", errors="replace")
    if path.suffix == ".gz":
        return path, gzip.open(path, "rt", encoding="utf-8", errors="replace")
    try:
        from js.journal_tail import open_read
    except ModuleNotFoundError as exc:
        if exc.name not in {"js", "js.journal_tail"}:
            raise
        return path, open_standalone_record(path)
    return path, open_read(path, binary=False)


def call_ids(message: dict) -> list[str]:
    if message.get("role") != "assistant" or not isinstance(message.get("tool_calls"), list):
        return []
    return [c["id"] for c in message["tool_calls"] if isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"]]


def heal(history: list[Entry]) -> list[Entry]:
    """js.memory._heal_orphaned_tool_calls: each assistant tool_calls message is
    followed by exactly one tool message per call id; stray results dropped,
    missing ones backfilled with a synthetic error."""
    out: list[Entry] = []
    i = 0
    while i < len(history):
        entry = history[i]
        msg = entry.message
        if msg.get("role") == "tool":
            i += 1
            continue
        out.append(entry)
        i += 1
        calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        if not calls or not isinstance(calls, list):
            continue
        expected = set(call_ids(msg))
        answered: set[str] = set()
        while i < len(history) and history[i].message.get("role") == "tool":
            cid = history[i].message.get("tool_call_id")
            if isinstance(cid, str) and cid in expected and cid not in answered:
                answered.add(cid)
                out.append(history[i])
            i += 1
        for call in calls:
            cid = call.get("id") if isinstance(call, dict) else None
            if isinstance(cid, str) and cid and cid not in answered:
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                out.append(Entry(None, {"role": "tool", "tool_call_id": cid, "name": fn.get("name", ""),
                                        "content": "ERROR: tool result was not recorded (session interrupted)"}))
    return out


def replay(path: Path):
    """(retained entries in file order, live history, events, metadata, warnings)."""
    _, stream = open_record(path)
    read: list[Entry] = []
    removed: set[int] = set()
    history: list[Entry] = []
    events: list[tuple[int, float | None, str]] = []   # (position among message records, ts, text)
    metadata: list[dict] = []
    seen_calls: set[str] = set()
    warnings: list[str] = []
    with stream as records:
        for line in records:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            kind = record.get("kind")
            if kind is None and record.get("role") in ROLES:      # pre-envelope bare message
                read.append(Entry(len(read), record))
                continue
            if kind == "session_metadata":
                metadata.append(record)
                continue
            if kind == "model_switch":
                events.append((len(read), record.get("ts"), f"/model {record.get('previous', {}).get('model')} -> {record.get('stamp', {}).get('model')}"))
                continue
            if kind == "title" and isinstance(record.get("title"), str):
                events.append((len(read), record.get("ts"), f"/name {record['title']}"))
                continue
            if kind not in ("message", "mark") or record.get("version") != 1:
                continue                                          # usage, tags, other versions
            if kind == "message":
                msg = record.get("message")
                if not isinstance(msg, dict) or msg.get("role") not in ROLES:
                    continue
                for cid in call_ids(msg):
                    if cid in seen_calls:
                        warnings.append(f"tool-call id {cid} repeats (pre-2026-08-14 double-append?)")
                    seen_calls.add(cid)
                entry = Entry(len(read), msg, record.get("ts"), record.get("stamp"))
                read.append(entry)
                history.append(entry)
                continue
            marker = record.get("marker")
            if not isinstance(marker, str):
                continue
            if marker == "session_reset":
                history = []
                seen_calls = set()
                events.append((len(read), record.get("ts"), "/reset"))
            elif marker.startswith("rollback_to:"):
                try:
                    keep = max(0, int(marker.split(":", 1)[1]))
                except ValueError:
                    continue
                history = heal(history)
                removed.update(e.index for e in history[keep:] if e.index is not None)
                del history[keep:]
                seen_calls = {cid for e in history for cid in call_ids(e.message)}
            elif marker.startswith("compaction:"):
                try:
                    data = json.loads(marker.split(":", 1)[1])
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict) or not isinstance(data.get("summary"), str):
                    continue
                keep_from = data.get("keep_from", 1 << 62)
                if isinstance(keep_from, bool) or not isinstance(keep_from, int):
                    continue                                      # inert mark, as js treats it
                history = heal(history)
                keep_from = max(0, min(keep_from, len(history)))
                head = [Entry(None, {"role": "user", "content": f"<compaction-summary>\n{data['summary']}\n</compaction-summary>"})]
                if isinstance(data.get("rehydrated"), dict):
                    head.append(Entry(None, data["rehydrated"]))
                history = head + history[keep_from:]
                phase = (data.get("trigger") or {}).get("phase", "manual") if isinstance(data.get("trigger"), dict) else "manual"
                events.append((len(read), record.get("ts"), f"compaction ({phase}, kept from #{keep_from}, summary {len(data['summary'])} chars)"))
                seen_calls = {cid for e in history for cid in call_ids(e.message)}
            elif marker in ("turn_interrupted", "turn_aborted") or marker.startswith("error:"):
                events.append((len(read), record.get("ts"), marker[:120]))
    retained = [e for e in read if e.index not in removed]
    return retained, heal(history), events, metadata, warnings


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p["text"] if isinstance(p, dict) and isinstance(p.get("text"), str)
                         else f"[{p.get('type')}]" if isinstance(p, dict) else str(p) for p in content)
    return "" if content is None else str(content)


def one_line(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[:width - 1] + "…"


def short_args(arguments, width: int) -> str:
    """Like js.session_text._call_line: `$ cmd` for a command, else scalar key=value pairs."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return one_line(arguments, width)
    if not isinstance(arguments, dict):
        return ""
    command = arguments.get("command")
    if isinstance(command, str) and command.strip():
        return one_line("$ " + command.strip().splitlines()[0], width)
    pairs = []
    for key, value in arguments.items():
        if isinstance(value, (str, int, float, bool)) and str(value).strip():
            pairs.append(f"{key}={str(value).strip().splitlines()[0]}")
        elif isinstance(value, list) and value:
            pairs.append(f"{key}=[{len(value)}]")
    return one_line(" ".join(pairs), width)


def status_of(content) -> str:
    """Like js.session_text._outcome: exit code from the first lines, else error, else ok; and size."""
    text = text_of(content)
    size = f"{len(text.encode('utf-8', 'replace'))}B"
    code = EXIT.search("\n".join(text.split("\n", 6)[:6]))
    if code:
        return f"exit {code.group(1)}, {size}"
    if text.lstrip().startswith("ERROR"):
        return f"ERROR {one_line(text.lstrip()[5:].lstrip(': '), 80)} ({size})"
    return f"ok, {size}"


def user_text(msg: dict) -> str | None:
    """The user's own words, or None for a harness injection."""
    if msg.get("resume_nudge"):
        return None
    content = text_of(msg.get("content"))
    if content.startswith(HARNESS_PREFIXES[1:]):
        return None
    content = REMINDER.sub("", content).strip()
    return content or None


def clock(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return "--:--"


def render(path: Path, *, live: bool, width: int, marks: bool, indent: str = "") -> None:
    retained, history, events, metadata, warnings = replay(path)
    if live and warnings:
        sys.exit(f"{path}: repeated tool-call IDs require js.memory.load_replay_messages on the uncompressed record")
    entries = history if live else retained
    if metadata:
        first = metadata[0]
        print(f"{indent}== {path}  agent={first.get('agent')} mode={first.get('mode')} "
              f"model={first.get('model')} cwd={first.get('cwd')} starts={len(metadata)}")
    for warning in sorted(set(warnings))[:3]:
        print(f"{indent}!! {warning}")
    pending = sorted(events) if marks and not live else []
    model = None
    for entry in entries:
        while pending and entry.index is not None and pending[0][0] <= entry.index:
            _, ts, text = pending.pop(0)
            print(f"{indent}{clock(ts)} --  {text}")
        msg, ts = entry.message, entry.ts
        role = msg.get("role")
        if role == "user":
            words = user_text(msg)
            if words is None and not (live and entry.index is None):
                continue
            if words is None:   # --live: the summary / reattached files replay sends
                print(f"{indent}{clock(ts)} [js]  {one_line(text_of(msg.get('content')), width)}")
                continue
            who = "you*" if msg.get("steered") else "you "
            print(f"{indent}{clock(ts)} {who} {one_line(words, width)}")
        elif role == "assistant":
            stamp = entry.stamp if isinstance(entry.stamp, dict) else {}
            if stamp.get("model") and stamp.get("model") != model:
                model = stamp["model"]
                print(f"{indent}{clock(ts)} --  model {stamp.get('provider')}/{model} reasoning={stamp.get('reasoning')}")
            said = text_of(msg.get("content")).strip()
            if said:
                print(f"{indent}{clock(ts)} ape  {one_line(said, width)}")
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                print(f"{indent}{clock(ts)}  ->  {fn.get('name')}({short_args(fn.get('arguments'), width - 20)})")
            if msg.get("incomplete_reason"):
                print(f"{indent}{clock(ts)} --  reply incomplete: {msg['incomplete_reason']}")
        elif role == "tool":
            print(f"{indent}{clock(ts)}  <-  {msg.get('name')}: {status_of(msg.get('content'))}")
        elif role == "system":
            print(f"{indent}{clock(ts)} sys  {one_line(text_of(msg.get('content')), width)}")
    for _, ts, text in pending:
        print(f"{indent}{clock(ts)} --  {text}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("chat", type=Path)
    parser.add_argument("--live", action="store_true", help="the history a resume sends, not everything said")
    parser.add_argument("--agents", action="store_true", help="also print each subagent run under agents/")
    parser.add_argument("--marks", action="store_true", help="show compaction, /reset, /model, /name, interrupts, errors")
    parser.add_argument("--width", type=int, default=160)
    args = parser.parse_args()
    render(args.chat, live=args.live, width=args.width, marks=args.marks)
    if args.agents:
        chat = args.chat if args.chat.is_dir() else args.chat.parent
        runs = sorted(chat.rglob("agents/*/session.jsonl*"), key=lambda run: run.parent.relative_to(chat).parts)
        for run in runs:
            print()
            render(run, live=args.live, width=args.width, marks=args.marks,
                   indent="  " * run.relative_to(chat).parts.count("agents"))


if __name__ == "__main__":
    main()
