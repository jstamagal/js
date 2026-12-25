"""JSONL conversation persistence, version-tagged. The loader skips records
it cannot read (not JSON, not a dict, a message that is not a dict, bytes
that are not UTF-8) and treats a history-rewriting mark whose payload no
writer produces as inert; the file itself is never rewritten. Locking and
fsync live in `js.session_store.append`.

Every record carries an `id` and a `parent` (`js.session_store.append`); replay
reads the file in order and does not use them. An assistant message record
carries a `stamp`: the model, provider and reasoning level it was written
under. A write brings the session's `.txt` transcript up to date
(`js.session_text`), except a save that passes ``refresh_text=False`` (a
turn's mid-turn checkpoint) and the marks js keeps its own notes in, which the
next message's write covers. What those marks say is read from the parse the
transcript keeps, so no lookup reads the file again."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import itertools
import json
import operator
import os
import time
import weakref
from collections.abc import Iterator, Sequence
from itertools import zip_longest
from pathlib import Path
from typing import IO, Any

from . import (
    endpoint_uri,
    history_record,
    jail,
    loading,
    media,
    message_times,
    messages as msgs,
    output,
    paths,
    resume_view,
    session_store,
    session_text,
)

SCHEMA_VERSION = 1

# The result of a call that js ended before it returned.
NOT_RECORDED = "ERROR: tool result was not recorded (session interrupted)"
# What stands in place of a tool result `js.microcompact` cleared.
RESULT_CLEARED = "[old tool result cleared]"

# A file's device, inode and size.
_Revision = tuple[int, int, int]


class _Snapshot(list):
    """The live history of one session file. ``revision`` is the file as it
    was when the history was read or last saved, None when there was none.
    ``saved`` is the history the file replayed to then, as the message
    objects this list held. A message is never changed in place once it is in
    the history (a rewrite puts a new dict in its slot), so the same object is
    the same message."""

    def __init__(self, messages: list[dict], path: str, revision: _Revision | None, saved: list[dict]) -> None:
        super().__init__(messages)
        self.path = path
        self.revision = revision
        self.saved = saved

    def copy(self) -> _Snapshot:
        return _Snapshot(self, self.path, self.revision, self.saved)


# The ids of the records that change a history this process wrote, by session
# file: a live history may be behind these, never behind another writer's.
_written: dict[str, set[str]] = {}

# What waits for a message to be in its chat's file (`await_saved`), by that
# file and what names the message.
_awaited: weakref.WeakValueDictionary[tuple[str, str, str], Any] = weakref.WeakValueDictionary()


def _file_key(path: Path) -> str:
    return session_store.file_key(str(path))


def _revision(path: Path) -> _Revision:
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_size


_ROLES = frozenset({"user", "assistant", "tool", "system"})


def is_current(record: dict) -> bool:
    """Whether a message or mark record is on SCHEMA_VERSION. A version bump
    should teach the readers to upgrade an older record instead of skipping
    it; until then a load counts what it skips, so none is dropped silently.
    Only these two kinds are judged: the file also carries records from other
    writers, each versioning itself independently."""
    return type(version := record.get("version")) is int and version == SCHEMA_VERSION


def replays(record: dict) -> bool:
    """Whether replay reads ``record``: a mark, or a message whose role a
    history holds, on the current schema version."""
    if type(version := record.get("version")) is not int or version != SCHEMA_VERSION:
        return False
    kind = record.get("kind")
    if kind != "message":
        return kind == "mark"
    message = record.get("message")
    return isinstance(message, dict) and type(role := message.get("role")) is str and role in _ROLES


class Lost(list[tuple[int, bytes, dict | None]]):
    """The lines of a session file that hold history replay cannot read, or
    nothing at all, each with the offset it ends at: all but one left
    unfinished that the next run's start follows (js was killed) or this run's
    start once more (`_on_disk` wrote it back)."""

    started: Any = None

    def add(self, end: int, line: bytes, record: dict | None) -> None:
        """Look at a line replay does not read."""
        if record is None:
            if line.strip():
                self.append((end, line, None))
        elif record.get("kind") == session_store.START_KIND:
            if self and self[-1][1][:1] == b"{" and self[-1][1][-2:] != b"}\n" and (
                    self[-1][0] == end - len(line) or record.get("ts") == self.started):
                self.pop()
            self.started = record.get("ts")
        elif record.get("kind") in ("message", "mark") or "message" in record:
            self.append((end, line, record))


def _history_records(memory_file: Path, stream: IO[bytes] | None, start: int = 0, lost: Lost | None = None) -> Iterator[dict]:
    """Each record of the session file open as ``stream`` (None: there is
    none) that replay reads, from the byte ``start`` on, as the history holds
    it (`_placed`). ``lost`` is shown the others."""
    chat = _chat_prefix(memory_file)
    for end, line, record in session_store.records(stream, start) if stream is not None else ():
        if record is not None and replays(record):
            yield _placed(record, chat)
        elif lost is not None:
            lost.add(end, line, record)


def _placed(record: dict, chat: str) -> dict:
    """``record`` with a tool result naming a file of the chat by its path in
    ``chat`` (`_swap_paths`)."""
    message = record.get("message")
    if isinstance(message, dict) and message.get("role") == "tool":
        record["message"] = _swap_paths(message, paths.CHAT_TOKEN + "/", chat)
    return record


def call_id(call: object) -> str | None:
    """A tool call's id when it is a usable one (a non-empty string)."""
    cid = call.get("id") if isinstance(call, dict) else None
    return cid if isinstance(cid, str) and cid else None


def _balanced(messages: list[dict], at: int = 0) -> int:
    """How many messages at the front `balance_orphaned_tool_calls` leaves as
    they are, whatever follows them: each call with an id of its own, and its
    result next in line. The first ``at`` are known to be."""
    end = len(messages)
    while at < end:
        message = messages[at]
        role = message.get("role")
        if role == "tool":
            break
        following = at + 1
        if role == "assistant" and isinstance(calls := message.get("tool_calls"), list):
            for call in calls:
                if ((asked := call_id(call)) is None or following == end
                        or (result := messages[following]).get("role") != "tool" or result.get("tool_call_id") != asked):
                    return at
                following += 1
            if len(calls) > 1 and len(set(map(call_id, calls))) < len(calls):
                return at
        at = following
    return at


def _heal(messages: list[dict], start: int) -> bool:
    """`balance_orphaned_tool_calls` on ``messages`` in place, where the first
    ``start`` of them are known to need none of it; whether it changed any."""
    while start and (messages[start - 1].get("role") == "tool" or messages[start - 1].get("tool_calls")):
        start -= 1    # a call and its results are looked at together
    rest = messages[start:]
    healed = balance_orphaned_tool_calls(rest)
    if len(healed) == len(rest) and all(a is b for a, b in zip(healed, rest)):
        return False
    messages[start:] = healed
    return True


def known_whole(messages: list[dict]) -> int:
    """How many messages at the front of a live history are still those of its
    last save, which was `whole`: the same, or with another text."""
    saved = messages.saved if isinstance(messages, _Snapshot) else None
    if saved is None or len(saved) > len(messages):
        return 0
    same = all(old.get(key) == new.get(key) for old, new in replaced(saved, messages)
               for key in ("role", "tool_call_id", "tool_calls"))
    return len(saved) if same else 0


def replaced(old: list[dict], new: list[dict]) -> list[tuple[dict, dict]]:
    """The pairs of messages at one place that are not the same object."""
    return list(itertools.compress(zip(old, new), map(operator.is_not, old, new)))


def balance_orphaned_tool_calls(messages: list[dict], healthy: int = 0, lost: str = NOT_RECORDED) -> list[dict]:
    """``messages`` with every assistant ``tool_calls`` message followed by exactly one tool
    message per ``tool_call_id`` — a hard requirement of OpenAI-shape providers
    (DeepSeek rejects the whole request otherwise). A result found anywhere later
    in the history belongs to the call that asked for it and is moved up next to
    that assistant: a steered message or another turn landing between a call and
    its result does not cost the real result. Results lost to crashes or
    early-exit bugs are backfilled with a synthetic error, ``lost``. A second result for an
    id already answered, a result with no call in front of it, and a tool call
    with no usable id are dropped: a cancelled turn can land the real result
    after the synthetic one, and the SDK refuses to send either shape. Replay
    applies it to what it reads, a save to the history it saves, and the REPL
    to the live history before each turn. The first ``healthy`` messages are
    known to be so."""
    healthy = _balanced(messages, healthy)
    kept, messages = messages[:healthy], messages[healthy:]
    results: dict[str, list[int]] = {}
    for position, message in enumerate(messages):
        if message.get("role") == "tool":
            cid = message.get("tool_call_id")
            if isinstance(cid, str) and cid:
                results.setdefault(cid, []).append(position)
    consumed: set[int] = set()
    healed: list[dict] = []
    for position, message in enumerate(messages):
        if message.get("role") == "tool":
            continue
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if isinstance(calls, list):
            usable = [call for call in calls if call_id(call)]
            if len(usable) != len(calls):
                message = ({key: value for key, value in message.items() if key != "tool_calls"}
                           if not usable else {**message, "tool_calls": usable})
            calls = usable
        healed.append(message)
        answered: set[str] = set()
        for call in calls or ():
            cid = call_id(call)
            if cid in answered:
                continue
            for owner in results.get(cid, ()):
                if owner not in consumed and owner > position:
                    consumed.add(owner)
                    answered.add(cid)
                    healed.append(messages[owner])
                    break
        for call in calls or ():
            cid = call_id(call)
            if cid and cid not in answered:
                function = call.get("function")
                healed.append({
                    "role": "tool",
                    "tool_call_id": cid,
                    "name": function.get("name", "") if isinstance(function, dict) else "",
                    "content": lost,
                })
    return kept + healed


# The key a walk that asks where a message came from tags it under.
_TAG = "_tag"
# The keys `retained_messages` gives a message's time and a reply's model call under.
AT, CALL = "_at", "_call"


def _compared(message: dict) -> dict:
    """``message`` as persistence compares it: a final answer without
    ``reasoning_content``, so a history whose answers lack the reasoning text
    appends without replacing the journal's. Signed reasoning is compared, so
    a drop of it is written as a rollback."""
    if _TAG in message:
        message = {key: value for key, value in message.items() if key != _TAG}
    if message.get("role") == "assistant" and not message.get("tool_calls") and "reasoning_content" in message:
        return {key: value for key, value in message.items() if key != "reasoning_content"}
    return message


def compaction_summary_message(summary: str) -> dict:
    """The user message replay and compaction put in place of the summarized history."""
    return {"role": "user", "content": f"<compaction-summary>\n{summary}\n</compaction-summary>"}


# The tags js wraps its own text in when it writes a user message: reminders,
# compaction summaries and the files reattached after a compaction.
HARNESS_USER_TAGS = ("js-reminder", "compaction-summary", "post-compaction-files")
HARNESS_USER_PREFIXES = tuple(f"<{tag}>" for tag in HARNESS_USER_TAGS)


def user_wrote(message: dict) -> str | None:
    """What the user typed as ``message``, "" for an image alone; None when
    js or an agent wrote it. The reminders js put after it are left out."""
    if message.get("role") != "user" or history_record.author(message) is not None:
        return None
    if "typed" in message:
        return message["typed"]
    text = resume_view.content_text(message.get("content"))
    if text.startswith(HARNESS_USER_PREFIXES):
        return None
    while text.endswith("</js-reminder>") and (at := text.rfind("<js-reminder>")) >= 0:
        text = text[:at].rstrip()
    return text


def turn_cut_off(messages: list[dict]) -> bool:
    """Whether the last turn in `messages` ended without a finished reply.

    Trailing user messages js wrote on its own are passed over. The turn was
    cut off when what is left ends on a user or tool message, or on an
    assistant message that carries tool calls or an `incomplete_reason`."""
    last = next((message for message in reversed(messages) if not (
        message.get("role") == "user" and isinstance(message.get("content"), str)
        and message["content"].startswith(HARNESS_USER_PREFIXES))), {})
    role = last.get("role")
    if role == "assistant":
        return bool(last.get("tool_calls") or last.get("incomplete_reason"))
    return role in ("user", "tool")


def behind(memory_file: Path, messages: list[dict]) -> bool:
    """Whether ``memory_file`` was written to since ``messages`` was read from
    it or saved there, by another process or by another history of this one."""
    return (isinstance(messages, _Snapshot) and messages.revision is not None and memory_file.exists()
            and messages.revision != _revision(memory_file))


def load_replay_messages(memory_file: Path) -> list[dict]:
    """Return the OpenAI-shape message list from disk, honoring control marks.

    This is the history a turn replays to the model: every assistant keeps its
    reasoning, and `history_record.history_to_ai_messages` applies the transport's
    replay policy.
    """
    memory_file = Path(memory_file)
    key = _file_key(memory_file)
    if str(memory_file) == os.devnull:
        return _Snapshot([], key, None, [])
    media.adopt(session_store.chat_of(memory_file))
    with session_store.journal(memory_file) as stream:
        if stream is None:
            return _Snapshot([], key, None, [])
        chat = _chat_prefix(memory_file)
        with loading.growing():
            handed, lost, start = session_text.handed_over(memory_file)
            records = [_placed(record, chat) for record in handed]
            records += _history_records(memory_file, stream, start, lost)
        revision = _revision(memory_file)
    skipped = sum((record or {}).get("kind") in ("message", "mark") and not is_current(record) for _, _, record in lost)
    if damaged := len(lost) - skipped:
        output.notice(msgs.SESSION_RECORDS_UNREADABLE, path=memory_file, records=msgs.plural(damaged, "record"))
    if skipped:
        output.notice(msgs.SESSION_RECORDS_SKIPPED, path=memory_file,
                  records=msgs.plural(skipped, "record"), version=SCHEMA_VERSION)
    messages = _replay(records)[0]
    return _Snapshot(messages, key, revision, messages)


def _message_key(message: dict) -> str:
    return json.dumps(_compared(message), sort_keys=True, default=str)


def _carries_tool_ids(message: dict) -> bool:
    return bool(tool_call_ids(message)) or (message.get("role") == "tool" and bool(message.get("tool_call_id")))


class _Reappends:
    """Undoes the runs the session writer appended again before 2026-08-14.

    When the history on disk and the one in memory differed at some message,
    that writer appended the in-memory history from that message on once more,
    without the rollback mark that cuts the disk copy back. Such a file repeats
    its own history: a run of records each equal to the next message of a
    stretch already replayed, then the new turn. A run is dropped, keeping the
    stretch it copies, once it has copied the whole tail of the history, or
    when it stops short of that but copied a tool call or result, whose ids
    are unique. That leaves the history the writer held in memory, so a later
    mark counts in the list it was written against. Replay uses this only for
    a file that repeats a tool-call id, which no provider takes."""

    def __init__(self, messages: list[dict], taken_out: list[dict]) -> None:
        self.messages = messages
        self.taken_out = taken_out
        self.at: dict[str, list[int]] = {}
        self._index(range(len(messages)))
        # A run in progress: it began at `base`, copying from each of `starts`;
        # `length` of its records have matched so far, `tools` says whether
        # one of them carried a tool id.
        self.base = 0
        self.starts: list[int] = []
        self.length = 0
        self.tools = False

    def _index(self, positions: range) -> None:
        for position in positions:
            self.at.setdefault(_message_key(self.messages[position]), []).append(position)

    def _drop(self) -> None:
        self.taken_out += self.messages[self.base:]
        del self.messages[self.base:]

    def finish(self) -> None:
        """End a run in progress: before a mark, and at the end of the file."""
        if not self.starts:
            return
        if self.tools:
            self._drop()
        else:
            self._index(range(self.base, len(self.messages)))
        self.starts = []

    def append(self, message: dict) -> None:
        messages = self.messages
        if self.starts:
            compared = _compared(message)
            alive = [start for start in self.starts if _compared(messages[start + self.length]) == compared]
            if alive:
                messages.append(message)
                self.length += 1
                self.tools = self.tools or _carries_tool_ids(message)
                if any(start + self.length == self.base for start in alive):
                    self._drop()
                    self.starts = []
                else:
                    self.starts = alive
                return
            self.finish()
        starts = list(self.at.get(_message_key(message), ()))
        self.base = len(messages)
        messages.append(message)
        if not starts:
            self._index(range(self.base, self.base + 1))
        elif self.base - 1 in starts:
            self._drop()
        else:
            self.starts, self.length, self.tools = starts, 1, _carries_tool_ids(message)


def tool_call_ids(message: dict) -> list[str]:
    if message.get("role") != "assistant":
        return []
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return []
    return [cid for cid in (call_id(call) for call in calls) if cid]


def _replay(records: list[dict]) -> tuple[list[dict], list[dict], list[list[dict]]]:
    """The history a whole file's ``records`` that `replays` add up to, the
    messages its rollbacks and the undoing of repeated runs took out, and what
    each compaction summarized (`rewrite_history`).

    An epoch is the stretch of records between two marks that rewrite the
    history (session_reset, rollback_to:, compaction:). An epoch whose message
    records repeat a tool-call id (one already in the history the epoch started
    from, or one earlier in the epoch) was written by the old writer that
    appended runs twice; only such epochs are read again undoing those runs
    (`_Reappends`). A clean epoch, before or after one, replays as written."""
    flagged: frozenset[int] = frozenset()
    tried: set[frozenset[int]] = set()
    while True:
        messages, found, taken_out, compacted = _apply(records, [], undo_epochs=flagged)
        # Repairing an epoch changes what the next one starts from (a
        # compaction keeps a different tail), so an epoch flagged against the
        # unrepaired history may be clean against the repaired one. Read again
        # with exactly the epochs found until the set is stable; on a cycle,
        # repair every epoch any reading flagged.
        if found == flagged:
            break
        tried.add(flagged)
        if found in tried:
            messages, _, taken_out, compacted = _apply(records, [], undo_epochs=frozenset().union(*tried, found))
            break
        flagged = found
    return balance_orphaned_tool_calls(messages), taken_out, compacted


def retained_messages(memory_file: Path, *, timed: bool = False) -> list[dict]:
    """Every message of the session in file order, as its transcript keeps
    it: rollbacks and the undoing of runs the old writer appended twice take
    messages out, as they do from replay, while compaction keeps the history
    it summarized. The compaction summary and reattached files replay sends
    in its place are not among them. ``timed`` gives each the epoch second it
    happened at, under `AT`, and a reply what its model call used, under `CALL`."""
    chat = _chat_prefix(memory_file)
    messages, records, call = [], [], None
    with session_store.journal(memory_file) as stream:
        for _, _, record in session_store.records(stream) if stream is not None else ():
            if record is None:
                continue
            if record.get("kind") == "usage":
                call = record.get("call")
            if "kind" not in record and record.get("role") in _ROLES:
                # A session from before the record envelope: bare messages,
                # which the transcript shows and replay does not send.
                messages.append(record)
            elif replays(record):
                if record["kind"] == "message":
                    messages.append(_swap_paths(record["message"], paths.CHAT_TOKEN + "/", chat))
                    if timed:
                        reply = {CALL: call} if messages[-1].get("role") == "assistant" else {}
                        messages[-1] = {**messages[-1], AT: record.get("ts"), **reply}
                    record["message"] = {**messages[-1], _TAG: len(messages) - 1}
                records.append(record)
    gone = {message.get(_TAG) for message in _replay(records)[1]}
    return [message for number, message in enumerate(messages) if number not in gone]


def rewrite_history(history: list[dict], marker: object, compacted: list[list[dict]],
                    healthy: int = 0) -> list[dict] | None:
    """Rewrite ``history`` in place as the mark ``marker`` rewrites a session's history.
    Its first ``healthy`` messages are known to be `whole`.

    A session_reset empties it. An agent mark (`agent_marks`) keeps every
    message without its signed reasoning, which was produced with another
    system prompt and other tools in front of it. ``rollback_to:N`` keeps the
    first N messages and a compaction replaces it with the summary, the
    reattached files when the mark carries them, and the tail from
    ``keep_from`` on with its signed reasoning dropped: that reasoning was
    produced with the summarized prefix in front of it. Both indexes count in the healed history
    (`balance_orphaned_tool_calls`), the list the writer held, so the history
    is healed before it is cut.

    ``compacted`` holds the messages each compaction so far summarized, oldest
    first. ``rollback_to:N:K`` puts back what the last K of them did, then
    keeps the first N messages: N counts in what the first of those K summarized.

    Returns None when ``marker`` leaves the history as it is: not one of these
    marks, or one whose payload no writer produces. Otherwise the messages the
    heal dropped and a rollback cut: what a reset or a compaction leaves out
    is still part of the session, and not among them."""
    if not isinstance(marker, str):
        return None
    if marker == "session_reset":
        history.clear()
        compacted.clear()
        return []
    if marker.startswith(_AGENT_MARK):
        history_record.drop_signed_reasoning(history)
        return []
    keep = data = None
    undone = 0
    if marker.startswith("rollback_to:"):
        try:
            keep, undone = (max(0, int(number)) for number in f"{marker}:0".split(":")[1:3])
        except ValueError:
            return None
        if undone > len(compacted):
            return None
    else:
        data = _json_dict(marker.removeprefix("compaction:")) if marker.startswith("compaction:") else None
        if data is None or not isinstance(data.get("summary"), str):
            return None
        # A mark without `keep_from` keeps no tail. One where it is not a whole
        # number is inert, so no guess ever cuts real history.
        keep_from = data.get("keep_from", 1 << 62)
        if type(keep_from) is not int:
            return None
    healed = balance_orphaned_tool_calls(history, healthy)
    taken_out = []
    if len(healed) != len(history) or any(map(operator.is_not, healed, history)):
        kept = {id(message) for message in healed}
        taken_out = [message for message in history if id(message) not in kept]
    if data is None:
        if undone:
            back = compacted[-undone:]
            del compacted[-undone:]
            taken_out += [message for later in (*back[1:], healed) for message in later]
            healed = back[0]
        history[:] = healed[:keep]
        return taken_out + healed[keep:]
    compacted.append(healed[:max(0, keep_from)])
    tail = healed[max(0, keep_from):]
    history_record.drop_signed_reasoning(tail)
    rehydrated = data.get("rehydrated")
    history[:] = [compaction_summary_message(data["summary"]),
                  *([rehydrated] if rehydrated and isinstance(rehydrated, dict) else []), *tail]
    return taken_out


def _apply(records: list[dict], base: list[dict], *,
           undo_epochs: frozenset[int] = frozenset(),
           ) -> tuple[list[dict], frozenset[int], list[dict], list[list[dict]]]:
    """The history the ``records`` that `replays` make of the `whole` history
    ``base``, unhealed, the epochs whose message records repeat a tool-call
    id, the messages taken out, and what each compaction summarized
    (`_replay`). Runs the old writer appended twice are undone in
    ``undo_epochs`` only."""
    messages = list(base)
    epoch = 0
    taken_out: list[dict] = []
    compacted: list[list[dict]] = []
    undo = _Reappends(messages, taken_out) if epoch in undo_epochs else None
    call_ids: set[str] = set()
    repeated: set[int] = set()
    healthy = len(base)
    for record in records:
        if record["kind"] == "mark":
            if undo is not None:
                undo.finish()
            dropped = rewrite_history(messages, record.get("marker"), compacted, healthy)
            if dropped is not None:
                healthy = 0
                taken_out += dropped
                epoch += 1
                undo = _Reappends(messages, taken_out) if epoch in undo_epochs else None
                # A tool call the mark kept and appended again is still a repeat.
                call_ids = {call_id for message in messages for call_id in tool_call_ids(message)}
            continue
        message = record["message"]
        if "tool_calls" in message:
            for call_id in tool_call_ids(message):
                if call_id in call_ids:
                    repeated.add(epoch)
                call_ids.add(call_id)
        if undo is not None:
            undo.append(message)
        else:
            messages.append(message)
    if undo is not None:
        undo.finish()
    return messages, frozenset(repeated), taken_out, compacted


def _append(memory_file: Path, records: list[dict], *, sync: bool = True) -> None:
    """Append message and mark ``records``, a path inside the chat written
    relative to it (`paths.CHAT_TOKEN`), so the chat can be moved or branched
    and the reference still names its own copy."""
    chat = _chat_prefix(memory_file)
    start = os.path.getsize(memory_file) if _awaited and os.path.exists(memory_file) else 0
    written = session_store.append_all(memory_file, [
        {**record, "message": _swap_paths(record["message"], chat, paths.CHAT_TOKEN + "/")}
        if "message" in record else record for record in records], sync=sync)
    if str(memory_file) == os.devnull:
        return
    file = _file_key(memory_file)
    _written.setdefault(file, set()).update(record["id"] for record in written if _changes_history(record))
    if _awaited:
        for record, saved in zip(records, written, strict=True):
            if "message" not in record or _swap_paths(saved["message"], paths.CHAT_TOKEN + "/", chat) != record["message"]:
                continue  # it spells the token itself: the file reads as another text
            for name in _names(record["message"]):
                if (waiting := _awaited.pop((file, *name), None)) is not None:
                    waiting.saved(record["message"], (start, saved["id"]))


def _names(message: dict) -> list[tuple[str, str]]:
    """What `await_saved` knows ``message`` by: the call whose result it is,
    the calls it makes, the text of its thinking."""
    if message.get("role") == "tool":
        return [("result", str(message.get("tool_call_id")))]
    names = [("call", call_id) for call_id in tool_call_ids(message)]
    return [*names, ("thought", thought)] if (thought := message.get("reasoning_content")) else names


def await_saved(memory_file: Path, name: tuple[str, str], waiting: Any) -> None:
    """Call ``waiting.saved(message, place)`` once the message ``name`` names
    (`_names`) is in the file, unless ``waiting`` is gone by then. ``place``
    is where `saved_message` finds it again."""
    _awaited[(_file_key(memory_file), *name)] = waiting


def saved_message(memory_file: Path, place: tuple[int, str]) -> dict:
    """The message at ``place``, read from the file; LookupError when it is not there."""
    start, record_id = place
    with open(memory_file, "rb") as stream:
        for record in _history_records(memory_file, stream, start):
            if record.get("id") == record_id:
                return record["message"]
    raise LookupError(record_id)


def _chat_prefix(memory_file: Path) -> str:
    return str(session_store.chat_of(Path(memory_file).absolute())) + "/"


def _swap_paths(message: dict, old: str, new: str) -> dict:
    """``message`` with ``old`` written ``new`` in a tool result's text: a
    copy when anything changes."""
    if message.get("role") != "tool" or not old:
        return message
    content = message.get("content")
    # Most results have not even its first character, which is found at a tenth of the cost.
    if isinstance(content, str) and old[0] in content and old in content:
        return {**message, "content": content.replace(old, new)}
    if isinstance(content, list) and any(isinstance(part, dict) and old in str(part.get("text", "")) for part in content):
        parts = [{**part, "text": part["text"].replace(old, new)}
                 if isinstance(part, dict) and isinstance(part.get("text"), str) else part for part in content]
        return {**message, "content": parts}
    return message


def config_stamp(cfg: Any) -> dict:
    """The `stamp_for` of the model a turn on ``cfg`` runs, for the assistant
    messages it writes."""
    pick = getattr(cfg, "pick", None)
    return stamp_for(getattr(cfg, "model", None), getattr(cfg, "provider_id", None),
                     getattr(cfg, "reasoning_effort", None), pick.role if pick is not None else None)


def stamp_for(model: str | None, provider: str | None, reasoning: str | None, role: str | None = None) -> dict:
    """The stamp an assistant message is written under. ``role`` is the model
    role it ran for, so a resumed chat has that role's fallbacks."""
    return {"model": model, "provider": provider, "reasoning": reasoning, **({"role": role} if role else {})}


def _message_record(message: dict, stamp: dict | None, ts: float | None = None) -> dict:
    record = {"kind": "message", "ts": message_times.take_time(message, ts), "version": SCHEMA_VERSION, "message": message}
    if stamp is not None and message.get("role") == "assistant":
        record["stamp"] = stamp
    return record


def _mark_record(marker: str) -> dict:
    return {"kind": "mark", "ts": time.time(), "version": SCHEMA_VERSION, "marker": marker}


def append_message(memory_file: Path, message: dict, stamp: dict | None = None) -> None:
    """Append one message. The index hears of it when the turn is saved."""
    _append(memory_file, [_message_record(message, stamp)])
    session_text.refresh_soon(memory_file, index=None)


def persist_messages(memory_file: Path, messages: list[dict], stamp: dict | None = None, *,
                     refresh_text: bool = True, earlier: Sequence[list[dict]] = ()) -> None:
    """Append the live suffix, retaining replaced records in the journal.
    Each appended assistant message carries `stamp`. A loaded snapshot with
    unseen history changes raises ESTALE before any replacement is written.
    A call in ``messages`` without a result gets one, there and in the file
    (`balance_orphaned_tool_calls`): a history that differs from what its file
    replays to has its end written again at every save.
    A message written again after a rollback keeps its time.
    ``refresh_text`` brings the session's `.txt` and index up to date after.
    ``earlier`` are what ``messages`` was since its last save, oldest first:
    the records are those of a save of each, in one write."""
    memory_file = Path(memory_file)
    if str(memory_file) == os.devnull:
        return
    with session_store.journal(memory_file) as stream:
        saved = _on_disk(memory_file, stream, messages)
        records, times = [], None
        for history in (*earlier, messages):
            common = _shared(saved, history)
            if _heal(history, common):
                common = _shared(saved, history)
            again: list[float | None] = []
            if common < len(saved):
                if times is None and common < len(history):
                    times = _times(memory_file) + [record["ts"] for record in records]
                records.append(_mark_record(_rollback_marker(common)))
                again = [ts if type(ts) is float and old["role"] == new["role"]
                         and (new["role"] != "user" or old.get("content") == new.get("content")) else None
                         for ts, old, new in zip((times or [])[common:], saved[common:], history[common:])]
            added = [_message_record(message, stamp, ts) for message, ts in zip_longest(history[common:], again)]
            if times is not None:
                times[common:] = [record["ts"] for record in added]
            records += added
            saved = history
        if records:
            _append(memory_file, records)
        if isinstance(messages, _Snapshot) and (records or stream is not None):
            messages.path, messages.revision = _file_key(memory_file), _revision(memory_file)
            messages.saved = list(messages)
    if refresh_text:
        session_text.refresh_soon(memory_file)


def _cleared(old: dict, new: dict) -> bool:
    """Whether ``new`` is ``old`` with its tool result cleared, or without its
    signed reasoning."""
    if old.get("role") == "tool":
        return new.get("content") == RESULT_CLEARED and new.get("tool_call_id") == old.get("tool_call_id")
    bare = [old]
    history_record.drop_signed_reasoning(bare)
    return bare[0] == new


def persist_compaction(memory_file: Path, messages: list[dict], marker: str, stamp: dict | None = None) -> None:
    """Save the live history ``messages`` and the mark ``marker`` that compacts
    it (`compaction_mark`). A message cleared since the last save is not
    written for that: the mark goes by a message's place, and the next save
    writes those the compaction kept."""
    as_saved = messages
    if (saved := messages.saved if isinstance(messages, _Snapshot) else None) and len(saved) <= len(messages) and all(
            _cleared(old, new) for old, new in replaced(saved, messages)) and not _heal(messages, len(saved)):
        as_saved = messages.copy()
        as_saved[:len(saved)] = saved
    persist_messages(memory_file, as_saved, stamp, refresh_text=False)
    append_mark(memory_file, marker)


def _shared(saved: list[dict], history: list[dict]) -> int:
    """How many messages at the front of ``history`` are those of ``saved``."""
    return next((index for index, (old, new) in enumerate(zip(saved, history))
                 if old is not new and _compared(old) != _compared(new)), min(len(saved), len(history)))


def _on_disk(memory_file: Path, stream: IO[bytes] | None, messages: list[dict]) -> list[dict]:
    """The history the session file open as ``stream`` (None: there is none)
    replays to. For a live history of that file only the records appended
    since its revision are read; ESTALE when one of them changes the history
    and is not this process's. A file that is gone, or not the one it was, is
    read whole: with nothing in it that ``messages`` has not, the save writes
    back what it lost, else ESTALE."""
    live = messages if isinstance(messages, _Snapshot) and messages.path == _file_key(memory_file) else None
    known = live.revision if live is not None else None
    if known is not None and not _still_there(stream, known):
        records = list(_history_records(memory_file, stream))
        ours = {_message_key(message) for message in messages}
        if any(_message_key(message) not in ours for message in _apply(records, [])[0]):
            raise OSError(errno.ESTALE, "session changed; reload before saving", str(memory_file))
        there = [] if stream is None else [record for _, _, record in session_store.records(stream) if record is not None]
        # The start always: it says that a line cut off in its middle is made good (`_history_records`).
        _append(memory_file, [kept for kind, kept in session_store.kept.get(_file_key(memory_file), {}).items()
                              if kind == session_store.START_KIND or not any(kept.items() <= record.items() for record in there)])
        found = _replay(records)[0]
        if lost := len(live.saved) - _shared(found, live.saved):
            output.notice(msgs.SESSION_WRITTEN_BACK, path=memory_file, messages=msgs.plural(lost, "message"))
        return found
    if stream is None:
        return []
    records = []
    own = _written.get(_file_key(memory_file), ())
    for record in _history_records(memory_file, stream, known[2] if known is not None else 0):
        if live is not None and _changes_history(record) and record.get("id") not in own:
            raise OSError(errno.ESTALE, "session changed; reload before saving", str(memory_file))
        if _changes_history(record):
            records.append(record)
    if live is not None and any(map(_undoes_compaction, records)):
        # What the compaction summarized is not in the live history.
        live, records = None, list(_history_records(memory_file, stream))
    if live is None:
        return _replay(records)[0]
    if not records:
        return live.saved
    grown = all(record["kind"] == "message" for record in records)
    return balance_orphaned_tool_calls(_apply(records, live.saved)[0], len(live.saved) if grown else 0)


def _still_there(stream: IO[bytes] | None, known: _Revision) -> bool:
    """Whether the file open as ``stream`` is the one ``known`` is of, grown at
    most. One that lost its end and grew past it since has no line that ends
    where that one's last did."""
    if stream is None:
        return False
    info = os.fstat(stream.fileno())
    return (info.st_dev, info.st_ino) == known[:2] and info.st_size >= known[2] and (
        not known[2] or os.pread(stream.fileno(), 1, known[2] - 1) == b"\n")


def append_mark(memory_file: Path, marker: str, *, sync: bool = True) -> None:
    """Append a mark. ``sync=False`` is for the notes js keeps for itself:
    the message that follows brings the fsync and the transcript."""
    _append(memory_file, [_mark_record(marker)], sync=sync)
    if sync:
        session_text.refresh_soon(memory_file)


EVENT_MARK = "event:"


def append_event(memory_file: Path, kind: str, **fields: Any) -> None:
    """Note in the chat's record something js did outside the conversation: a
    failed call, a compaction attempt. Replay skips it. Credentials in URLs
    are masked. A record that cannot be written is let go: noting a failure
    must not add one."""
    payload = json.dumps({"kind": kind, **fields}, separators=(",", ":"), default=str)
    with contextlib.suppress(OSError):
        if memory_file.is_file():
            _append(memory_file, [_mark_record(EVENT_MARK + endpoint_uri.mask_credentials(payload))], sync=False)


def _rollback_marker(keep: int, undone: int = 0) -> str:
    """The mark that cuts the history back to its first ``keep`` messages,
    those of before the last ``undone`` compactions."""
    return f"rollback_to:{keep}:{undone}" if undone else f"rollback_to:{keep}"


def _undoes_compaction(record: dict) -> bool:
    marker = record.get("marker")
    return isinstance(marker, str) and marker.startswith("rollback_to:") and marker.count(":") > 1


def rewind(memory_file: Path, messages: list[dict], back: int | None, own: dict | None = None) -> list[dict]:
    """Move the head of the live history ``messages`` to before the message
    the user wrote ``back`` messages ago, over compactions too; with None, to
    before the last turn's last step that called tools. The message ``own``
    counts as one the user wrote. Returns the messages the history no longer
    holds, oldest first. ValueError, with nothing changed, when there is no
    such place."""
    persist_messages(memory_file, messages, refresh_text=False)
    # The live history, then what each compaction summarized, newest first.
    levels = [messages]
    undone = 0
    if back is None:
        keep = next((at for at in reversed(range(len(messages)))
                     if messages[at].get("tool_calls") or history_record.opens_turn(messages[at])), None)
        if keep is None or not messages[keep].get("tool_calls"):
            raise ValueError(msgs.REWIND_NO_TOOL.said())
    else:
        written = _places_written(levels, own)
        if back > len(written) and str(memory_file) != os.devnull:
            with session_store.journal(memory_file) as stream:
                records = list(_history_records(memory_file, stream))
            levels += reversed(_replay(records)[2])
            written = _places_written(levels, own)
        if back > len(written):
            raise ValueError(msgs.REWIND_TOO_FAR.said(messages=msgs.plural(len(written), "message")))
        undone, keep = written[back - 1]
    kept = levels[undone][:keep]
    removed = levels[undone][keep:] + [message for level in reversed(levels[:undone]) for message in level]
    if undone:
        append_mark(memory_file, _rollback_marker(keep, undone))
        messages[:] = kept
    else:
        del messages[keep:]
        persist_messages(memory_file, messages)
    return removed


def _places_written(levels: list[list[dict]], own: dict | None) -> list[tuple[int, int]]:
    """Where ``own`` and each message the user wrote are, newest first: the
    history in ``levels`` and the place there."""
    return [(level, at) for level, history in enumerate(levels)
            for at in reversed(range(len(history))) if history[at] is own or user_wrote(history[at]) is not None]


def replace_last_message(memory_file: Path, messages: list[dict]) -> None:
    """Record that the last message of the live history ``messages`` is
    another: a rollback to the history before it, then the message as it is
    now, so a reload sees what ``messages`` holds."""
    append_mark(memory_file, _rollback_marker(len(messages) - 1))
    append_message(memory_file, messages[-1])


_SYSTEM_MARK = "system:"


def _system_marker(system: str) -> str:
    return _SYSTEM_MARK + json.dumps({"system": system}, separators=(",", ":"))


def append_system_prompt(memory_file: Path, system: str) -> None:
    """Record the system prompt a session was started with."""
    append_mark(memory_file, _system_marker(system), sync=False)


def agent_marks(agent: str, stamp: dict, system: str, source: str) -> list[dict]:
    """The records that say a chat goes on as ``agent`` on the model of
    ``stamp`` (`stamp_for`), sending ``system``, made of the prompt files
    ``source``. Appended in one write with whatever else names the new agent,
    so no resume sends one agent's prompt as another."""
    return [_mark_record(marker) for marker in (
        _AGENT_MARK + json.dumps({"agent": agent, "stamp": stamp}, separators=(",", ":")),
        _system_marker(system), _PROMPT_SEEN_MARK + prompt_fingerprint(source))]


def birth_marks(system: str, source: str) -> list[dict]:
    """The records a new chat opens with: the prompt files it saw, the prompt it sends."""
    return [_mark_record(_PROMPT_SEEN_MARK + prompt_fingerprint(source)), _mark_record(_system_marker(system))]


def hand_over(memory_file: Path, messages: list[dict], left: str, marks: list[dict]) -> None:
    """The chat of the live history ``messages`` goes on as another agent than
    ``left``: its file gets ``marks`` (`agent_marks`), and the signed
    reasoning of ``left``'s turns is not sent again (`rewrite_history`)."""
    history_record.drop_signed_reasoning(messages)
    _append(memory_file, marks)
    if start := session_store.kept.get(_file_key(memory_file), {}).get(session_store.START_KIND):
        start["agent"] = recorded_agent(marks[0]["marker"])["agent"]
    if str(memory_file) == os.devnull:
        history_record.credit_reply(messages, left)
    session_text.refresh_soon(memory_file)


def recorded_agent(marker: str) -> dict | None:
    """What the agent mark ``marker`` holds, its ``agent`` and ``stamp``;
    None when it is another mark."""
    return _json_dict(marker[len(_AGENT_MARK):]) if marker.startswith(_AGENT_MARK) else None


def _last_mark(memory_file: Path, prefix: str) -> str | None:
    """The text after `prefix` in the newest mark that starts with it, or None."""
    return next((marker[len(prefix):] for marker in reversed(session_text.current(memory_file).marks)
                 if marker.startswith(prefix)), None)


def _json_dict(text: str | None) -> dict | None:
    """The JSON object ``text`` is, or None when it is none."""
    try:
        value = json.loads(text) if text is not None else None
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _changes_history(record: dict) -> bool:
    """Whether a record can change the replayed history: a message, or a mark
    that rewrites what was written before it."""
    marker = record.get("marker")
    return record.get("kind") == "message" or (record.get("kind") == "mark" and isinstance(marker, str) and (
        marker == "session_reset" or marker.startswith(REWRITING_MARKS)))


# How the marks that rewrite the history before them start, a session_reset apart.
_AGENT_MARK = "agent:"
REWRITING_MARKS = ("rollback_to:", "compaction:", _AGENT_MARK)


def _tagged(memory_file: Path, key: str) -> list[dict]:
    """The history ``memory_file`` replays to, each message with the ``key``
    of its record under `_TAG`."""
    with session_store.journal(memory_file) as stream:
        records = [] if stream is None else [
            {**record, "message": {**record["message"], _TAG: record.get(key)}} if record["kind"] == "message" else record
            for _, _, record in session_store.records(stream) if record is not None and replays(record)]
    return _replay(records)[0]


def _times(memory_file: Path) -> list[float | None]:
    """When each message of the history ``memory_file`` replays to was written."""
    transcript = session_text.current(memory_file)
    if transcript.repeats:
        return [message.get(_TAG) for message in _tagged(memory_file, "ts")]
    return [transcript.times[light["_entry"] - 1] if "_entry" in light else None for light in balance_orphaned_tool_calls(transcript.replay)]


def last_reply_stamp(memory_file: Path) -> dict | None:
    """The stamp of the newest assistant message in the replayed history that
    has one, or None: a reply that a rollback, reset or compaction dropped
    does not count."""
    transcript = session_text.current(memory_file)
    if not transcript.repeats:
        return transcript.reply_stamp()
    # Only a walk that undoes the repeated runs knows which replies are left.
    stamps = (message.get(_TAG) for message in reversed(_tagged(memory_file, "stamp")) if message["role"] == "assistant")
    return next((stamp for stamp in stamps if session_text.stamp_model(stamp)), None)


def load_system_prompt(memory_file: Path) -> str | None:
    """The system prompt the session's agent started with, or None when unrecorded.

    A resumed session has to send the bytes it sent before. Rebuilding the prompt
    puts a fresh clock, uptime and load average in front of an append-only
    history, so the request no longer shares a prefix with the one that built the
    conversation and every previously cached token is re-read at full price."""
    system = (_json_dict(_last_mark(memory_file, _SYSTEM_MARK)) or {}).get("system")
    return system if isinstance(system, str) and system else None


_PROMPT_SEEN_MARK = "prompt_seen:"


def prompt_fingerprint(system: str) -> str:
    return hashlib.sha256(system.encode("utf-8")).hexdigest()[:16]


def last_prompt_seen(memory_file: Path) -> str | None:
    """Fingerprint of the on-disk prompt at the newest launch, or None when no
    launch recorded one."""
    return _last_mark(memory_file, _PROMPT_SEEN_MARK) or None


def record_prompt_seen(memory_file: Path, prompt: str) -> bool:
    """Append this launch's `prompt_seen:` mark and report whether the on-disk
    prompt differs from the one the previous launch saw.

    A launch with no earlier mark reports no change: at birth the recorded
    prompt is the on-disk prompt."""
    previous = last_prompt_seen(memory_file)
    current = prompt_fingerprint(prompt)
    append_mark(memory_file, _PROMPT_SEEN_MARK + current, sync=False)
    return previous is not None and previous != current


_TURN_MODE_MARK = "turn_mode:"


def record_turn_mode(memory_file: Path, mode: str) -> str | None:
    """Note that a turn runs in ``mode`` and return the mode the previous turn
    ran in when it was a different one, else None.

    A `turn_mode:` mark is appended only when the mode changes, so the newest
    one is always the mode of the last turn. A session with no mark yet reports
    no change."""
    previous = last_turn_mode(memory_file)
    if previous == mode:
        return None
    append_mark(memory_file, _TURN_MODE_MARK + mode, sync=False)
    return previous


def last_turn_mode(memory_file: Path) -> str | None:
    """The mode the session's last turn ran in: the newest `turn_mode:` mark,
    or None when no turn has recorded one."""
    return _last_mark(memory_file, _TURN_MODE_MARK) or None


def first_turn_mode(memory_file: Path) -> str | None:
    """The mode the session's first turn ran in: the oldest `turn_mode:` mark,
    or None when no turn has recorded one."""
    return next((marker[len(_TURN_MODE_MARK):] for marker in session_text.current(memory_file).marks
                 if marker.startswith(_TURN_MODE_MARK)), None) or None


_WORKSPACE_MARK = "workspace:"


def append_workspace_mark(memory_file: Path, cwd: Path) -> None:
    """Record where the session works after a /cd, /jail add or /jail drop: the -C
    root it ran under (None without one), its working directory, and the
    /jail add binds."""
    active = jail.active()
    payload = {"root": str(active.root) if active else None, "cwd": str(cwd),
               "binds": [bind.spec() for bind in active.added] if active else []}
    append_mark(memory_file, _WORKSPACE_MARK + json.dumps(payload, separators=(",", ":")))


def last_workspace(memory_file: Path) -> dict | None:
    """The newest `workspace:` mark's payload, or None."""
    return _json_dict(_last_mark(memory_file, _WORKSPACE_MARK))


_BENCH_RESULT_MARK = "bench_result:"


def record_bench_result(memory_file: Path, row: dict) -> None:
    """Record the stats row a `js --bench` benchmark or setup chat ended a run with."""
    append_mark(memory_file, _BENCH_RESULT_MARK + json.dumps(row, separators=(",", ":"), default=str))


def bench_result(memory_file: Path) -> dict | None:
    """The newest `bench_result:` mark's row, or None."""
    return _json_dict(_last_mark(memory_file, _BENCH_RESULT_MARK))


def compaction_mark(live: list[dict], keep_from: int, *, summary: str, forced: bool = False,
                    trigger: dict | None = None, rehydrated: dict | None = None) -> tuple[str, list[dict]]:
    """The mark that compacts ``live`` down to ``summary``, ``rehydrated`` and
    the tail from ``keep_from`` on, and the history that mark leaves
    (`rewrite_history`). ``live`` is left as it is."""
    payload = {"summary": summary, "keep_from": int(keep_from), "forced": bool(forced)}
    if rehydrated is not None:
        payload["rehydrated"] = rehydrated
    if trigger is not None:
        payload["trigger"] = trigger
    marker = "compaction:" + json.dumps(payload, separators=(",", ":"))
    after = list(live)
    rewrite_history(after, marker, [], known_whole(live))
    return marker, after


_TOOL_SURFACE_MARK = 'tool_surface:'
_TOOL_LIST_MARK = 'tool_list:'


def append_tool_surface(memory_file: Path, state: dict) -> None:
    """Persist session tool visibility independently of compacted messages."""
    append_mark(memory_file, _TOOL_SURFACE_MARK + json.dumps(state, separators=(',', ':')), sync=False)


def append_tool_list(memory_file: Path, state: dict) -> None:
    """Record the tool list a chat's model calls send, as it was first sent:
    ``state`` is its scope (`version`, `agent_id`) and its `specs`."""
    append_mark(memory_file, _TOOL_LIST_MARK + json.dumps(state, separators=(',', ':')), sync=False)


def _tool_states(memory_file: Path, prefix: str) -> Iterator[dict]:
    """The states the marks under ``prefix`` hold since the last session
    reset, newest first."""
    for marker in reversed(session_text.current(memory_file).marks):
        if marker == 'session_reset':
            return
        if marker.startswith(prefix) and (state := _json_dict(marker[len(prefix):])) is not None:
            yield state


def load_tool_list(memory_file: Path, *, scope: dict) -> list[dict] | None:
    """The tool specs `append_tool_list` last recorded under ``scope`` after
    the last session reset, or None."""
    for state in _tool_states(memory_file, _TOOL_LIST_MARK):
        specs = state.get('specs')
        if (isinstance(specs, list) and all(key in state and state[key] == value for key, value in scope.items())
                and all(isinstance(spec, dict) and isinstance(spec.get('function'), dict)
                        and isinstance(spec['function'].get('name'), str) for spec in specs)):
            return specs
    return None


def load_tool_surface(memory_file: Path, *, scope: dict | None = None) -> dict | None:
    """Read the latest matching surface snapshot after the last session reset."""
    return next((state for state in _tool_states(memory_file, _TOOL_SURFACE_MARK)
                 if state.get('version') == 1
                 and all(state.get(key) == value for key, value in (scope or {}).items())), None)
