"""Where chats live and how a name finds one.

Chats are filed by the project they were started in
(`paths.project_namespace`: the project root, or the start directory outside
any project), one directory each (`paths.chat_dir`):

    ~/.js/var/sessions/<slug>/<chat>/session.jsonl   the record, append-only
    ~/.js/var/sessions/<slug>/<chat>/session.txt     its readable transcript (js.session_text)
    ~/.js/var/sessions/<slug>/<chat>/agents/<name>-NN/   each subagent run it started

The slug is the project's absolute path with `/` and `_` replaced by `-`, so
every project directory's name starts with `-`: a run in
`~/monorepo/packages/dingus` files its chats in `-home-me-monorepo`. Each
chat's start record holds the directory it started in. A generated name is
`<kind>-YYYY-MM-DD-HH-MM` in local time, `-2`, `-3` for later chats of that
kind in that minute; js claims it by creating the directory. A name a caller
gives (`--session NAME`, a swarm spec's `session`) is the directory's name
as given. A swarm run has a directory of its own, kind `swarm`, holding one
directory per member.

A name resolves in the project's directory first, then in the start
directory's own, then in every project's; in each, a swarm run's members are
found by their own names too. A name found in more than one other place is
refused with the paths.

Every record of a session file carries an `id`, eight hex digits unique within
the file, and a `parent`. The message and mark records form the conversation
path: each one's parent is the id of the message or mark before it in the file,
null for the first. A start or title record's parent is the message or mark it
was written after; nothing names it as parent. `id` and `parent` are the first
two keys of every record `append` writes. A branch is a new chat whose copied
records keep their ids, so the parent's message it split at is named by id.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import functools
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Set
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import archive, journal_tail, media, messages as msgs, oslock, paths

if TYPE_CHECKING:
    from .config import Config

SESSION_FILE = paths.SESSION_FILE
_GENERATED = re.compile("(?:" + "|".join(paths.CHAT_KINDS) + r")-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}(?:-\d+)?")
_SUBAGENT = re.compile(r".+-\d{2,}")
# The kind of a session's start record (`js.session_catalog.record_session_start`).
START_KIND = "session_metadata"
_CLAIM_TRIES = 1000


class AmbiguousSession(ValueError):
    """A session name that more than one place holds."""

    def __init__(self, session: str, found: list[Path]) -> None:
        self.found = found
        super().__init__(msgs.SESSION_AMBIGUOUS.said(session=session, paths=", ".join(str(p) for p in found)))


slug = paths.project_slug


def folder_for(directory: Path | str) -> Path:
    return paths.sessions_root() / slug(directory)


def project_folder(directory: Path | str) -> Path:
    """The directory for chats started in `directory`: its project's
    (`paths.project_namespace`)."""
    return folder_for(paths.project_namespace(Path(directory).expanduser()))


def is_folder_name(name: str) -> bool:
    """Whether a sessions/ entry name is a project directory."""
    return name.startswith("-")


def folders() -> list[Path]:
    root = paths.sessions_root()
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    return [entry for entry in entries if is_folder_name(entry.name) and entry.is_dir()]


def folder_for_chat(session_file: Path) -> Path:
    """The project directory the chat of `session_file` is filed in."""
    try:
        relative = Path(session_file).relative_to(paths.sessions_root())
    except ValueError:
        return chat_of(session_file).parent
    return paths.sessions_root() / relative.parts[0]


def chat_of(session_file: Path) -> Path:
    """The chat directory of `session_file`."""
    return Path(session_file).parent


def session_file_of(chat: Path) -> Path:
    return Path(chat) / SESSION_FILE


def is_session_file(path: Path) -> bool:
    """Whether `path` names a chat's record, by its name."""
    return Path(path).name == SESSION_FILE


def chat_label(session_file: Path) -> str:
    """The chat's own name: its directory's."""
    return chat_of(session_file).name


def run_path(session_file: Path) -> str:
    """A subagent run's path from the chat that started the tree: the run
    directories down to it, without their `agents/`, as
    `defaultagent-02/coder-01`; a chat that is no subagent run's, its name."""
    chat = chat_of(session_file)
    names = [chat.name]
    while chat.parent.name == paths.AGENTS_DIR and chat.parent.parent.parent.name == paths.AGENTS_DIR:
        chat = chat.parent.parent
        names.append(chat.name)
    return "/".join(reversed(names))


def is_generated(name: str) -> bool:
    """Whether a chat name is one js generated (`paths.chat_name`)."""
    return bool(_GENERATED.fullmatch(name))


def is_subagent(session_file: Path) -> bool:
    """Whether `session_file` is a subagent run's, by where it is filed."""
    chat = chat_of(session_file)
    return chat.parent.name == paths.AGENTS_DIR and bool(_SUBAGENT.fullmatch(chat.name))


def is_task(name: str) -> bool:
    """Whether a chat name is a subagent run's with no parent chat (kind `task`)."""
    return is_generated(name) and name.startswith("task-")


def is_named(session_file: Path) -> bool:
    """Whether the chat of `session_file` has a name someone gave it
    (`--session NAME`): neither a generated name nor a subagent run's."""
    name = chat_label(session_file)
    return bool(name) and not is_generated(name) and not is_subagent(session_file)


def chat_kind(name: str) -> str | None:
    """The kind a generated chat name starts with, None for any other name."""
    return name.split("-", 1)[0] if is_generated(name) else None


def text_path(session_file: Path) -> Path:
    return chat_of(session_file) / paths.TEXT_FILE


def restore_rotated(session_file: Path) -> bool:
    """Bring a rotated chat (`js rotate`) back to its live paths, every file
    of its directory, and say so on stderr. True when its record was rotated.
    It holds the chat's directory while it does, so a rotation of the chat
    under way is waited for, not raced."""
    session_file = Path(session_file)
    if session_file == Path(os.devnull):
        return False
    chat = chat_of(session_file)
    if not chat.is_dir() or oslock.holds_chat(chat):
        return _restore_files(session_file)
    with oslock.hold_chat(chat):
        return _restore_files(session_file)


def _restore_files(session_file: Path) -> bool:
    rotated = archive.is_archived(session_file)
    for live in archive.files_under(chat_of(session_file), "*"):
        if archive.is_archived(live):
            archive.restore(live)
    if rotated:
        msgs.warn(msgs.SESSION_RESTORED, path=session_file)
    return rotated


_NAME_BYTES_MAX = 255


def name_problem(name: str) -> str | None:
    """Why `name` cannot be a chat directory's name as given, or None. A
    name must be a directory name that comes back the same through
    `--session`, the index and the picker."""
    if not name:
        return "it is empty"
    if name in (".", ".."):
        return "it is . or .."
    if "/" in name or "\\" in name:
        return "it holds a path separator"
    if name != name.strip():
        return "it starts or ends with white space"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return "it holds a control character"
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        return "it is not UTF-8"
    if len(encoded) > _NAME_BYTES_MAX:
        return f"it is longer than {_NAME_BYTES_MAX} bytes"
    if name == SESSION_FILE:
        return f"{SESSION_FILE} is a chat's record, not a chat"
    return None


def check_name(name: str) -> str:
    """`name`, or ValueError saying why it cannot be a chat's name (`name_problem`)."""
    why = name_problem(name)
    if why is not None:
        raise ValueError(msgs.SESSION_NAME_REFUSED.said(session=name, why=why))
    return name


def hold_home_for(path: Path) -> None:
    """Hold the home for the rest of the process (`oslock.hold_home`) when
    `path` is in it, before anything is made there."""
    if Path(os.path.abspath(path)).is_relative_to(paths.home()):
        oslock.hold_home(paths.home())


def _new_dir(path: Path) -> bool:
    try:
        path.mkdir()
    except FileExistsError:
        return False
    return True


def _claimed(chat: Path) -> Path:
    session_file = session_file_of(chat)
    with session_file.open("x", encoding="utf-8"):
        pass
    return session_file


def claim_dir(folder: Path, kind: str, now: float | None = None) -> Path:
    """Claim a new directory of `kind` in `folder` under a generated name
    (`paths.chat_name`). The name is held by creating the directory, so two
    processes never get the same one."""
    started = datetime.fromtimestamp(time.time() if now is None else now)
    hold_home_for(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, _CLAIM_TRIES + 1):
        chat = folder / paths.chat_name(kind, started, number)
        if _new_dir(chat):
            return chat
    raise RuntimeError(msgs.SESSION_NOT_RESERVED.said(directory=folder))


def claim(folder: Path, kind: str, now: float | None = None) -> Path:
    """Claim a new chat of `kind` in `folder` (`claim_dir`) and return its
    empty session file."""
    return _claimed(claim_dir(folder, kind, now))


def claim_subagent(parent_chat: Path, agent: str) -> Path:
    """Claim the next run directory of subagent `agent` in the chat
    `parent_chat` and return its empty session file."""
    hold_home_for(Path(parent_chat))
    (Path(parent_chat) / paths.AGENTS_DIR).mkdir(parents=True, exist_ok=True)
    for number in range(1, _CLAIM_TRIES + 1):
        chat = paths.subagent_dir(parent_chat, agent, number)
        if _new_dir(chat):
            return _claimed(chat)
    raise RuntimeError(msgs.SESSION_NOT_RESERVED.said(directory=Path(parent_chat) / paths.AGENTS_DIR))


def named(folder: Path, name: str | Path) -> Path:
    """The session file of the chat named `name` in `folder`, created empty
    when it is not there yet. A name that cannot be one is refused (`check_name`)."""
    check_name(str(name))
    hold_home_for(Path(folder))
    chat = Path(folder) / name
    chat.mkdir(parents=True, exist_ok=True)
    session_file = session_file_of(chat)
    if not archive.exists(session_file):
        with session_file.open("a", encoding="utf-8"):
            pass
    return session_file


def _child_dirs(directory: Path) -> list[Path]:
    """The directories in `directory`, live or only in its archive mirror
    (`js.archive`). Callers identify sessions by their record files."""
    names: set[str] = set()
    for place in (directory, archive.archive_base(directory)):
        if place is None:
            continue
        with contextlib.suppress(OSError):
            names.update(entry.name for entry in place.iterdir()
                         if entry.is_dir() and not entry.is_symlink())
    return [directory / name for name in sorted(names)]


def with_runs(chat: Path) -> list[Path]:
    """The record of the chat `chat` and of every subagent run inside it,
    each in its own `agents/<name>/`."""
    found = [session_file_of(chat)]
    for run in _child_dirs(chat / paths.AGENTS_DIR):
        if archive.exists(session_file_of(run)):
            found.extend(with_runs(run))
    return found


def chats_in(folder: Path) -> list[Path]:
    """The record of each top-level chat in the project directory `folder`
    and of each member of its swarm runs, live or rotated, without their
    subagent runs."""
    found: list[Path] = []
    for entry in _child_dirs(folder):
        record = session_file_of(entry)
        if archive.exists(record):
            found.append(record)
        elif entry.name.startswith("swarm-") and is_generated(entry.name):
            found.extend(session_file_of(member) for member in _child_dirs(entry)
                         if archive.exists(session_file_of(member)))
    return found


def chats(root: Path | None = None) -> list[Path]:
    """The record of every chat under the sessions directory `root`
    (default: the home's), live or rotated, in exactly the shapes js makes:
    `<project>/<chat>/session.jsonl`, `<project>/swarm-<time>/<member>/session.jsonl`,
    and `agents/<name>/session.jsonl` under any of them. Nothing else named
    `session.jsonl` is one."""
    root = paths.sessions_root() if root is None else Path(root)
    return [record for folder in _child_dirs(root) if is_folder_name(folder.name)
            for chat in chats_in(folder) for record in with_runs(chat_of(chat))]


def _named(folder: Path, relative: Path) -> Path | None:
    candidate = folder / relative / SESSION_FILE
    return candidate if archive.exists(candidate) else None


def _swarms(folder: Path) -> list[Path]:
    """The swarm run directories in a project's directory."""
    try:
        return sorted(entry for entry in folder.glob("swarm-*") if entry.is_dir() and is_generated(entry.name))
    except OSError:
        return []


def _in(folder: Path, relative: Path) -> list[Path]:
    """The chats `relative` names in `folder`: the one at that path, else
    the swarm members of that name."""
    found = _named(folder, relative)
    if found is not None:
        return [found]
    return [path for swarm in _swarms(folder) if (path := _named(swarm, relative)) is not None]


def _one(session: str, found: list[Path]) -> Path | None:
    if len(found) > 1:
        raise AmbiguousSession(session, found)
    return found[0] if found else None


def started_in(session_file: Path) -> str | None:
    """The start directory the session's first record names, or None when
    its first record is not a start record."""
    try:
        with archive.open_read(session_file, binary=True, shared_lock=True) as stream:
            line = stream.readline()
        record = json.loads(line)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("kind") != START_KIND:
        return None
    cwd = record.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def find(session: str, relative: Path, current: Path, start: Path | None = None) -> Path | None:
    """The session file of the existing chat a validated relative name names,
    or None.

    `current` is the project's directory and `start` the directory the run
    started in: the chat is looked for in `current`, then in `start`'s own
    directory, then in every project's; in each, at that path and among its
    swarm runs' members. More than one in one place, or in the others, is
    refused."""
    start = None if start is None else Path(start).expanduser().resolve(strict=False)
    own = folder_for(start) if start is not None else None
    near = [current] if own is None or own == current else [current, own]
    for folder in near:
        found = _one(session, _in(folder, relative))
        if found is not None:
            return found
    others = [folder for folder in folders() if folder not in near]
    return _one(session, [path for folder in others for path in _in(folder, relative)])


def branch_parent(metadata: Any) -> tuple[str, Any] | None:
    """The parent session file and branch point a start record names, or None
    when the record is not a branch's start.

    The point is the `message` of the record's `branched_from`: the id of the
    message record `js.session_catalog.branch_session` split at. The file is
    an absolute path (`linked_file`)."""
    branch = metadata.get("branched_from") if isinstance(metadata, dict) else None
    if not isinstance(branch, dict) or not isinstance(branch.get("session"), str):
        return None
    return str(linked_file(branch["session"])), branch.get("message")


def link_name(session_file: Path) -> str:
    """How one record names another chat's session file: its path under the
    sessions directory, so the link survives the home moving."""
    try:
        return Path(session_file).relative_to(paths.sessions_root()).as_posix()
    except ValueError:
        return str(session_file)


def linked_file(name: str) -> Path:
    """The session file a `link_name` names."""
    return paths.sessions_root() / name


def point_label(number: int) -> str:
    """A message number as the transcript and the picker show it: `#0031`."""
    return f"#{number:04d}"


def display_name(session_file: Path, root: Path | None = None) -> str:
    """The name `--session` takes for this file: its chat's path under its
    project's directory."""
    try:
        relative = chat_of(session_file).relative_to(paths.sessions_root() if root is None else root)
    except ValueError:
        return str(session_file)
    parts = relative.parts
    return "/".join(parts[1:] if len(parts) > 1 else parts)


def write_latest(agent_state_dir: Path, session_file: Path) -> None:
    """Record `session_file` as this agent's most recent session, for --last.
    A `latest.json` of the layout before one directory per chat is left as it
    is: js does not change the files of that layout."""
    try:
        before = json.loads((agent_state_dir / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        before = None
    if isinstance(before, dict) and "chat" not in before:
        return
    agent_state_dir.mkdir(parents=True, exist_ok=True)
    tmp = agent_state_dir / f".latest.{secrets.token_hex(6)}.tmp"
    tmp.write_text(
        json.dumps({"chat": link_name(chat_of(session_file)), "session_name": display_name(session_file)},
                   separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, agent_state_dir / "latest.json")


def read_latest(agent_state_dir: Path) -> Path | None:
    """This agent's most recent session file, or None when it is gone."""
    try:
        payload = json.loads((agent_state_dir / "latest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    chat = payload.get("chat") if isinstance(payload, dict) else None
    if not isinstance(chat, str) or not chat or Path(chat).is_absolute() or ".." in Path(chat).parts:
        return None
    session_file = session_file_of(linked_file(chat))
    return session_file if archive.exists(session_file) else None


# --- record ids ------------------------------------------------------------------

_ID_BYTES = 4
_PATH_KINDS = frozenset({"message", "mark"})
_HEAD = re.compile(rb'^\{"id":"([^"]+)","parent":(?:null|"[^"]*"),"(kind|role)":"([^"]*)"')
_CACHED_CHAINS = 64
_PREAD_CHUNK = 1 << 20


def on_path(record: dict) -> bool:
    """Whether a record is on the conversation path: a message or a mark, or a
    bare message of a session that predates the record envelope."""
    kind = record.get("kind")
    return kind in _PATH_KINDS or (kind is None and "role" in record)


def new_id(taken: set[str], reserved: Set[str] = frozenset()) -> str:
    while True:
        candidate = secrets.token_hex(_ID_BYTES)
        if candidate not in taken and candidate not in reserved:
            return candidate


@dataclass
class _Chain:
    """The ids of one session file and the id of its last path record."""

    device: int
    inode: int
    offset: int = 0
    taken: set[str] = field(default_factory=set)
    leaf: str | None = None

    def feed(self, line: bytes) -> None:
        head = _HEAD.match(line) if line.endswith(b"}") else None
        if head is not None:
            record_id = head.group(1).decode("utf-8", errors="replace")
            path = head.group(2) == b"role" or head.group(3).decode("utf-8", errors="replace") in _PATH_KINDS
        elif b'"id"' in line:
            try:
                record = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                return
            if not isinstance(record, dict) or not isinstance(record.get("id"), str):
                return
            record_id, path = record["id"], on_path(record)
        else:
            return
        self.taken.add(record_id)
        if path:
            self.leaf = record_id


_chains_lock = threading.Lock()
_chains: OrderedDict[str, _Chain] = OrderedDict()


def _chain(key: str, fd: int) -> tuple[_Chain, bool]:
    """The chain of the file open at `fd`, brought up to its end, and whether
    the file ends inside a line."""
    info = os.fstat(fd)
    chain = _chains.pop(key, None)
    if chain is None or (chain.device, chain.inode) != (info.st_dev, info.st_ino) or info.st_size < chain.offset:
        chain = _Chain(info.st_dev, info.st_ino)
    # Chunked: a cold cache on a 100+ MB session must not load the whole
    # file at once just to collect ids. The
    # read position advances by bytes READ; `chain.offset` stays at the byte
    # after the last complete line, so a torn tail is re-fed on the next
    # append. Chunks split on LF only, so a boundary inside a multibyte
    # character cannot corrupt a line; the carry holds one partial line
    # (bounded by the record size, never the file size).
    read = chain.offset
    carry = b""
    while read < info.st_size:
        chunk = os.pread(fd, min(_PREAD_CHUNK, info.st_size - read), read)
        if not chunk:
            break
        read += len(chunk)
        data = carry + chunk
        fed = data.rfind(b"\n") + 1
        for line in data[:fed].split(b"\n")[:-1]:
            chain.feed(line)
        carry = data[fed:]
        if fed:
            chain.offset = read - len(carry)
    _chains[key] = chain
    while len(_chains) > _CACHED_CHAINS:
        _chains.popitem(last=False)
    return chain, chain.offset < info.st_size


def _encode(record: dict) -> bytes:
    return (json.dumps(record, separators=(",", ":"), default=str) + "\n").encode("utf-8")


def _linked(record: dict, record_id: str, parent: str | None) -> dict:
    return {"id": record_id, "parent": parent, **{k: v for k, v in record.items() if k not in ("id", "parent")}}


def _open_locked(session_file: Path, mode: str, *, restore: bool = True, **open_kw):
    """Open `session_file`, take the exclusive lock, and make sure the
    descriptor still names the file the path names. A rotation that moved it
    to the archive while we waited leaves us locked on the unlinked old inode;
    a write there is lost. Reopen and relock until the descriptor is the
    named file. Under this thread's own hold (`journal`) it only opens."""
    if oslock.holds_journal(session_file):
        stream = open(session_file, mode, **open_kw)
        if "a" in mode:
            stream.seek(0, os.SEEK_END)
        return stream
    attempt_mode = mode
    for attempt in range(3):
        if attempt and restore:
            # `js rotate` may have moved it to the archive under our lock wait.
            restore_rotated(session_file)
        stream = open(session_file, attempt_mode, **open_kw)
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            opened = os.fstat(stream.fileno())
            try:
                named = os.stat(session_file)
            except FileNotFoundError:
                named = None
            if named is not None and (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino):
                if "a" in mode and attempt_mode != mode:
                    # The retry lost O_APPEND (r+b); a write would land at the
                    # front of the file. Seek to the end instead.
                    stream.seek(0, os.SEEK_END)
                return stream
        except BaseException:
            stream.close()
            raise
        stream.close()
        attempt_mode = mode.replace("a", "r")
    raise OSError(errno.ESTALE, "session file kept being replaced", str(session_file))


@contextlib.contextmanager
def journal(session_file: Path, *, restore: bool = True):
    """Hold the journal `session_file` exclusive for this thread, reentrantly
    (`oslock.hold_journal`): every read and append it makes meanwhile, and
    no other open, in this process or another, gets in. A file that is not
    there is not held. With ``restore=False``, a rotated journal stays archived."""
    session_file = Path(session_file)
    if session_file == Path(os.devnull):
        yield
        return
    if restore and not session_file.exists():
        restore_rotated(session_file)
    if not session_file.exists():
        yield
        return
    opened = contextlib.nullcontext()
    if not oslock.holds_journal(session_file):
        try:
            opened = _open_locked(session_file, "rb", restore=restore)
        except FileNotFoundError:
            if restore:
                raise
            yield
            return
    with oslock.hold_journal(session_file, opened):
        yield


@functools.lru_cache(maxsize=4096)
def file_key(session_file: str) -> str:
    """The resolved path that names ``session_file`` in this process's
    per-file state. Resolved once per path: a session file does not move
    under a running js."""
    return str(Path(session_file).resolve(strict=False))


def append(session_file: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Append one record and return it with its assigned id and parent."""
    session_file = Path(session_file)
    if session_file == Path(os.devnull):
        return dict(record)
    return _append_records(session_file, [record])[0]


def append_group(session_file: Path, records: Iterable[dict]) -> list[str]:
    """Commit related records together and return their ids."""
    session_file = Path(session_file)
    if session_file == Path(os.devnull):
        return []
    return [record["id"] for record in _append_records(session_file, records)]


def _append_records(session_file: Path, records: Iterable[dict]) -> list[dict]:
    records = list(records)
    if not records:
        return []
    session_file.parent.mkdir(parents=True, exist_ok=True)
    if not session_file.exists():
        restore_rotated(session_file)
    for record in records:
        parts = media.parts_of(record)
        if parts:
            # The images first: a record must never be durable while its image is not.
            media.link_into(chat_of(session_file), parts)
    key = file_key(str(session_file))
    with _open_locked(session_file, "a+b", buffering=0) as stream:
        fd = stream.fileno()
        journal_tail.recover(session_file, fd)
        with _chains_lock:
            chain, torn = _chain(key, fd)
        parent = chain.leaf
        rows = []
        ids = set()
        separator = b""
        start = os.fstat(fd).st_size
        if torn:
            # A legacy writer may have left a complete final object without
            # its LF, or an incomplete object. Only the former can be a parent.
            stream.seek(chain.offset)
            tail = stream.read(start - chain.offset)
            try:
                final = json.loads(tail.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                separator = b"!\n"
            else:
                separator = b"\n"
                if isinstance(final, dict) and isinstance(final.get("id"), str):
                    ids.add(final["id"])
                    if on_path(final):
                        parent = final["id"]
        for record in records:
            record_id = new_id(chain.taken, ids)
            ids.add(record_id)
            rows.append(_linked(record, record_id, parent))
            if on_path(record):
                parent = record_id
        data = separator + b"".join(map(_encode, rows))
        journal_tail.write(session_file, stream, data, start)
        chain.taken.update(ids)
        chain.leaf = parent
        chain.offset = start + len(data)
    return rows


def link_lines(lines: Iterable[str]) -> tuple[list[str], int]:
    """`lines` of a session file with an id and a parent given to every record
    that has none, and how many were given one. A line that is not a JSON
    object is kept as it is."""
    taken: set[str] = set()
    records: list[tuple[str, dict | None]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            record = None
        record = record if isinstance(record, dict) else None
        if record is not None and isinstance(record.get("id"), str):
            taken.add(record["id"])
        records.append((line, record))
    out: list[str] = []
    leaf: str | None = None
    given = 0
    for line, record in records:
        if record is None:
            out.append(line if line.endswith("\n") else line + "\n")
            continue
        if isinstance(record.get("id"), str):
            out.append(line if line.endswith("\n") else line + "\n")
        else:
            record = _linked(record, new_id(taken), leaf)
            taken.add(record["id"])
            given += 1
            out.append(_encode(record).decode("utf-8"))
        if on_path(record):
            leaf = record["id"]
    return out, given


def link_file(session_file: Path) -> int:
    """Rewrite `session_file` once with an id and a parent on every record that
    has none, keeping its modification time. Returns how many records were
    given one; with none to give, the file is left untouched."""
    session_file = Path(session_file)
    with _open_locked(session_file, "r+", encoding="utf-8", errors="surrogateescape") as stream:
        journal_tail.recover(session_file, stream.fileno())
        info = os.fstat(stream.fileno())
        lines, given = link_lines(stream)
        if not given:
            return 0
        staging = session_file.with_name(f".{session_file.name}.{secrets.token_hex(4)}.tmp")
        with open(staging, "w", encoding="utf-8", errors="surrogateescape") as out:
            out.writelines(lines)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(staging, info.st_mode & 0o7777)
        os.utime(staging, ns=(info.st_atime_ns, info.st_mtime_ns))
        archive._fsync_dir(session_file.parent)
        os.replace(staging, session_file)
    return given


def work_dir(agent_id: str, session_file: Path | None) -> Path:
    """The workspace js gives agent ``agent_id`` in the chat of
    ``session_file``: the one the chat records (`paths.WORKSPACE_FILE`), else
    the first free `paths.chat_work_dir`, claimed by creating it and then
    recorded, so no two chats share one and a resume gets the same. A record
    naming a place outside the home's `home/` (a chat of an earlier layout)
    is replaced by a new claim. A run that saves no chat works in the agent's
    own `home/<agent>/`."""
    agent = agent_id or "none"
    if session_file is None or Path(session_file) == Path(os.devnull):
        directory = paths.work_dir() / agent.replace(":", "-")
        directory.mkdir(parents=True, exist_ok=True)
        return directory
    chat = chat_of(Path(session_file))
    record = chat / paths.WORKSPACE_FILE
    recorded = _recorded_workspace(record)
    if recorded is not None:
        recorded.mkdir(parents=True, exist_ok=True)
        return recorded
    chat.mkdir(parents=True, exist_ok=True)
    while True:
        fd = os.open(record, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            # A publisher replaces the record. Waiters on its old inode
            # reopen it before reading or making another claim.
            try:
                named = record.stat()
            except FileNotFoundError:
                continue
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino):
                return _claim_workspace(agent, Path(session_file), record)
        finally:
            os.close(fd)


def _claim_workspace(agent: str, session_file: Path, record: Path) -> Path:
    recorded = _recorded_workspace(record)
    if recorded is not None:
        recorded.mkdir(parents=True, exist_ok=True)
        return recorded
    name = display_name(session_file)
    # A chat outside the sessions directory is named by its own directory.
    if Path(name).is_absolute():
        name = chat_label(session_file)
    for number in range(1, _CLAIM_TRIES + 1):
        directory = paths.chat_work_dir(agent, name, number)
        directory.parent.mkdir(parents=True, exist_ok=True)
        if not _new_dir(directory):
            continue
        staged = record.with_name(f".{record.name}.{secrets.token_hex(4)}")
        try:
            with staged.open("x", encoding="utf-8") as stream:
                stream.write(directory.relative_to(paths.home()).as_posix() + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, record)
        except OSError:
            with contextlib.suppress(OSError):
                directory.rmdir()
            raise
        finally:
            with contextlib.suppress(OSError):
                staged.unlink(missing_ok=True)
        return directory
    raise RuntimeError(msgs.SESSION_NOT_RESERVED.said(directory=paths.chat_work_dir(agent, name).parent))


def _recorded_workspace(record: Path) -> Path | None:
    """The workspace a chat's `WORKSPACE_FILE` records, or None when it
    records none inside the home's `home/` (`paths.work_dir`)."""
    try:
        text = record.read_text(encoding="utf-8")
    except OSError:
        return None
    return workspace_from_pointer(text)


def workspace_from_pointer(text: str) -> Path | None:
    """The home-relative workspace named in a chat's workspace record."""
    text = text.strip()
    relative = Path(text)
    if not text or relative.is_absolute() or ".." in relative.parts:
        return None
    path = paths.home() / relative
    return path if path != paths.work_dir() and path.is_relative_to(paths.work_dir()) else None


def session_hint_arg(cfg: Config) -> str:
    """The `--session` value that resumes `cfg`'s chat."""
    return display_name(cfg.session_file)
