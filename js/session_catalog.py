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
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    archive,
    media,
    messages as msgs,
    oslock,
    paths,
    providers,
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
_LIVENESS_VERSION = 1


class SessionLease:
    """One independently releasable open of a session by a process: a shared
    hold on the chat's directory (`oslock.hold_chat`)."""

    def __init__(self, session_file: Path, hold: oslock.ChatHold) -> None:
        self.session_file = session_file
        self._hold = hold

    def release(self) -> None:
        self._hold.release()

    def __enter__(self) -> SessionLease:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()


def acquire_session(session_file: Path) -> SessionLease:
    """Record one open of *session_file*: hold its chat's directory shared,
    and the home (`oslock.hold_home`). A process that holds the chat alone
    (a rotation, a worker) is waited for, said once on stderr; the chat's
    rotated files are put back once it is held."""
    session_file = Path(session_file).resolve(strict=False)
    chat = session_store.chat_of(session_file)
    if chat.is_relative_to(paths.home()):
        oslock.hold_home(paths.home())
    chat.mkdir(parents=True, exist_ok=True)
    try:
        hold = oslock.ChatHold(chat, wait=False)
    except oslock.Busy:
        msgs.warn(msgs.SESSION_WAITING, path=chat)
        hold = oslock.ChatHold(chat)
    # A chat runs in one process: a second one would run its turns and
    # subagents beside the first's and fail when it saves. A run that finds
    # the chat held when it starts runs read-only instead (`open_read_only`);
    # this is one whose chat was taken after that.
    others = oslock.holders(chat)
    if others:
        hold.release()
        msgs.warn(msgs.CHAT_OPEN_ELSEWHERE, pid=others[0], path=chat)
        raise SystemExit(2)
    session_store.restore_rotated(session_file)
    return SessionLease(session_file, hold)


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
_COPIED = (paths.WORKSPACE_FILE, paths.READS_FILE, paths.UNDO_INDEX, paths.OWN_FOLDERS_FILE)
# The directories of files a run writes once: a read-only copy gets clones of
# them (`_clone_or_copy`), never hard links, so nothing the copy's run does to
# them reaches the held chat.
_CLONED = (paths.IMAGES_DIR, paths.TOOL_RESULTS_DIR, paths.UNDO_DIR)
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
    under the journal's shared lock; the workspace record, the undo index and
    the read ledger, copied; the images, spilled results and undo copies,
    cloned (`_clone_or_copy`); and any other file inside the chat that a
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
    for relative in _IN_CHAT.findall(copy.read_text(encoding="utf-8", errors="replace")):
        source, target = chat / relative, scratch / relative
        if ".." in Path(relative).parts or not source.is_file() or target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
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


def release_session(lease: SessionLease) -> None:
    """Release exactly one acquired open, preserving concurrent opens."""
    lease.release()


def session_in_flight(session_file: Path) -> bool | None:
    """Whether a process holds *session_file*'s chat (`oslock.locked`): True
    when one does, False when none does, None when the chat's directory
    cannot be opened. Each caller chooses what None means: a listing shows
    the session as not live; anything destructive must treat it as live."""
    return oslock.locked(session_store.chat_of(Path(os.path.realpath(session_file))))


def _append_record(session_file: Path, record: dict[str, Any]) -> None:
    session_store.append(session_file, record)
    session_text.refresh(session_file)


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
    ts: float | None = None,
    chat: bool = False,
    subagent: dict[str, Any] | None = None,
    terminal: bool | None = None,
) -> None:
    """Append non-message session start metadata to a conversation JSONL file.

    *agent*, *model* and *provider* are recorded so a later resume with no
    flags can come back on what was actually in use rather than the config
    default; *model* is the bare model id, *provider* the id it ran on. *parent*
    is the session file a subagent run belongs to, recorded as `parent_session`
    by its path under the sessions directory (`session_store.link_name`);
    *branched_from* is `{"session": <parent link name>, "message": <message id>}`.
    *chat* records `"chat": true` for a --chat run. *terminal* records
    whether stdin was a terminal when js started: a person typing at a console. *subagent* is a subagent
    run's place and why it runs as it does: its depth, the agent that started
    it, its effort, where its model and effort came from (`model_from`,
    `effort_from`) and its tree's starts so far and cap."""
    record = {
        "kind": _METADATA_KIND,
        "version": _METADATA_VERSION,
        "ts": time.time() if ts is None else ts,
        "cwd": str(Path(cwd).expanduser().resolve(strict=False)),
        "home": str(paths.home()),
        "caller_key": caller_key,
        "job_id": job_id,
        "agent": agent,
        "model": model,
    }
    if provider is not None:
        record["provider"] = provider
    if mode is not None:
        record["mode"] = mode
    if command is not None:
        record["command"] = list(command)
    if chat:
        record["chat"] = True
    if terminal is not None:
        record["terminal"] = terminal
    if parent is not None:
        record["parent_session"] = session_store.link_name(Path(parent))
    if branched_from is not None:
        record["branched_from"] = branched_from
    if subagent is not None:
        record["subagent"] = dict(subagent)
    _append_record(session_file, record)


def append_title(session_file: Path, title: str) -> None:
    """Pin `title` as the session's name."""
    _append_record(session_file, {"kind": _TITLE_KIND, "ts": time.time(), "title": title})


def record_model_switch(session_file: Path, *, stamp: dict[str, Any], previous: dict[str, Any]) -> None:
    """Record a `/model` switch: `stamp` is what the session runs on now and
    `previous` what it ran on before, each shaped as an assistant message's
    stamp (model, provider, reasoning)."""
    _append_record(session_file, {"kind": _MODEL_SWITCH_KIND, "ts": time.time(),
                                  "stamp": dict(stamp), "previous": dict(previous)})


def _records(path: Path, holding: str = ""):
    """Each record of the session with its line; with ``holding``, only the
    lines that contain that text are parsed."""
    try:
        with archive.open_read(path, shared_lock=True) as stream:
            lines = stream.readlines()
    except (OSError, EOFError):
        return
    for line in lines:
        if holding not in line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield line, record


def session_title(session_file: Path) -> str | None:
    """The newest `/name` title of a session, or None. The top bar asks each
    time the file grows, so only lines that can be a title are parsed."""
    title = None
    for _, record in _records(Path(session_file), holding=f'"{_TITLE_KIND}"'):
        if record.get("kind") == _TITLE_KIND and isinstance(record.get("title"), str):
            title = record["title"]
    return title


def first_metadata(session_file: Path) -> dict[str, Any] | None:
    """The metadata of the session's first start, or None."""
    for _, record in _records(Path(session_file)):
        if record.get("kind") == _METADATA_KIND:
            return record
    return None


def last_stamp(session_file: Path) -> dict[str, Any] | None:
    """The newest model record of a session: an assistant message's stamp, a
    `/model` switch's stamp, or a start's model, whichever was written last.
    None when none exists."""
    last = None
    for _, record in _records(Path(session_file)):
        kind = record.get("kind")
        if kind in ("message", _MODEL_SWITCH_KIND) and isinstance(record.get("stamp"), dict):
            stamp = record["stamp"]
            if isinstance(stamp.get("model"), str) and stamp["model"]:
                last = stamp
        elif kind == _METADATA_KIND and isinstance(record.get("model"), str) and record["model"]:
            last = _metadata_stamp(record)
    return last


def _metadata_stamp(record: dict[str, Any]) -> dict[str, Any]:
    """The stamp a start record stands for: its model, with its provider
    when one was recorded."""
    stamp: dict[str, Any] = {"model": record["model"]}
    if isinstance(record.get("provider"), str) and record["provider"]:
        stamp["provider"] = record["provider"]
    return stamp


# A path inside a chat as a record names it (`paths.CHAT_TOKEN`).
_IN_CHAT = re.compile(re.escape(paths.CHAT_TOKEN) + r"/([^\s\"'\\]+)")


def _carry_files(parent_chat: Path, branch_chat: Path, lines: list[str]) -> None:
    """Give a branch its own link of every image and every file inside the
    parent chat (a spilled tool result) that the copied ``lines`` name,
    before the lines are written: the branch holds what its records name."""
    parts: list[dict] = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            parts.extend(media.parts_of(record))
    if parts:
        media.link_into(branch_chat, parts, sources=[parent_chat])
    for line in lines:
        for relative in _IN_CHAT.findall(line):
            source = parent_chat / relative
            target = branch_chat / relative
            if ".." in Path(relative).parts or not source.is_file() or target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)


def branch_session(parent_file: Path, message: str, *, cwd: Path | str, agent: str | None = None,
                   mode: str | None = None) -> Path:
    """A new chat in the parent's project directory, of the parent's kind
    (`repl` for a named or subagent parent), holding the parent's records up
    to and including the message record whose id is `message`, with its branch
    point recorded. The copied records keep their ids, and the images and
    spilled results they name are linked into the branch first
    (`_carry_files`). Usage records are not copied: the branch's usage
    totals start at zero."""
    parent_file = Path(parent_file)
    kept: list[str] = []
    found = False
    for line, record in _records(parent_file):
        if record.get("kind") in (_METADATA_KIND, _TITLE_KIND, usage_mod.RECORD_KIND):
            continue
        kept.append(line if line.endswith("\n") else line + "\n")
        if record.get("id") == message and session_store.on_path(record) and record.get("kind") != "mark":
            found = True
            break
    if not found:
        raise ValueError(msgs.SESSION_BRANCH_NO_MESSAGE.said(path=parent_file, message=message))
    parent_chat = session_store.chat_of(parent_file)
    kind = session_store.chat_kind(parent_chat.name) if not session_store.is_subagent(parent_file) else None
    branch = session_store.claim(session_store.folder_for_chat(parent_file), kind or "repl")
    _carry_files(parent_chat, session_store.chat_of(branch), kept)
    with branch.open("a", encoding="utf-8") as stream:
        stream.writelines(kept)
        stream.flush()
        os.fsync(stream.fileno())
    stamp = last_stamp(branch)
    record_session_start(branch, cwd=cwd, agent=agent, model=stamp.get("model") if stamp else None,
                         provider=stamp.get("provider") if stamp else None, mode=mode,
                         chat=bool((first_metadata(parent_file) or {}).get("chat")),
                         branched_from={"session": session_store.link_name(parent_file), "message": message})
    return branch


def last_session_model(session_file: Path) -> str | None:
    """The model of the session's last stamp, or None when unknown.

    Sessions written before models were recorded, and those whose metadata is
    unreadable, resolve to None so the caller falls back to its own default."""
    stamp = last_stamp(Path(session_file))
    return stamp.get("model") if stamp else None


session_leases = threading.local()


def session_scope(func):
    """Release every saved session activated during one CLI entry point."""

    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        leases = getattr(session_leases, "items", None)
        if leases is None:
            leases = []
            session_leases.items = leases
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
    announce_generated: bool = False,
    model: str | None = None,
) -> None:
    if cfg.session_file == Path(os.devnull):
        return
    effective_key = caller_key if caller_key is not None else getattr(session_leases, "caller_key", None)
    start = getattr(session_leases, "start", None) or {}
    provider, bare = _recorded_model(model, cfg)
    options = current()
    lease = acquire_session(cfg.session_file)
    session_leases.items.append(lease)
    record_session_start(
        cfg.session_file,
        cwd=Path.cwd(),
        caller_key=effective_key,
        # A --chat run with no --agent has no persona: its agent is "none".
        agent="none" if options.chat and options.agent is None else cfg.agent_id,
        model=bare,
        provider=provider,
        mode=start.get("mode"),
        command=start.get("command"),
        chat=options.chat,
        terminal=start.get("terminal"),
    )
    if announce_generated:
        _announce_generated_session(cfg)


def _announce_generated_session(cfg: Config) -> None:
    payload = {
        "js_session": {
            "agent": cfg.agent_id,
            "session_id": session_store.session_hint_arg(cfg),
            "path": str(cfg.session_file.resolve(strict=False)),
        }
    }
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), file=sys.stderr)


def _recorded_model(model: str | None, cfg: Config) -> tuple[str | None, str | None]:
    """(provider, model id) a session start records for the --model value
    `model`, or for the configured model when there is none. A value without a
    known provider prefix records no provider: which one it lands on is
    resolved later."""
    if not model:
        return cfg.provider_id, cfg.model
    try:
        provider, bare = providers.parse_model_prefix(model)
    except ValueError:
        return None, model
    return provider, bare
