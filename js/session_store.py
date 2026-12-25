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
as given. A swarm run and a `js --bench` run each have a directory of their
own, kind `swarm` or `bench`, holding one directory per member and no record
of its own (`RUN_KINDS`).

A name resolves in the project's directory first, then in the start
directory's own, then in every project's; in each, a run's members are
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
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from . import archive, atomic, media, messages as msgs, oslock, paths

if TYPE_CHECKING:
    from .config import Config

SESSION_FILE = paths.SESSION_FILE
_GENERATED = "(?:" + "|".join(paths.CHAT_KINDS) + r")-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}(?:-\d+)?"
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
    `defaultagent-02/do-01`; a chat that is no subagent run's, its name."""
    parts = str(session_file).split("/")
    at = len(parts) - 2
    names = [parts[at]]
    while at >= 3 and parts[at - 1] == paths.AGENTS_DIR and parts[at - 3] == paths.AGENTS_DIR:
        at -= 2
        names.append(parts[at])
    return "/".join(reversed(names))


def is_generated(name: str) -> bool:
    """Whether a chat name is one js generated (`paths.chat_name`)."""
    return bool(re.fullmatch(_GENERATED, name))


def is_subagent(session_file: Path) -> bool:
    """Whether `session_file` is a subagent run's, by where it is filed."""
    chat = chat_of(session_file)
    return chat.parent.name == paths.AGENTS_DIR and bool(_SUBAGENT.fullmatch(chat.name))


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
    if str(session_file) == os.devnull:
        return False
    chat = chat_of(session_file)
    if not chat.is_dir() or oslock.holds_chat(chat):
        return _restore_files(session_file)
    try:
        hold = oslock.ChatHold(chat, wait=False)
    except oslock.Busy:
        msgs.warn(msgs.SESSION_WAITING, path=chat)
        hold = oslock.ChatHold(chat)
    with hold:
        return _restore_files(session_file)


def _restore_files(session_file: Path) -> bool:
    rotated = archive.is_archived(session_file)
    for live in archive.archived_under(chat_of(session_file)):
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


def _claim_first(candidate: Callable[[int], Path], start: int = 1) -> Path:
    """The first of ``candidate(start)``, ``candidate(start + 1)``... that was
    free, held by creating the directory, so two processes never get the same one."""
    candidate(start).parent.mkdir(parents=True, exist_ok=True)
    for number in range(start, start + _CLAIM_TRIES):
        directory = candidate(number)
        with contextlib.suppress(FileExistsError):
            directory.mkdir()
            return directory
    raise RuntimeError(msgs.SESSION_NOT_RESERVED.said(directory=candidate(start).parent))


def _claimed(chat: Path) -> Path:
    session_file = session_file_of(chat)
    session_file.touch(exist_ok=False)
    return session_file


def claim_dir(folder: Path, kind: str, now: float | None = None) -> Path:
    """Claim a new directory of `kind` in `folder` under a generated name
    (`paths.chat_name`)."""
    started = datetime.fromtimestamp(time.time() if now is None else now)
    return _claim_first(lambda number: folder / paths.chat_name(kind, started, number))


def claim(folder: Path, kind: str, now: float | None = None) -> Path:
    """Claim a new chat of `kind` in `folder` (`claim_dir`) and return its
    empty session file."""
    return _claimed(claim_dir(folder, kind, now))


def claim_subagent(parent_chat: Path, agent: str) -> Path:
    """Claim the next run directory of subagent `agent` in the chat
    `parent_chat` and return its empty session file."""
    runs = Path(parent_chat) / paths.AGENTS_DIR
    own = f"{paths.agent_slug(agent)}-"
    taken = [int(number) for name in (os.listdir(runs) if runs.is_dir() else ())
             if (number := name.removeprefix(own)) != name and number.isdecimal()]
    return _claimed(_claim_first(lambda number: paths.subagent_dir(parent_chat, agent, number), max(taken, default=0) + 1))


def named(folder: Path, name: str | Path) -> Path:
    """The session file of the chat named `name` in `folder`, created empty
    when it is not there yet. A name that cannot be one is refused (`check_name`)."""
    check_name(str(name))
    chat = Path(folder) / name
    chat.mkdir(parents=True, exist_ok=True)
    session_file = session_file_of(chat)
    if not archive.exists(session_file):
        session_file.touch()
    return session_file


def _child_dirs(directory: Path) -> list[Path]:
    """The directories in `directory`, live or only in its archive mirror
    (`js.archive`), hidden names left out."""
    names: set[str] = set()
    for place in (directory, archive.archive_base(directory)):
        if place is None:
            continue
        with contextlib.suppress(OSError):
            names.update(entry.name for entry in place.iterdir()
                         if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith("."))
    return [directory / name for name in sorted(names)]


def with_runs(chat: Path) -> list[Path]:
    """The record of the chat `chat` and of every subagent run inside it,
    each in its own `agents/<name>/`."""
    found = [session_file_of(chat)]
    for run in _child_dirs(chat / paths.AGENTS_DIR):
        if archive.exists(session_file_of(run)):
            found.extend(with_runs(run))
    return found


# The kinds of a run directory: one that holds a chat per member.
RUN_KINDS = ("swarm", "bench")


def _is_run(entry: Path) -> bool:
    """Whether `entry` is a run directory: a generated name of a run kind,
    and no record of its own (a chat of kind `bench` from before bench runs
    had directories has one)."""
    return chat_kind(entry.name) in RUN_KINDS and not archive.exists(session_file_of(entry))


def chats_in(folder: Path) -> list[Path]:
    """The record of each top-level chat in the project directory `folder`
    and of each member of its runs, live or rotated, without their
    subagent runs."""
    found: list[Path] = []
    for entry in _child_dirs(folder):
        record = session_file_of(entry)
        if archive.exists(record):
            found.append(record)
        elif chat_kind(entry.name) in RUN_KINDS:
            found.extend(session_file_of(member) for member in _child_dirs(entry)
                         if archive.exists(session_file_of(member)))
    return found


def chats(root: Path | None = None) -> list[Path]:
    """The record of every chat under the sessions directory `root`
    (default: the home's), live or rotated, in exactly the shapes js makes:
    `<project>/<chat>/session.jsonl`, `<project>/<swarm or bench run>/<member>/session.jsonl`,
    and `agents/<name>/session.jsonl` under any of them. Nothing else named
    `session.jsonl` is one."""
    root = paths.sessions_root() if root is None else Path(root)
    return [record for folder in _child_dirs(root) if is_folder_name(folder.name)
            for chat in chats_in(folder) for record in with_runs(chat_of(chat))]


def _in(folder: Path, relative: Path) -> list[Path]:
    """The chats `relative` names in `folder`: the one at that path, else
    the run members of that name."""
    found = folder / relative / SESSION_FILE
    if archive.exists(found):
        return [found]
    runs = sorted(entry for kind in RUN_KINDS for entry in folder.glob(f"{kind}-*") if entry.is_dir() and _is_run(entry))
    return [found for run in runs if archive.exists(found := run / relative / SESSION_FILE)]


def _one(session: str, found: list[Path]) -> Path | None:
    if len(found) > 1:
        raise AmbiguousSession(session, found)
    return found[0] if found else None


def started_in(session_file: Path) -> str | None:
    """The start directory the session's first record names, or None when
    its first record is not a start record."""
    try:
        with archive.open_read(session_file, binary=True) as stream:
            _, _, record = next(records(stream), (0, "", None))
    except OSError:
        return None
    if record is None or record.get("kind") != START_KIND:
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
    return _search(session, lambda folder: _in(folder, relative), current, start)


def find_run(name: str, current: Path, start: Path | None = None) -> Path | None:
    """The `js --bench` run directory named `name`
    (`bench-YYYY-MM-DD-HH-MM[-N]`), or None, looked for as `find` looks for
    a chat."""
    if chat_kind(name) != "bench":
        return None
    return _search(name, lambda folder: [run] if (run := folder / name).is_dir() and _is_run(run) else [],
                   current, start)


def _search(name: str, lookup, current: Path, start: Path | None) -> Path | None:
    """What `lookup` finds for `name` in `current`, then in `start`'s own
    project directory, then in every other one."""
    start = None if start is None else Path(start).expanduser().resolve(strict=False)
    own = folder_for(start) if start is not None else None
    near = [current] if own is None or own == current else [current, own]
    for folder in near:
        found = _one(name, lookup(folder))
        if found is not None:
            return found
    others = [folder for folder in folders() if folder not in near]
    return _one(name, [path for folder in others for path in lookup(folder)])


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
    return str(session_file).removeprefix(f"{paths.sessions_root()}/")


def linked_file(name: str) -> Path:
    """The session file a `link_name` names."""
    return paths.sessions_root() / name


def point_label(number: int) -> str:
    """A message number as the transcript and the picker show it: `#0031`."""
    return f"#{number:04d}"


def display_name(session_file: Path) -> str:
    """The name `--session` takes for this file: its chat's path under its
    project's directory."""
    chat, root = str(chat_of(session_file)), f"{paths.sessions_root()}/"
    if not chat.startswith(root):
        return str(session_file)
    project, _, name = chat[len(root):].partition("/")
    return name or project


# The last start, with the agent the chat has now, and the title of each chat
# this process runs, by `file_key` and kind: what a save puts back into a file
# that lost them.
kept: dict[str, dict[str, dict[str, Any]]] = {}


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
    latest = {"chat": link_name(chat_of(session_file)), "session_name": display_name(session_file)}
    atomic.write(agent_state_dir / "latest.json", (json.dumps(latest, separators=(",", ":")) + "\n").encode("utf-8"))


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


# --- the journal ------------------------------------------------------------------

_ID_BYTES = 4
_PATH_KINDS = frozenset({"message", "mark"})
_HEAD = re.compile(rb'^\{"id":"([^"]+)","parent":(?:null|"[^"]*"),"(kind|role)":"([^"]*)"')
_CACHED_CHAINS = 64


def on_path(record: dict) -> bool:
    """Whether a record is on the conversation path: a message or a mark, or a
    bare message of a session that predates the record envelope."""
    kind = record.get("kind")
    return kind in _PATH_KINDS or (kind is None and "role" in record)


def loads(text: str | bytes) -> Any:
    """The JSON ``text`` holds, ValueError when it is none; bytes that are not
    UTF-8 are replaced. pydantic's parser, a third of the work of Python's,
    reads it once js has it loaded. What that one refuses (a lone surrogate,
    deep nesting) Python's may still read; what it reads, it reads the same."""
    core = sys.modules.get("pydantic_core")
    if core is not None:
        try:
            return core.from_json(text)
        except (ValueError, AttributeError):    # one still being imported has no names yet
            pass
    return json.loads(text.decode("utf-8", "replace") if isinstance(text, bytes) else text)


# How many bytes of lines are read at a time.
_BLOCK = 1 << 20


def records(stream: IO[bytes], start: int = 0, mend: Callable[[dict], dict] | None = None, *,
            wanted: Callable[[bytes], bool] | None = None) -> Iterator[tuple[int, bytes, dict[str, Any] | None]]:
    """Each line of the session file open as ``stream`` from the byte
    ``start`` on: the offset it ends at, its bytes and its record, None when it
    holds none. Every reader of a session file goes through here. Only LF ends
    a line, and bytes that are not UTF-8 (a torn character from a crashed
    writer) are replaced, so they never make the file unreadable. A last line
    with no LF is left out unless it holds a record: a writer may still be in
    it. A line ``wanted`` turns down is left out and costs no parsing. ``mend``
    gets each record that may hold a lone surrogate, which pydantic's parser
    refuses, and gives the one to use."""
    stream.seek(start)
    while lines := stream.readlines(_BLOCK):
        if stream.tell() - start >= _BLOCK:
            import pydantic_core  # noqa: F401 - what it saves on this much repays its import
        fast = getattr(sys.modules.get("pydantic_core"), "from_json", None)
        for line in lines:
            start += len(line)
            if wanted is not None and not wanted(line):
                continue
            try:
                if fast is None:
                    raise ValueError
                record = fast(line)
            except ValueError:
                try:
                    record = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    record = None
                if mend is not None and isinstance(record, dict):
                    record = mend(record)
            if not isinstance(record, dict):
                if not line.endswith(b"\n"):
                    return
                record = None
            yield start, line, record


def new_id(taken: set[str]) -> str:
    while True:
        candidate = secrets.token_hex(_ID_BYTES)
        if candidate not in taken:
            return candidate


def _head(line: bytes) -> tuple[str | None, bool]:
    """The id of the record in ``line``, None without one, and whether it is
    on the conversation path."""
    head = _HEAD.match(line)
    if head is not None:
        return head[1].decode("utf-8", errors="replace"), (
            head[2] == b"role" or head[3].decode("utf-8", errors="replace") in _PATH_KINDS)
    if b'"id"' in line:
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            record = None
        if isinstance(record, dict) and isinstance(record.get("id"), str):
            return record["id"], on_path(record)
    return None, False


@dataclass
class _Chain:
    """The ids of one session file and the id of its last path record, read up
    to ``offset``, the end of its last complete line."""

    device: int
    inode: int
    offset: int = 0
    taken: set[str | None] = field(default_factory=set)
    leaf: str | None = None

    def feed(self, lines: list[bytes]) -> None:
        # An id js wrote is eight digits at the start of the line.
        self.taken.update([
            line[7:15].decode("ascii") if line[15:26] == b'","parent":' and line[7:15].isalnum() and line[:7] == b'{"id":"'
            else _head(line)[0] for line in lines])
        self.leaf = next((record_id for record_id, path in map(_head, reversed(lines)) if path), self.leaf)


# Held only to look a chain up or put it back: the file's own lock
# (`journal`) keeps the writers of one file apart, and a writer of
# another must not wait for this one's fsync.
_chains_lock = threading.Lock()
_chains: OrderedDict[str, _Chain] = OrderedDict()


def know_ids(session_file: Path, stream: IO[bytes], offset: int, ids: Iterable[str], leaf: str | None) -> None:
    """Take from a reader of the file open as ``stream`` what an append would
    read it again for: its ``ids`` and that of its last path record, up to ``offset``."""
    stream.seek(offset - 1)
    if stream.read(1) != b"\n":
        return
    info = os.fstat(stream.fileno())
    with _chains_lock:
        _chains.setdefault(file_key(str(session_file)), _Chain(info.st_dev, info.st_ino, offset, set(ids), leaf))


def _chain(key: str, stream: IO[bytes]) -> tuple[_Chain, int]:
    """The chain of the file open as ``stream``, brought up to its end, and
    the file's size: past the chain's offset when the file ends inside a line."""
    info = os.fstat(stream.fileno())
    with _chains_lock:
        chain = _chains.get(key)
        if chain is None or (chain.device, chain.inode) != (info.st_dev, info.st_ino) or info.st_size < chain.offset:
            chain = _chains[key] = _Chain(info.st_dev, info.st_ino)
        _chains.move_to_end(key)
        while len(_chains) > _CACHED_CHAINS:
            _chains.popitem(last=False)
    stream.seek(chain.offset)
    while lines := stream.readlines(_BLOCK):
        if not lines[-1].endswith(b"\n"):
            del lines[-1]
        chain.feed(lines)
        chain.offset += sum(map(len, lines))
    return chain, info.st_size


def _open_locked(session_file: Path, *, create: bool) -> IO[bytes]:
    """`session_file` open to read and append under the exclusive lock, on the
    file the path names: a rotation that moved it to the archive while this
    waited for the lock leaves it on the unlinked old inode, where a write is
    lost, so it is put back and opened again. Only the first try creates a
    file."""
    for attempt in range(3):
        if not session_file.exists():
            restore_rotated(session_file)
        flags = os.O_RDWR | os.O_APPEND | os.O_CLOEXEC | (os.O_CREAT if create and not attempt else 0)
        stream = open(os.open(session_file, flags, 0o666), "a+b")
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            opened = os.fstat(stream.fileno())
            try:
                named = os.stat(session_file)
            except FileNotFoundError:
                named = None
            if named is not None and (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino):
                return stream
        except BaseException:
            stream.close()
            raise
        stream.close()
    raise OSError(errno.ESTALE, "session file kept being replaced", str(session_file))


# The journals each thread holds, by `file_key`: the stream `journal` opened.
_held = threading.local()


@contextlib.contextmanager
def journal(session_file: Path, *, create: bool = False) -> Iterator[IO[bytes] | None]:
    """Hold the journal `session_file` exclusive for this thread, and give
    the stream, open to read and append, that it is read and written through
    meanwhile; no other open, in this process or another, gets in. Held
    again by the same thread, it is the same stream. A rotated journal is put
    back first. None when there is no such file, unless `create` makes it."""
    held = _held.__dict__
    key = file_key(str(session_file))
    if key in held:
        yield held[key]
        return
    try:
        opened = _open_locked(Path(session_file), create=create)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    with opened as stream:
        held[key] = stream
        try:
            yield stream
        finally:
            del held[key]


@functools.lru_cache(maxsize=4096)
def file_key(session_file: str) -> str:
    """The resolved path that names ``session_file`` in this process's
    per-file state. Resolved once per path: a session file does not move
    under a running js."""
    return str(Path(session_file).resolve(strict=False))


def _write(stream: IO[bytes], data: bytes) -> None:
    """Append ``data`` past the stream's buffer, so a write that fails leaves
    nothing in it to be written later."""
    rest = memoryview(data)
    try:
        while rest:
            rest = rest[os.write(stream.fileno(), rest):]
    finally:
        stream.seek(0, os.SEEK_END)


# The thread that puts saved records on the disk, so a turn sends its next
# request meanwhile, and what went wrong there, by `file_key`.
@functools.cache
def _disk() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(1, "js-disk")


_disk_errors: dict[str, OSError] = {}
_encode = json.JSONEncoder(separators=(",", ":"), default=str).encode


def _sync(session_file: Path, key: str) -> None:
    try:
        with open(session_file, "rb") as stream:
            os.fsync(stream.fileno())
    except FileNotFoundError:
        pass    # deleted, or moved to the archive, which syncs its own copy
    except OSError as error:
        _disk_errors[key] = error


def append(session_file: Path, record: dict[str, Any], *, sync: bool = True) -> dict[str, Any]:
    """Append `record` to `session_file` (`append_all`); returns it as written."""
    return append_all(session_file, [record], sync=sync)[0]


def append_all(session_file: Path, records: list[dict[str, Any]], *, sync: bool = True) -> list[dict[str, Any]]:
    """Append `records` to `session_file` under its lock in one write, each
    with a fresh id and its parent, once the images they name are linked into
    the chat's `images/` (`js.media`; OSError when one cannot be). All of
    them are written or, when the write fails, none. Returns the records as
    written. Records for os.devnull, the file of a session that is not saved,
    are discarded. The fsync follows on a thread of its own; one that failed
    is raised by the file's next append, which writes nothing. ``sync=False``
    leaves it to the next append that has one, which covers the whole file:
    for bookkeeping a message always follows."""
    session_file = Path(session_file)
    if str(session_file) == os.devnull:
        return [dict(record) for record in records]
    session_file.parent.mkdir(parents=True, exist_ok=True)
    parts = [part for record in records for part in media.parts_of(record)]
    if parts:
        # The images first: a record must never be durable while its image is not.
        media.link_into(chat_of(session_file), parts)
    with journal(session_file, create=True) as stream:
        key = file_key(str(session_file))
        if key in _disk_errors:
            raise _disk_errors.pop(key)
        chain, size = _chain(key, stream)
        written, leaf = [], chain.leaf
        for record in records:
            record_id = new_id(chain.taken)
            chain.taken.add(record_id)
            written.append({"id": record_id, "parent": leaf,
                            **{key: value for key, value in record.items() if key not in ("id", "parent")}})
            if on_path(record):
                leaf = record_id
        # A line a crashed writer left unfinished is closed first, so these
        # records do not run into it.
        data = b"\n" if size > chain.offset else b""
        data += "".join([_encode(record) + "\n" for record in written]).encode("utf-8")
        try:
            _write(stream, data)
        except OSError:
            # Half a save must not stand: a rollback mark without the messages
            # that follow it would drop them on the next load.
            with contextlib.suppress(OSError):
                os.truncate(session_file, size)
            raise
        chain.leaf = leaf
        chain.offset = size + len(data)
    if sync:
        try:
            _disk().submit(_sync, session_file, key)
        except RuntimeError:    # the interpreter is ending: its threads take no more work
            _sync(session_file, key)
    return written


def work_dir(agent_id: str, session_file: Path | None) -> Path:
    """The workspace js gives agent ``agent_id`` in the chat of
    ``session_file``: the one the chat records (`paths.WORKSPACE_FILE`), else
    the first free `paths.chat_work_dir`, claimed by creating it and then
    recorded, so no two chats share one and a resume gets the same. A record
    naming a place outside the home's `home/` (a chat of an earlier layout)
    is replaced by a new claim. A run that saves no chat works in the agent's
    own `home/<agent>/`."""
    agent = agent_id or "none"
    if session_file is None or str(session_file) == os.devnull:
        directory = paths.work_dir() / paths.agent_slug(agent)
        directory.mkdir(parents=True, exist_ok=True)
        return directory
    chat = chat_of(Path(session_file))
    record = chat / paths.WORKSPACE_FILE
    recorded = _recorded_workspace(record)
    if recorded is not None:
        recorded.mkdir(parents=True, exist_ok=True)
        return recorded
    name = display_name(Path(session_file))
    # A chat outside the sessions directory is named by its own directory.
    if Path(name).is_absolute():
        name = chat_label(Path(session_file))
    directory = _claim_first(lambda number: paths.chat_work_dir(agent, name, number))
    chat.mkdir(parents=True, exist_ok=True)
    text = str(directory).removeprefix(f"{paths.home()}/") + "\n"
    try:
        fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        taken = _recorded_workspace(record)
        if taken is not None:
            # Another process gave this chat its workspace first.
            directory.rmdir()
            return taken
        # The record names no workspace of the layout: this claim replaces it.
        atomic.write(record, text.encode("utf-8"))
        return directory
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
    return directory


def _recorded_workspace(record: Path) -> Path | None:
    """The workspace a chat's `WORKSPACE_FILE` records, or None when it
    records none inside the home's `home/` (`paths.work_dir`)."""
    try:
        text = record.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    work = paths.work_dir()
    parts = Path(text).parts
    return work.joinpath(*parts[1:]) if len(parts) > 1 and parts[0] == work.name and ".." not in parts else None


def session_hint_arg(cfg: Config) -> str:
    """The `--session` value that resumes `cfg`'s chat."""
    return display_name(cfg.session_file)
