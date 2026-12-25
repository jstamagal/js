"""Start metadata, titles, branches, and process-backed liveness.

Conversation files remain append-only JSONL.  Session metadata is an ignored
control record in that same stream, one per start: the directory, agent and
model, how it was started (`repl`, `-p`, `pipe`, `subagent`, `commit`) and the
command line; a subagent run names its parent session, a branch its parent
session and the id of the message it split at. `/name` appends a title record;
`/model` appends a model_switch record with the stamp it switched to and the
one it left.
Every record carries an `id` and a `parent` (`js.session_store`). A process
in a chat holds the chat's directory (`js.oslock`); a chat is live while it is
held.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    archive,
    media,
    memory,
    messages as msgs,
    oslock,
    paths,
    session_store,
    session_text,
    usage as usage_mod,
)
from .cli_options import current, invocation

if TYPE_CHECKING:
    from .config import Config

_METADATA_KIND = session_store.START_KIND
_METADATA_VERSION = 3
_TITLE_KIND = "title"
_MODEL_SWITCH_KIND = "model_switch"
# How often a held chat without a known holder is looked at again: one that
# only looks whether the chat is in use holds it for a moment, and Android
# tells no holder at all.
_LOOKS = 10
_LOOK_SECONDS = 0.02


def acquire_session(session_file: Path) -> oslock.ChatHold:
    """Record one open of *session_file*: hold its chat's directory shared
    until the hold is released. A process that holds the chat alone
    (a rotation, a worker) is waited for, said once on stderr; the chat's
    rotated files are put back once it is held. A chat another js runs is
    refused, `SystemExit` 2: a second one would run its turns and subagents
    beside the first's and fail when it saves."""
    session_file = Path(session_file).resolve(strict=False)
    chat = session_store.chat_of(session_file)
    chat.mkdir(parents=True, exist_ok=True)
    for _ in range(_LOOKS):
        try:
            hold = oslock.ChatHold(chat, wait=False)
        except oslock.Busy:
            msgs.warn(msgs.SESSION_WAITING, path=chat)
            hold = oslock.ChatHold(chat)
        if hold.alone():
            session_store.restore_rotated(session_file)
            return hold
        if others := oslock.holders(chat):
            msgs.warn(msgs.CHAT_OPEN_ELSEWHERE, pid=others[0], path=chat)
            raise SystemExit(2)
        time.sleep(_LOOK_SECONDS)
    msgs.warn(msgs.CHAT_OPEN_SOMEWHERE, path=chat)
    raise SystemExit(2)


def holder(session_file: Path) -> int | None:
    """The pid of another process that holds *session_file*'s chat
    (`oslock.holders`), or None when no other process does."""
    others = oslock.holders(session_store.chat_of(Path(session_file).resolve(strict=False)))
    return others[0] if others else None


@dataclass(frozen=True)
class ReadOnly:
    """What a run on a chat another process holds works from: ``held`` is
    the held chat's session file and ``pid`` the process holding it."""

    held: Path
    pid: int


# Each read-only copy this process made (`open_read_only`), by its session file.
_read_only: dict[Path, ReadOnly] = {}
# The files of a chat that change in place: a read-only copy gets copies.
_COPIED = (paths.WORKSPACE_FILE, paths.READS_FILE, paths.OWN_FOLDERS_FILE)
# The directories of files a run writes once: a read-only copy gets clones of
# them (`_clone_or_copy`), never hard links, so nothing the copy's run does to
# them reaches the held chat.
_CLONED = (paths.IMAGES_DIR, paths.TOOL_RESULTS_DIR)
# linux/fs.h FICLONE: the target shares the source's blocks copy-on-write.
_FICLONE = 0x40049409


def _clone_or_copy(source: str, target: str) -> None:
    """``source`` at ``target`` as a file of its own: a copy-on-write clone
    where the filesystem makes one (btrfs, XFS), so a big result costs no
    space until one side changes, else a full copy."""
    try:
        with open(source, "rb") as src, open(target, "wb") as dst:
            fcntl.ioctl(dst.fileno(), _FICLONE, src.fileno())
        shutil.copystat(source, target)
    except OSError:
        shutil.copy2(source, target)


def open_read_only(session_file: Path, pid: int) -> Path:
    """The session file of a copy of the chat of *session_file*, which
    process *pid* holds, for a run that resumes it without writing to it.
    The copy is in a directory of its own under the scratch directory, named
    like the chat, and holds what a resume reads: the session file, copied
    under the journal's shared lock; the workspace record and the read
    ledger, copied; the images and spilled results, cloned (`_clone_or_copy`); and any other file inside the chat that a
    record names (`_IN_CHAT`), copied. Every file is the copy's own: nothing
    the run does in it changes the held chat. Logs, kernels and subagent chats
    are left out."""
    held = Path(session_file).resolve(strict=False)
    chat = session_store.chat_of(held)
    scratch = Path(tempfile.mkdtemp(prefix="read-only-", dir=paths.tmp_dir())) / chat.name
    scratch.mkdir()
    copy = session_store.session_file_of(scratch)
    with oslock.held(held, oslock.SHARED):
        shutil.copyfile(held, copy)
    for name in _COPIED:
        if (chat / name).is_file():
            shutil.copyfile(chat / name, scratch / name)
    for name in _CLONED:
        if (chat / name).is_dir():
            # A file the holder removes while this copies is left out.
            with contextlib.suppress(shutil.Error):
                shutil.copytree(chat / name, scratch / name, symlinks=True, copy_function=_clone_or_copy)
    for source, target in _named_files(copy.read_text(encoding="utf-8", errors="replace"), chat, scratch):
        with contextlib.suppress(OSError):
            shutil.copy2(source, target)
    _read_only[copy] = ReadOnly(held, pid)
    return copy


def close_read_only(copy: Path) -> None:
    """Remove the read-only copy whose session file is *copy*
    (`open_read_only`), with the scratch directory it is in."""
    _read_only.pop(Path(copy), None)
    shutil.rmtree(Path(copy).parent.parent, ignore_errors=True)


def read_only(session_file: Path) -> ReadOnly | None:
    """What *session_file* is a read-only copy of (`open_read_only`), or None
    when it is a chat of its own."""
    return _read_only.get(Path(session_file))


def session_in_flight(session_file: Path) -> bool | None:
    """Whether a process holds *session_file*'s chat (`oslock.locked`): True
    when one does, False when none does, None when the chat's directory
    cannot be opened. Each caller chooses what None means: a listing shows
    the session as not live; anything destructive must treat it as live."""
    return oslock.locked(session_store.chat_of(Path(os.path.realpath(session_file))))


def record_session_start(
    session_file: Path,
    *,
    cwd: Path | str,
    caller_key: str | None = None,
    job_id: str | int | None = None,
    agent: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    mode: str | None = None,
    command: list[str] | None = None,
    parent: Path | str | None = None,
    branched_from: dict[str, Any] | None = None,
    chat: bool = False,
    subagent: dict[str, Any] | None = None,
    by_hand: bool | None = None,
    handover: Sequence[dict[str, Any]] = (),
) -> None:
    """Append non-message session start metadata to a conversation JSONL file.

    *agent*, *model* and *provider* are recorded so a later resume with no
    flags can come back on what was actually in use rather than the config
    default; *model* is the bare model id, *provider* the id it ran on. *parent*
    is the session file a subagent run belongs to, recorded as `parent_session`
    by its path under the sessions directory (`session_store.link_name`);
    *branched_from* is `{"session": <parent link name>, "message": <message id>}`.
    *chat* records `"chat": true` for a --chat run. *by_hand* records
    whether a person started the run, whose messages are then typed (`last_typed`). *subagent* is a subagent
    run's place and why it runs as it does: its depth, the agent that started
    it, its effort, where its model and effort came from (`model_from`,
    `effort_from`) and its tree's starts so far and cap. *handover* are the
    marks of a session that goes on as another agent (`memory.agent_marks`),
    in the same write."""
    record = {
        "kind": _METADATA_KIND,
        "version": _METADATA_VERSION,
        "ts": time.time(),
        "cwd": str(Path(cwd).expanduser().resolve(strict=False)),
        "home": str(paths.home()),
        "caller_key": caller_key,
        "job_id": job_id,
        "agent": agent,
        "model": model,
    }
    optional = {
        "provider": provider, "mode": mode, "command": command, "chat": chat or None, "by_hand": by_hand,
        "parent_session": None if parent is None else session_store.link_name(Path(parent)),
        "branched_from": branched_from, "subagent": subagent,
    }
    record |= {key: value for key, value in optional.items() if value is not None}
    started = session_store.append_all(session_file, [record, *handover], sync=False)[0]
    # A chat that has its text gets it anew with the message that follows.
    if not session_store.text_path(session_file).exists():
        session_text.refresh(session_file, index=None)
    title = session_text.current(session_file).last_title
    session_store.kept[session_store.file_key(str(session_file))] = {
        _METADATA_KIND: started, **({_TITLE_KIND: title} if title else {})}


def append_title(session_file: Path, title: str, *, auto: bool = False) -> None:
    """Pin `title` as the session's name; ``auto``: js wrote it, and may replace it."""
    session_store.kept.setdefault(session_store.file_key(str(session_file)), {})[_TITLE_KIND] = session_store.append(
        session_file, {"kind": _TITLE_KIND, "ts": time.time(), "title": title, **({"auto": True} if auto else {})})
    # Taken in here: the top bar is drawn again before the thread has read it.
    session_text.title_shown(session_file)
    session_text.refresh_soon(session_file)


def record_model_switch(session_file: Path, *, stamp: dict[str, Any], previous: dict[str, Any]) -> None:
    """Record a `/model` switch: `stamp` is what the session runs on now and
    `previous` what it ran on before, each shaped as an assistant message's
    stamp (model, provider, reasoning). Nothing is written when they are the
    same or the chat keeps no file."""
    if stamp == previous or session_file == Path(os.devnull):
        return
    session_store.append(session_file, {"kind": _MODEL_SWITCH_KIND, "ts": time.time(),
                                        "stamp": dict(stamp), "previous": dict(previous)})
    session_text.refresh_soon(session_file)


def session_title(session_file: Path) -> str | None:
    """The newest `/name` title of a session, or None."""
    return session_text.current(session_file).title


def first_metadata(session_file: Path) -> dict[str, Any] | None:
    """The metadata of the session's first start, or None."""
    return session_text.current(session_file).first_start


def last_agent(session_file: Path) -> str | None:
    """The agent the session is with: the one of its last start, or the one
    it went on as since (`memory.agent_marks`). None when none is recorded."""
    return session_text.current(session_file).last_agent


# The agent of a --chat run without a persona, in the chat's record.
NO_AGENT = "none"


def agent_of(cfg: Config) -> str:
    """The agent a run on ``cfg`` is recorded with."""
    options = current()
    return NO_AGENT if options.chat and options.agent is None else cfg.agent_id


def agent_left(session_file: Path, agent: str) -> str | None:
    """The agent the session is with, when that is not ``agent``, whose run
    goes on with it."""
    last = last_agent(session_file)
    return last if last != agent else None


def run_from_a_shell() -> bool:
    """Whether js is the foreground command of a shell somebody types in: such
    a shell gives each command a process group of its own, a script or another
    program leaves js in its own group, or off the terminal."""
    try:
        terminal = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
        try:
            return os.tcgetpgrp(terminal) == os.getpgrp() != os.getpgid(os.getppid())
        finally:
            os.close(terminal)
    except OSError:
        return False


def last_typed(agent: str | None = None) -> Path | None:
    """The chat a person typed in last, in any project: a message of a REPL,
    of an ACP client, or of a `-p` run from a shell. With ``agent`` only one
    that is with it now. A subagent's or a swarm agent's chat is in the
    directory of the chat or run it belongs to, and is not looked at."""
    best, at = None, 0.0
    for changed, file in session_store.latest_changed():
        # A chat is written to after it was typed in, so none from here on was
        # typed in later.
        if changed < at:
            break
        chat = session_text.current(file)
        if chat.typed_ts > at and (chat.entries or chat.base) and agent in (None, chat.last_agent):
            best, at = file, chat.typed_ts
    return best


def last_stamp(session_file: Path) -> dict[str, Any] | None:
    """The newest model record of a session: an assistant message's stamp, the
    stamp of a `/model` switch or of a change of agent, or a start's model,
    whichever was written last.
    None when none exists."""
    return session_text.current(session_file).last_stamp


# A path inside a chat as a record names it (`paths.CHAT_TOKEN`).
_IN_CHAT = re.escape(paths.CHAT_TOKEN) + r"/([^\s\"'\\\]]+)"


def _named_files(text: str, chat: Path, into: Path) -> Iterator[tuple[Path, Path]]:
    """Each file inside ``chat`` that the records in ``text`` name and the chat
    ``into`` has not, and its place there, whose directory is made."""
    for relative in re.findall(_IN_CHAT, text):
        source, target = chat / relative, into / relative
        if ".." not in Path(relative).parts and source.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            yield source, target


def _carry_files(parent_chat: Path, branch_chat: Path, lines: list[str], parts: list[dict]) -> None:
    """Give a branch its own link of every image (``parts``) and every file
    inside the parent chat (a spilled tool result) that the copied ``lines``
    name, before the lines are written: the branch holds what its records name."""
    if parts:
        media.link_into(branch_chat, parts, sources=[parent_chat])
    for line in lines:
        for source, target in _named_files(line, parent_chat, branch_chat):
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)


def branch_session(parent_file: Path, message: str, *, cwd: Path | str, agent: str | None = None,
                   mode: str | None = None) -> Path:
    """A new chat in the parent's project directory, of the parent's kind
    (`repl` for a named or subagent parent), holding the parent's records up
    to and including the message or mark whose id is `message`, with its branch
    point recorded. The copied records keep their ids, and the images and
    spilled results they name are linked into the branch first
    (`_carry_files`). Usage records are not copied: the branch's usage
    totals start at zero. The branch is the agent's the parent was with at
    that message, ``agent``'s when the parent names none."""
    parent_file = Path(parent_file)
    kept: list[str] = []
    parts: list[dict] = []
    try:
        with archive.open_read(parent_file, binary=True) as stream:
            for _, data, record in session_store.records(stream):
                if record is None:
                    continue
                line = data.decode("utf-8", "replace")
                if record.get("kind") == _METADATA_KIND:
                    agent = record.get("agent") or agent
                elif record.get("kind") == "mark" and (mark := memory.recorded_agent(str(record.get("marker")))):
                    agent = mark["agent"]
                if record.get("kind") in (
                        _METADATA_KIND, _TITLE_KIND, usage_mod.RECORD_KIND):
                    continue
                kept.append(line if line.endswith("\n") else line + "\n")
                parts += media.parts_of(record)
                if record.get("id") == message and session_store.on_path(record):
                    break
            else:
                raise ValueError(msgs.SESSION_BRANCH_NO_MESSAGE.said(path=parent_file, message=message))
    except (OSError, EOFError):
        raise ValueError(msgs.SESSION_BRANCH_NO_MESSAGE.said(path=parent_file, message=message)) from None
    parent_chat = session_store.chat_of(parent_file)
    kind = session_store.chat_kind(parent_chat.name) if not session_store.is_subagent(parent_file) else None
    branch = session_store.claim(session_store.folder_for_chat(parent_file), kind or "repl")
    _carry_files(parent_chat, session_store.chat_of(branch), kept, parts)
    with branch.open("a", encoding="utf-8") as stream:
        stream.writelines(kept)
        stream.flush()
        os.fsync(stream.fileno())
    stamp = last_stamp(branch) or {}
    record_session_start(branch, cwd=cwd, agent=agent, model=stamp.get("model"), provider=stamp.get("provider"), mode=mode,
                         chat=bool((first_metadata(parent_file) or {}).get("chat")),
                         branched_from={"session": session_store.link_name(parent_file), "message": message})
    return branch


session_leases = threading.local()


def session_scope(func):
    """Release every saved session activated during one CLI entry point."""

    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        leases = vars(session_leases).setdefault("items", [])
        start = len(leases)
        old_caller_key = getattr(session_leases, "caller_key", None)
        old_start = getattr(session_leases, "start", None)
        try:
            with invocation(current()):
                return func(*args, **kwargs)
        finally:
            while len(leases) > start:
                leases.pop().release()
            session_leases.caller_key = old_caller_key
            session_leases.start = old_start

    return wrapped


def activate_saved_session(
    cfg: Config,
    *,
    caller_key: str | None = None,
    handover: Sequence[dict[str, Any]] = (),
) -> None:
    """Hold the chat of ``cfg``'s settled run until the process ends, and
    record its start, with the ``handover`` to its agent when the chat was
    another's (`record_session_start`)."""
    if str(cfg.session_file) == os.devnull:
        return
    effective_key = caller_key if caller_key is not None else getattr(session_leases, "caller_key", None)
    start = getattr(session_leases, "start", None) or {}
    options = current()
    session_leases.items.append(acquire_session(cfg.session_file))
    record_session_start(
        cfg.session_file,
        cwd=start.get("cwd") or Path.cwd(),
        caller_key=effective_key,
        agent=agent_of(cfg),
        model=cfg.model,
        provider=cfg.provider_id,
        mode=start.get("mode"),
        command=start.get("command"),
        chat=options.chat,
        # Nobody types in what a js tool runs.
        by_hand=start.get("by_hand") and "JS_WORK" not in os.environ,
        handover=handover,
    )


def announce_generated_session(cfg: Config) -> None:
    """The stderr line that names a chat js named itself, for a program that ran it."""
    payload = {
        "js_session": {
            "agent": cfg.agent_id,
            "session_id": session_store.session_hint_arg(cfg),
            "path": str(cfg.session_file.resolve(strict=False)),
        }
    }
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), file=sys.stderr)
