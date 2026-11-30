"""Session discovery, start metadata, titles, branches, and process-backed liveness.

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

import functools
import json
import os
import re
import shutil
import sys
import threading
import time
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
    session_store.restore_rotated(session_file)
    return SessionLease(session_file, hold)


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
) -> None:
    """Append non-message session start metadata to a conversation JSONL file.

    *agent*, *model* and *provider* are recorded so a later resume with no
    flags can come back on what was actually in use rather than the config
    default; *model* is the bare model id, *provider* the id it ran on. *parent*
    is the session file a subagent run belongs to, recorded as `parent_session`
    by its path under the sessions directory (`session_store.link_name`);
    *branched_from* is `{"session": <parent link name>, "message": <message id>}`.
    *chat* records `"chat": true` for a --chat run. *subagent* is a subagent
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


def _records(path: Path):
    try:
        with archive.open_read(path, shared_lock=True) as stream:
            lines = stream.readlines()
    except (OSError, EOFError):
        return
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield line, record


def session_title(session_file: Path) -> str | None:
    """The newest `/name` title of a session, or None."""
    title = None
    for _, record in _records(Path(session_file)):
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


# Chat-local artifacts named in records.
_BRANCH_ARTIFACTS = (paths.TOOL_RESULTS_DIR, paths.PLANS_DIR, paths.PROBES_DIR)
_ARTIFACT_REFERENCE = re.compile(
    r"(?<!`)(`*)" + re.escape(f"{paths.CHAT_TOKEN}/")
    + "(" + "|".join(map(re.escape, _BRANCH_ARTIFACTS)) + r")/([^\s\"'\\]+)"
)


def _carry_files(parent_chat: Path, branch_chat: Path, lines: list[str]) -> None:
    """Carry the images and artifacts named by ``lines`` before writing the records."""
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
        for ticks, artifact_dir, name in _ARTIFACT_REFERENCE.findall(line):
            if ticks:
                for run in re.finditer(r"`+", name):
                    if run.group() == ticks:
                        name = name[:run.start()]
                        break
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                continue
            relative = artifact_dir / relative
            source = parent_chat / relative
            target = branch_chat / relative
            stored = archive.located(source)
            if target.exists() or stored is None:
                continue
            # Check both live and archived aliases before linking or copying.
            owner = parent_chat if stored == source else archive.archive_base(parent_chat)
            if owner is None or stored.resolve() != owner.resolve() / stored.relative_to(owner):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if artifact_dir != paths.PLANS_DIR and stored == source:
                try:
                    os.link(source, target)
                except OSError:
                    pass
                else:
                    continue
            with archive.open_read(source, binary=True) as data, target.open("wb") as out:
                shutil.copyfileobj(data, out)


def branch_session(parent_file: Path, message: str, *, cwd: Path | str, agent: str | None = None,
                   mode: str | None = None) -> Path:
    """A new chat in the parent's project directory, of the parent's kind
    (`repl` for a named or subagent parent), holding the parent's records up
    to and including the message record whose id is `message`, with its branch
    point recorded. The copied records keep their ids, and the images and
    chat-local artifacts they name are carried into the branch first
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


def _session_details(path: Path) -> tuple[int, dict[str, Any] | None]:
    user_turns = 0
    metadata = None
    try:
        with archive.open_read(path, shared_lock=True) as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("kind") == "message":
                    message = record.get("message")
                    if isinstance(message, dict) and message.get("role") == "user":
                        user_turns += 1
                elif record.get("role") == "user":
                    # Sessions predating the append-only envelope stored messages
                    # directly. Keep their turn counts useful in the catalog.
                    user_turns += 1
                elif record.get("kind") == _METADATA_KIND:
                    metadata = record
    except (OSError, EOFError):
        pass
    return user_turns, metadata


def last_session_model(session_file: Path) -> str | None:
    """The model of the session's last stamp, or None when unknown.

    Sessions written before models were recorded, and those whose metadata is
    unreadable, resolve to None so the caller falls back to its own default."""
    stamp = last_stamp(Path(session_file))
    return stamp.get("model") if stamp else None


def _session_files(root: Path):
    yield from session_store.chats(root)


def catalog_sessions(sessions_root: Path) -> list[dict[str, Any]]:
    """Catalog every chat under *sessions_root*, subagent runs and swarm members included."""
    root = Path(sessions_root)
    records: list[dict[str, Any]] = []
    if not root.is_dir():
        return records
    for path in _session_files(root):
        try:
            stat = archive.stat(path)
        except OSError:
            continue
        user_turns, metadata = _session_details(path)
        folder = path.relative_to(root).parts[0]
        agent = metadata.get("agent") if metadata else None
        records.append(
            {
                "agent": agent,
                "name": session_store.display_name(path, root),
                "folder": folder,
                "path": str(path),
                "mtime": stat.st_mtime,
                "size": stat.st_size,
                "user_turns": user_turns,
                "in_flight": session_in_flight(path) is True,
                "archived": archive.is_archived(path),
                "cwd": metadata.get("cwd") if metadata else None,
                "caller_key": metadata.get("caller_key") if metadata else None,
                "job_id": metadata.get("job_id") if metadata else None,
                "model": metadata.get("model") if metadata else None,
                "mode": metadata.get("mode") if metadata else None,
                "title": session_title(path),
            }
        )
    return records


list_sessions = catalog_sessions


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
