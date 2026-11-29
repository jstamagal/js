"""The rules of `js cleanup`, as code: no model call, the same answer every
run.

A workspace is a directory agents work in (each agent's `~/.js/home/<agent>`,
whose pieces are its chats' workspaces, each harness directory of
`~/inbox/agents`). Each directory at its top is one piece of work; each loose file at its top is gathered by the day it was last modified.
A piece of work moves through stages on a clock counted from its newest file
modification:

- live, in the workspace, untouched, until `CLEANUP_ARCHIVE_AGE_MAX`;
- archived: moved to the workspace's archive area, outside the workspace,
  with its junk gone. Text is kept as plain files. A build directory gives up
  its configuration, compiler identification, build information, compile
  commands, test log, the text an agent left in it and its finished programs
  and shared libraries, then goes. Every other binary goes. A linked git
  worktree is retired once its repository has its work, with a patch of what
  the repository lacks written first;
- gzipped at `CLEANUP_GZIP_AGE_MAX`: each file compressed in place, one `.gz`
  per file, `NAME` becoming `NAME.gz` whatever it was, so `report.txt` and
  `report.txt.gz` beside it become two files;
- tarred at `CLEANUP_TAR_AGE_MAX`: one `.tar` beside the index, for good.

Each stage change leaves the piece whole in one stage or the other when it is
interrupted, and the next run finishes or undoes it. The archive area holds
the index of what is archived (`INDEX.md`, never compressed), what each stage
did to each piece (`records/<piece>.json`) and the descriptions the cleanup
agent writes (`descriptions/<piece>.md`). The workspace's `INDEX.md` keeps a
section listing what is still live in it. Every deletion and move of every
run, whatever the workspace, is one line of `log_file()`. Gzip and
worktree retirement stage original directories in `.cleanup-pending/`.
A later run reclaims unchanged, idle originals and keeps changed originals
in `.cleanup-recovery/` for the operator.

Every path this module removes or moves is inside the workspace or its
archive area; `_inside` refuses anything else.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import hashlib
import json
import lzma
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zlib
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import archive, messages as msgs, oslock, paths as _paths
from .session_store import slug, workspace_from_pointer

INDEX = "INDEX.md"
RECORDS = "records"
DESCRIPTIONS = "descriptions"
RECOVERY = ".cleanup-recovery"
PENDING = ".cleanup-pending"
SECTION_START = "<!-- cleanup index -->"
SECTION_END = "<!-- /cleanup index -->"
# Where a build directory's kept files go inside its piece of work.
BUILD_KEPT = "build-kept"
# An index entry lists at most this many files of a piece.
LISTED_FILES_MAX = 500

_DAY = 86400
# Directories a tool regenerates whole.
_JUNK_TREES = frozenset({
    "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".triton-cache", ".cache", "cache", ".venv", "venv",
})
# A directory holding one of these and none of `_SOURCE_MARKERS` is a build directory.
_BUILD_MARKERS = ("CMakeCache.txt", "CMakeFiles", "build.ninja", "config.status", "meson-info")
_SOURCE_MARKERS = ("CMakeLists.txt", "configure", "configure.ac", "meson.build", ".git")
# Text a build writes at its top that says how it was configured.
_BUILD_TOP_KEPT = frozenset({"CMakeCache.txt", "compile_commands.json", "config.log"})
# Text an agent leaves in a build directory by running from it, by suffix,
# and the text with those suffixes a build writes itself.
_AGENT_TEXT_SUFFIXES = frozenset({".log", ".csv", ".tsv", ".md", ".txt", ".out", ".json", ".jsonl"})
_BUILD_GENERATED_TEXT = frozenset({"install_manifest.txt", "CMakeCache.txt", "compile_commands.json"})
# The file the workspace's index section lives in.
_OWN_FILES = frozenset({INDEX})
# Binary measurements whose handling is not settled: left and listed.
_UNSETTLED_PREFIXES = ("perf.data",)
_MAGIC = (
    (b"\x7fELF", "ELF"), (b"!<arch>\n", "ar archive"), (b"\x89PNG", "PNG image"),
    (b"\xff\xd8\xff", "JPEG image"), (b"GIF8", "GIF image"), (b"\x1a\x45\xdf\xa3", "Matroska/WebM video"),
    (b"RIFF", "RIFF (AVI/WAV)"), (b"\x1f\x8b", "gzip"), (b"\xfd7zXZ\x00", "xz"),
    (b"\x28\xb5\x2f\xfd", "zstd"), (b"PK\x03\x04", "zip"), (b"BZh", "bzip2"),
    (b"SQLite format 3\x00", "SQLite database"), (b"GGUF", "GGUF model"), (b"ID3", "MP3 audio"),
    (b"\xff\xfb", "MP3 audio"), (b"OggS", "Ogg audio/video"), (b"fLaC", "FLAC audio"), (b"%PDF", "PDF"),
)
_ELF_TYPES = {1: "ELF object", 2: "ELF executable", 3: "ELF shared object or PIE executable", 4: "core file"}


class Busy(Exception):
    """Another cleanup run holds the archive area."""


@dataclass(frozen=True)
class Ages:
    """The clock, in seconds since a piece's newest modification."""

    archive: float
    gzip: float
    tar: float


@dataclass
class Report:
    """What one run did to one workspace, or would do in a dry run."""

    workspace: Path
    archive: Path
    freed: int = 0
    removed: int = 0
    moved: int = 0
    archived: list[str] = field(default_factory=list)
    gzipped: list[str] = field(default_factory=list)
    tarred: list[str] = field(default_factory=list)
    patches: list[str] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    left: list[tuple[Path, str]] = field(default_factory=list)
    # Pieces whose checkouts the rules could not settle, for the cleanup agent.
    checkouts: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)


def log_file() -> Path:
    """The one log of every deletion and move, of every run and workspace."""
    return _paths.archive_root() / "cleanup.log"


def archive_area(workspace: Path) -> Path:
    """The archive area of ``workspace``: `<home>/var/archive/home/<agent>`
    for an agent's work directory, `<home>/var/archive/<slug>` for any other."""
    root = _paths.archive_root()
    work = _paths.work_dir().resolve(strict=False)
    if workspace.parent == work:
        return root / "home" / workspace.name
    return root / slug(workspace)


def agent_workspaces() -> list[Path]:
    """Each agent's work directory, `home/<agent>/`: every directory in the
    home's `home/`."""
    work = _paths.work_dir().resolve(strict=False)
    try:
        return sorted(child for child in work.iterdir()
                      if child.is_dir() and not child.name.startswith("."))
    except OSError:
        return []


def workspaces(entries: list[str]) -> list[Path]:
    """The directories `CLEANUP_DIRS` names, absolute; an entry ending `/*`
    names each directory inside it, the notes directory left out. No entries
    names each agent's work directory (`agent_workspaces`). Raises ValueError
    for an entry that is not absolute or ~."""
    if not entries:
        return agent_workspaces()
    notes = _paths.notes_dir().resolve(strict=False)
    out: list[Path] = []
    for entry in entries:
        text = str(entry).strip()
        each = text.endswith("/*")
        path = Path(os.path.expanduser(text[:-2] if each else text))
        if not text or not path.is_absolute():
            raise ValueError(f"CLEANUP_DIRS: {entry!r} is not an absolute or ~ path")
        path = path.resolve(strict=False)
        if each:
            out.extend(sorted(child for child in path.iterdir()
                              if child.is_dir() and not child.name.startswith(".") and child != notes))
        else:
            out.append(path)
    return list(dict.fromkeys(out))


# Byte order marks of the UTF encodings whose text holds NUL bytes.
_WIDE_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")


def is_text(path: Path) -> bool:
    """Text by git's rule: no NUL byte in the first 8 KiB, or a UTF-16 or
    UTF-32 byte order mark. An empty file is text."""
    with path.open("rb") as stream:
        head = stream.read(8192)
    return b"\0" not in head or head.startswith(_WIDE_BOMS)


def kind(path: Path) -> str:
    """What a binary file is, from its first bytes."""
    try:
        with path.open("rb") as stream:
            head = stream.read(32)
    except OSError:
        return "binary"
    if head.startswith(b"\x7fELF") and len(head) >= 18:
        order = "little" if head[5] == 1 else "big"
        return _ELF_TYPES.get(int.from_bytes(head[16:18], order), "ELF")
    if head.startswith(b"\x89PNG") and len(head) >= 24:
        return f"PNG image {int.from_bytes(head[16:20], 'big')}x{int.from_bytes(head[20:24], 'big')}"
    if head[4:8] == b"ftyp":
        return "MP4/QuickTime video"
    for magic, name in _MAGIC:
        if head.startswith(magic):
            return name
    return "binary"


# ELF machines of GPU device code: a build's intermediate code objects
# (`-save-temps`, offload bundles), not programs anyone runs.
_DEVICE_MACHINES = frozenset({190, 224})  # EM_CUDA, EM_AMDGPU


def _finished_binary(path: Path) -> bool:
    """A program or shared library a build produced: an ELF executable or
    shared object for a host machine."""
    if kind(path) not in ("ELF executable", "ELF shared object or PIE executable"):
        return False
    with path.open("rb") as stream:
        head = stream.read(20)
    return int.from_bytes(head[18:20], "little" if head[5] == 1 else "big") not in _DEVICE_MACHINES


def _stamp(stat: os.stat_result, arrived: bool) -> float:
    return max(stat.st_mtime, stat.st_ctime) if arrived else stat.st_mtime


def newest(path: Path, *, arrived: bool = False) -> float:
    """The newest modification time of the files under ``path`` (symlinks
    not followed, directory times not counted: removing junk changes them),
    or of ``path`` itself when it holds no file. With ``arrived``, a file's
    change time counts too, so a tree copied in with its old times kept is
    as new as the copy."""
    try:
        if path.is_symlink() or path.is_file():
            return _stamp(path.lstat(), arrived)
        best = None
        for root, _dirs, files in os.walk(path):
            for name in files:
                with _quiet():
                    mtime = _stamp(os.lstat(os.path.join(root, name)), arrived)
                    best = mtime if best is None else max(best, mtime)
        return best if best is not None else _stamp(path.lstat(), arrived)
    except OSError:
        return time.time()


def size(path: Path) -> int:
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
        total = 0
        for root, _dirs, files in os.walk(path):
            for name in files:
                with _quiet():
                    total += os.lstat(os.path.join(root, name)).st_size
        return total
    except OSError:
        return 0


class _quiet:
    def __enter__(self):
        return self

    def __exit__(self, kind_, exc, tb):
        return isinstance(exc, OSError)


def _walk_error(exc: OSError) -> None:
    raise exc


def _now() -> float:
    return time.time()


def _date(stamp: float) -> str:
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")


def _human(count: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if count < 1024 or unit == "GiB":
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1024
    return f"{count:.1f} GiB"


_GIT_LOCATIONS = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
                  "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM"}


def _git_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _GIT_LOCATIONS}


class Cleanup:
    """One workspace's run: `run` applies the rules, or with ``dry`` only
    says what it would do."""

    def __init__(self, workspace: Path, ages: Ages, *, dry: bool = False,
                 now: float | None = None, archive: Path | None = None, log: Path | None = None) -> None:
        self.workspace = workspace.resolve(strict=False)
        self.area = (archive or archive_area(self.workspace)).resolve(strict=False)
        self.log = (log or log_file()).resolve(strict=False)
        self.ages = ages
        self.dry = dry
        self.now = _now() if now is None else now
        self.report = Report(self.workspace, self.area)
        self._preview_unlinks: Counter[tuple[int, int]] = Counter()
        self._tracking_error = None
        try:
            self.tracked = self._tracked(self.workspace)
        except (OSError, subprocess.SubprocessError) as exc:
            self.tracked = set()
            self._tracking_error = str(exc)

    # --- guards and bookkeeping ---------------------------------------

    def _inside(self, path: Path) -> Path:
        """``path`` when it is inside the workspace or its archive area;
        anything else is refused."""
        absolute = Path(os.path.abspath(path))
        for root in (self.workspace, self.area):
            if absolute != root and absolute.is_relative_to(root):
                return absolute
        raise PermissionError(f"cleanup refuses {absolute}: outside {self.workspace} and {self.area}")

    def _log(self, action: str, path: Path, rule: str, destination: Path | None = None) -> None:
        """One line of the log: date, what happened, where the path was,
        where it went, the rule."""
        went = f"  ->  {destination}" if destination is not None else ""
        self.report.lines.append(f"{_date(self.now)}  {action}  {path}{went}  {rule}")

    def _remove(self, path: Path, reason: str) -> None:
        path = self._inside(path)
        stamp = self._file_stamp(path)
        directory = stat.S_ISDIR(stamp[2])
        entries = self._tree_stamp(path).values() if directory else (stamp,)
        counts = self._preview_unlinks if self.dry else Counter()
        amount = 0
        for device, inode, mode, length, _, links, _ in entries:
            if stat.S_ISDIR(mode):
                continue
            key = device, inode
            counts[key] += 1
            if counts[key] == links:
                amount += length
        if not self.dry:
            if directory:
                shutil.rmtree(path)
            else:
                path.unlink()
        self.report.freed += amount
        self.report.removed += 1
        self._log("deleted", path, f"{reason}, {_human(amount)}")

    def _move(self, source: Path, target: Path, rule: str) -> None:
        source, target = self._inside(source), self._inside(target)
        if not self.dry:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(source, target)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                staged = target.with_name(f".{target.name}.cleanup-new")
                if source.is_dir():
                    shutil.copytree(source, staged, symlinks=True)
                else:
                    shutil.copy2(source, staged, follow_symlinks=False)
                os.rename(staged, target)
                shutil.rmtree(source) if source.is_dir() else source.unlink()
        self.report.moved += 1
        self._log("moved", source, rule, target)

    def _record(self, piece: str) -> dict:
        try:
            return json.loads((self.area / RECORDS / f"{piece}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_record(self, piece: str, record: dict) -> None:
        if self.dry:
            return
        path = self._inside(self.area / RECORDS / f"{piece}.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_name(f".{path.name}.tmp")
        staged.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(staged, path)

    @staticmethod
    def _tracked(directory: Path) -> set[Path]:
        """The files a Git repository holding ``directory`` tracks under it."""
        env = {**_git_environment(), "GIT_DISCOVERY_ACROSS_FILESYSTEM": "1", "LC_ALL": "C"}
        command = ["git", "--no-optional-locks", "-C", str(directory)]
        top = subprocess.run([*command, "rev-parse", "--show-toplevel"], capture_output=True, timeout=60, env=env)
        if top.returncode:
            if top.stderr.startswith(b"fatal: not a git repository"):
                # A broken or inaccessible .git marker can look like normal
                # failed discovery to Git. Treat that as an unknown index.
                for ancestor in (directory, *directory.parents):
                    try:
                        (ancestor / ".git").lstat()
                    except FileNotFoundError:
                        continue
                    break
                else:
                    return set()
            raise OSError(f"cannot discover the workspace Git repository: {os.fsdecode(top.stderr).strip()}")
        root = Path(os.fsdecode(top.stdout).removesuffix("\n"))
        out = subprocess.run([*command, "ls-files", "-z", "--full-name"], capture_output=True, timeout=60, env=env)
        if out.returncode:
            raise OSError(f"cannot read the workspace Git index: {os.fsdecode(out.stderr).strip()}")
        return {(root / os.fsdecode(name)).resolve(strict=False) for name in out.stdout.split(b"\0") if name}

    # --- the run ----------------------------------------------------------

    @contextlib.contextmanager
    def alone(self):
        """Hold the archive area alone for a run, an OS lock on its
        directory; `Busy` when another run holds it."""
        if self.dry:
            yield
            return
        self.area.mkdir(parents=True, exist_ok=True)
        try:
            fd = oslock.take(self.area, oslock.EXCLUSIVE, wait=False)
        except oslock.Busy as exc:
            raise Busy(msgs.CLEANUP_RUNNING.said(area=self.area)) from exc
        try:
            yield
        finally:
            os.close(fd)

    def run(self) -> Report:
        """Finish any interrupted stage change, move each piece of work to
        the stage its age calls for, then write the indexes and the log.
        The caller holds `alone`."""
        if not self.dry:
            self._reconcile_originals()
            self._recover()
        if self._tracking_error is None:
            self._attempt(self.workspace, self._live_entries)
        else:
            self.report.failed.append((self.workspace, self._tracking_error))
        if self.area.is_dir():
            for entry in sorted(self.area.iterdir()):
                self._attempt(entry, self._archived_entry)
        if not self.dry:
            self._write_log()
            self.write_indexes()
        return self.report

    def _attempt(self, entry: Path, step) -> None:
        try:
            step(entry)
        except PermissionError as exc:
            # Not this run's to read: it stays as it is, for the operator.
            self.report.left.append((entry, f"cannot be read: {exc}"))
        except OSError as exc:
            self.report.failed.append((entry, str(exc)))

    def _live_entries(self, workspace: Path) -> None:
        entries = sorted(workspace.iterdir())
        work = _paths.work_dir().resolve(strict=False)
        if workspace.is_relative_to(work) or work.is_relative_to(workspace):
            chats = self._workspace_chats(workspace)
        else:
            chats = []
        for entry in entries:
            self._attempt(entry, lambda path: self._live_entry(path, chats))

    @staticmethod
    def _workspace_chats(workspace: Path) -> list[tuple[Path, Path]]:
        """Read live and rotated workspace records without creating a workspace."""
        root = _paths.archive_root()
        hold = oslock.held(root, oslock.SHARED) if root.is_dir() else contextlib.nullcontext()
        chats = []
        with hold:
            for pointer in archive.files_under(_paths.sessions_root(), _paths.WORKSPACE_FILE):
                try:
                    with archive.open_read(pointer) as stream:
                        work = workspace_from_pointer(stream.read())
                except FileNotFoundError:
                    continue
                except (EOFError, lzma.LZMAError, zlib.error) as exc:
                    raise OSError(f"cannot read the chat workspace at {pointer}: {exc}") from exc
                if work is None:
                    continue
                work = work.resolve(strict=False)
                if work.is_relative_to(workspace) or workspace.is_relative_to(work):
                    chats.append((work, pointer.parent))
        return chats

    def _live_entry(self, entry: Path, chats: list[tuple[Path, Path]]) -> None:
        name = entry.name
        if name.startswith(".") or name in _OWN_FILES or entry.is_symlink():
            return
        resolved = entry.resolve(strict=False)
        if resolved in self.tracked or self.area.is_relative_to(resolved):
            return
        age = self.now - newest(entry, arrived=True)
        if age < self.ages.archive and not self._resuming_handoff(entry):
            return
        with contextlib.ExitStack() as holds:
            try:
                for work, chat in chats:
                    if resolved.is_relative_to(work) or work.is_relative_to(resolved):
                        holds.enter_context(oslock.held(chat, oslock.EXCLUSIVE, wait=False))
            except oslock.Busy:
                self.report.left.append((entry, "workspace belongs to an open chat"))
                return
            if entry.is_file():
                self._loose_file(entry)
            elif entry.is_dir():
                self._archive_piece(entry)

    def _resuming_handoff(self, piece: Path) -> bool:
        if not piece.is_dir():
            return False
        handoffs = self._record(piece.name).get("worktree_handoffs")
        if not isinstance(handoffs, dict):
            return False
        info = piece.lstat()
        for relative, identity in handoffs.items():
            path = Path(relative)
            if (identity == [info.st_dev, info.st_ino] and path.parts and not path.is_absolute()
                    and ".." not in path.parts and not os.path.lexists(piece / path)):
                return True
        return False

    def _loose_file(self, path: Path) -> None:
        if not is_text(path):
            self._remove(path, f"binary: {kind(path)}")
            return
        group = f"loose-{_date(path.lstat().st_mtime)}"
        target = self.area / group / path.name
        if os.path.lexists(target) or self._piece_name(self.area / f"{group}.tar") == group:
            self.report.left.append((path, f"{target} exists"))
            return
        record = self._record(group) or {"piece": group, "from": f"loose files at the top of {self.workspace}",
                                          "last_modified": _date(path.lstat().st_mtime), "archived": _date(self.now)}
        self._save_record(group, record)
        self._move(path, target, f"text, unmodified {self.ages.archive / _DAY:g} days, gathered by day")

    # --- day 30 -----------------------------------------------------------

    def _archive_piece(self, piece: Path) -> None:
        target = self.area / piece.name
        if os.path.lexists(target) or self._piece_name(self.area / f"{piece.name}.tar") == piece.name:
            self.report.left.append((piece, f"{target} already exists in the archive"))
            return
        if any(path.is_relative_to(piece.resolve(strict=False)) for path in self.tracked):
            self.report.left.append((piece, "holds files the workspace's git repository tracks"))
            return
        record = {"removed": [], "kept_from_builds": [], "patches": [], "retired": [], **self._record(piece.name)}
        record.update(piece=piece.name, last_modified=_date(newest(piece)))
        record.setdefault("from", str(piece))
        settled = self._clean_tree(piece, piece, record)
        if not settled:
            # What went stays on record for the day the piece is archived. The
            # agent is asked once about a piece (`asked`); again once it changes.
            if record.get("agent_asked") != newest(piece, arrived=True):
                self.report.checkouts.append(piece)
            self._save_record(piece.name, record)
            self.report.left.append((piece, "holds a source checkout the rules could not settle; it stays live"))
            return
        record["archived"] = _date(self.now)
        self._save_record(piece.name, record)
        self._move(piece, target, f"unmodified {self.ages.archive / _DAY:g} days")
        if record.pop("worktree_handoffs", None):
            self._save_record(piece.name, record)
        self.report.archived.append(piece.name)

    def _clean_tree(self, piece: Path, directory: Path, record: dict) -> bool:
        """Remove the junk under ``directory``; False when a source checkout
        under it could not be settled, so the piece must stay live."""
        settled = True
        if self._is_checkout(directory) and directory != piece:
            return self._checkout(piece, directory, record)
        if directory == piece and self._is_checkout(directory):
            return False
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            self.report.failed.append((directory, str(exc)))
            return False
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name == ".git":
                    continue
                if entry.name.startswith(".") and entry.name.endswith(".cleanup-worktree"):
                    if any(entry.iterdir()):
                        self.report.left.append((entry, "interrupted worktree retirement holds original files"))
                        settled = False
                    elif not self.dry:
                        entry.rmdir()
                elif self._is_checkout(entry):
                    settled = self._clean_tree(piece, entry, record) and settled
                elif self._junk_tree(entry):
                    self._remove_tree(entry, record, f"regenerable tree: {entry.name}")
                elif self._is_build(entry):
                    self._build_directory(piece, entry, record)
                else:
                    settled = self._clean_tree(piece, entry, record) and settled
            elif entry.is_file():
                self._file(entry, record)
        return settled

    def _junk_tree(self, path: Path) -> bool:
        if path.name in _JUNK_TREES or (path / "pyvenv.cfg").is_file():
            return True
        return path.name == "target" and (path.parent / "Cargo.toml").is_file()

    @staticmethod
    def _is_build(path: Path) -> bool:
        """A build directory: it holds what a build writes and none of what a
        source tree holds, so an in-tree build is never one."""
        return (any((path / marker).exists() for marker in _BUILD_MARKERS)
                and not any((path / marker).exists() for marker in _SOURCE_MARKERS))

    @staticmethod
    def _is_checkout(path: Path) -> bool:
        return (path / ".git").exists()

    def _file(self, path: Path, record: dict) -> None:
        if path.resolve(strict=False) in self.tracked:
            return
        if path.name.startswith(_UNSETTLED_PREFIXES):
            self.report.left.append((path, "binary measurement, not settled"))
            return
        try:
            text = is_text(path)
        except OSError as exc:
            self.report.failed.append((path, str(exc)))
            return
        if not text:
            what = kind(path)
            record["removed"].append({"path": str(path.relative_to(self.workspace)), "bytes": size(path), "kind": what})
            self._remove(path, f"binary: {what}")

    def _remove_tree(self, path: Path, record: dict, reason: str) -> None:
        record["removed"].append({"path": str(path.relative_to(self.workspace)), "bytes": size(path), "kind": reason})
        self._remove(path, reason)

    def _build_kept(self, build: Path) -> list[Path]:
        """What a build directory gives up before it goes: the files at its
        top that say how it was configured, the compiler identification
        CMake wrote, generated build information, ctest's log, the text an
        agent left by running from it, and its finished programs and shared
        libraries."""
        kept: list[Path] = []
        for name in _BUILD_TOP_KEPT:
            if (build / name).is_file():
                kept.append(build / name)
        kept.extend(sorted((build / "CMakeFiles").glob("*/CMake*Compiler.cmake")))
        kept.extend(sorted((build / "Testing" / "Temporary").glob("LastTest.log*")))
        kept.extend(sorted(path for path in (build / "meson-info").glob("*") if path.is_file()))
        for root, dirs, files in os.walk(build):
            here = Path(root)
            # Generated trees, and the builds nested inside this one.
            dirs[:] = [name for name in dirs if name != "CMakeFiles" and not name.endswith("-prefix")
                       and not (here / name / "CMakeCache.txt").exists() and name != "meson-info"]
            for name in files:
                path = here / name
                if path.is_symlink() or path in kept:
                    continue
                if "build-info" in name or "build_info" in name:
                    kept.append(path)
                    continue
                try:
                    if is_text(path):
                        if path.suffix in _AGENT_TEXT_SUFFIXES and name not in _BUILD_GENERATED_TEXT:
                            kept.append(path)
                    elif _finished_binary(path):
                        kept.append(path)
                except OSError:
                    continue
        # Symlinks to kept libraries (libfoo.so -> libfoo.so.1) come too.
        for root, _dirs, files in os.walk(build):
            for name in files:
                path = Path(root) / name
                if path.is_symlink() and (path.parent / os.readlink(path)).resolve(strict=False) in {
                        item.resolve(strict=False) for item in kept}:
                    kept.append(path)
        return list(dict.fromkeys(kept))

    def _keep_build(self, piece: Path, build: Path, record: dict) -> int:
        kept = self._build_kept(build)
        destination = piece / BUILD_KEPT / build.relative_to(piece)
        for path in kept:
            target = self._inside(destination / path.relative_to(build))
            if not self.dry:
                target.parent.mkdir(parents=True, exist_ok=True)
                if path.is_symlink():
                    target.unlink(missing_ok=True)
                    target.symlink_to(os.readlink(path))
                    # The link's own time, so the clock goes on from the piece's.
                    link = path.lstat()
                    os.utime(target, (link.st_atime, link.st_mtime), follow_symlinks=False)
                else:
                    shutil.copy2(path, target)
            relative = str(target.relative_to(piece))
            if relative not in record["kept_from_builds"]:
                record["kept_from_builds"].append(relative)
        return sum(size(path) for path in kept if not path.is_symlink())

    def _build_directory(self, piece: Path, build: Path, record: dict) -> None:
        copied = self._keep_build(piece, build, record)
        self._remove_tree(build, record, "build directory")
        self.report.freed -= copied

    # --- source checkouts -------------------------------------------------

    @staticmethod
    def _git(checkout: Path, *args: str, env=None, input=None, stdin=None) -> subprocess.CompletedProcess:
        # No optional locks: a linked worktree's index belongs to its repository.
        return subprocess.run(["git", "--no-optional-locks", "-C", str(checkout), *args],
                              capture_output=True, timeout=300, check=False,
                              env=_git_environment() if env is None else env, input=input, stdin=stdin)

    def _git_checked(self, checkout: Path, *args: str, allowed=(0,), **kwargs) -> bytes:
        try:
            result = self._git(checkout, *args, **kwargs)
        except subprocess.SubprocessError as exc:
            raise OSError(f"git {args[0]}: {exc}") from exc
        if result.returncode not in allowed:
            raise OSError(f"git {args[0]}: {os.fsdecode(result.stderr).strip() or result.returncode}")
        return result.stdout

    def _checkout(self, piece: Path, checkout: Path, record: dict) -> bool:
        """Settle a linked worktree whose repository is outside the workspace."""
        if not (checkout / ".git").is_file():
            return False
        try:
            listing = self._git_checked(checkout, "worktree", "list", "--porcelain", "-z")
            first = listing.split(b"\0\0", 1)[0].split(b"\0")
            owner = Path(os.fsdecode(first[0][9:])) if first[0].startswith(b"worktree ") else None
            owner_head = next((line[5:].decode() for line in first if line.startswith(b"HEAD ")), None)
            if owner is None or owner_head is None or owner.resolve(strict=False).is_relative_to(self.workspace):
                return False
            if (checkout / ".gitmodules").exists():
                return False
            git = self._git_checked
            branch = os.fsdecode(git(checkout, "symbolic-ref", "-q", "HEAD", allowed=(0, 1))).strip()
            refs = os.fsdecode(git(checkout, "for-each-ref", "--format=%(refname)", "refs/heads")).splitlines()
            others = [ref for ref in refs if ref != branch]
            missing = git(checkout, "rev-list", "HEAD", "--not", owner_head, *others)
            if missing and not branch:
                return False  # retiring a detached checkout would drop its only commit reference
            head = git(checkout, "rev-parse", "HEAD").decode().strip()
            base = git(checkout, "merge-base", head, owner_head).decode().strip() if missing else head

            index_path = Path(os.fsdecode(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index"))
                              .rstrip("\n"))
            index_bytes = index_path.read_bytes()
            if any(entry.startswith(b"S ") for entry in git(checkout, "ls-files", "-t", "-z").split(b"\0")):
                return False  # skip-worktree paths can be absent from a sparse checkout
            index = git(checkout, "ls-files", "--stage", "-z")
            tracked = set()
            for entry in git(checkout, "ls-tree", "-r", "-z", head).split(b"\0")[:-1]:
                info, name = entry.split(b"\t", 1)
                if info.startswith(b"160000 "):
                    return False
                tracked.add(os.fsdecode(name))
            for entry in index.split(b"\0")[:-1]:
                info, name = entry.split(b"\t", 1)
                mode, _, stage = info.split()
                if mode == b"160000" or stage != b"0":
                    return False
                tracked.add(os.fsdecode(name))
            original = self._tree_stamp(checkout) if not self.dry else {}
            junk = [entry for entry in sorted(checkout.iterdir())
                    if entry.is_dir() and not entry.is_symlink() and entry.name != ".git"
                    and (self._junk_tree(entry) or self._is_build(entry))
                    and entry.name not in tracked
                    and not any(name.startswith(entry.name + "/") for name in tracked)]
            for entry in junk:
                if not self._junk_tree(entry):
                    self._keep_build(piece, entry, record)
            # Build copies can take time. Take the recovery snapshot after them.
            if git(checkout, "rev-parse", "HEAD").decode().strip() != head or (
                index_path.read_bytes() != index_bytes
            ):
                raise OSError(f"git checkout or index changed while copying builds in {checkout}")
            untracked = git(checkout, "ls-files", "--others", "-z")
            paths = {name for name in tracked.union(os.fsdecode(untracked).split("\0")) if name
                     and all(name != entry.name and not name.startswith(entry.name + "/") for entry in junk)}
            stamp = self._worktree_stamp(checkout, paths)
            patches = self._patches(piece, checkout, head, base, index_bytes, paths, bool(missing), tracked)
        except OSError as exc:
            self.report.failed.append((checkout, str(exc)))
            return False

        for patch in patches:
            relative = str(patch.relative_to(piece))
            if relative not in record["patches"]:
                record["patches"].append(relative)
            self.report.patches.append(str(patch))
        self._save_record(piece.name, record)
        if not self.dry:
            try:
                if (git(checkout, "rev-parse", "HEAD").decode().strip() != head
                        or index_path.read_bytes() != index_bytes
                        or git(checkout, "ls-files", "--others", "-z") != untracked
                        or self._worktree_stamp(checkout, paths) != stamp):
                    raise OSError(f"git worktree changed while saving its recovery patch: {checkout}")
                relative_checkout = str(checkout.relative_to(piece))
                info = piece.lstat()
                handoffs = record.setdefault("worktree_handoffs", {})
                handoffs[relative_checkout] = [info.st_dev, info.st_ino]
                self._save_record(piece.name, record)
                self._retire_worktree(piece, checkout, original)
                handoffs.pop(relative_checkout)
            except OSError as exc:
                self.report.failed.append((checkout, str(exc)))
                return False
        short_branch = branch.removeprefix("refs/heads/")
        record["retired"].append({"path": str(checkout.relative_to(self.workspace)), "repository": str(owner),
                                  "branch": short_branch or None})
        self.report.retired.append(str(checkout))
        self._log("retired", checkout, f"linked worktree of {owner}" + (f", branch {short_branch} kept"
                  if short_branch else "") + (", patch written" if patches else ", its repository has its work"))
        return True

    def _retire_worktree(self, piece: Path, checkout: Path, original: dict[Path, tuple[int, ...]]) -> None:
        """Remove the Git registration and stage the original checkout."""
        git = self._git_checked
        staging = checkout.with_name(f".{checkout.name}.cleanup-worktree")
        staging.mkdir(mode=0o700)
        registered = staging / "registered"
        captured = staging / "contents"
        try:
            git(checkout, "worktree", "move", str(checkout), str(registered))
            registered.rename(captured)
            original[Path(".git")] = self._file_stamp(captured / ".git")
            # Git removes a vacant private path. The original files remain available
            # even if a process writes through its old working directory during removal.
            git(captured, "worktree", "remove", "--force", str(registered))
        except OSError:
            if captured.exists():
                captured.rename(registered)
            if registered.exists() and not os.path.lexists(checkout):
                git(registered, "worktree", "move", str(registered), str(checkout))
            if not any(staging.iterdir()):
                staging.rmdir()
            raise

        self._stage_original(captured, f"{piece.name}-{checkout.name}-worktree-recovery", original)
        staging.rmdir()

    def _recovery_path(self, name: str, directory: Path) -> Path:
        target = directory / name
        version = 2
        while os.path.lexists(target) or os.path.lexists(target.with_name(f"{target.name}.tar")):
            target = directory / f"{name}-{version}"
            version += 1
        return target

    def _stage_original(self, source: Path, name: str, stamps: dict[Path, tuple[int, ...]]) -> None:
        """Move the original inode tree into a private, same-filesystem slot."""
        source = self._inside(source)
        details = self._reclaim_record(name, source, stamps)
        for root in (self.area, self.workspace):
            directory = self._inside(root / PENDING)
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if directory.is_symlink():
                raise OSError(f"cleanup staging directory is a symlink: {directory}")
            slot = Path(tempfile.mkdtemp(dir=directory))
            state = slot / "state.json"
            try:
                self._write_reclaim_record(state, details)
                destination = slot / "original"
                os.rename(source, destination)
            except OSError as exc:
                state.unlink(missing_ok=True)
                state.with_suffix(".tmp").unlink(missing_ok=True)
                slot.rmdir()
                if exc.errno != errno.EXDEV or root == self.workspace:
                    raise
            else:
                self.report.moved += 1
                self._log("staged", source, "original held for reconciliation on the next cleanup", destination)
                return

    @staticmethod
    def _tree_digest(stamps: dict[Path, tuple[int, ...]]) -> str:
        digest = hashlib.sha256()
        for path, info in sorted(stamps.items()):
            # The root may be renamed or have Git's pointer file rewritten.
            # The descendant paths and stamps describe the contents.
            digest.update(repr((os.fsencode(path), info if path.parts else info[:3])).encode("ascii"))
        return digest.hexdigest()

    def _reconcile_originals(self) -> None:
        slots = []
        for directory in dict.fromkeys((self.area / PENDING, self.workspace / PENDING)):
            if directory.is_dir() and not directory.is_symlink():
                slots.extend(slot for slot in sorted(directory.iterdir()) if slot.is_dir() and not slot.is_symlink())
        # Authenticate the legacy whole-tree stamps while their hard links
        # still have the link counts and change times from capture.
        for slot in slots:
            try:
                self._upgrade_reclaim_record(slot)
            except OSError as exc:
                self.report.failed.append((slot, str(exc)))
                return
        for slot in slots:
            self._attempt(slot, self._reconcile_original)

    def _upgrade_reclaim_record(self, slot: Path) -> None:
        source, state = slot / "original", slot / "state.json"
        if (not source.is_dir() or source.is_symlink() or not state.is_file()
                or state.is_symlink() or state.with_suffix(".tmp").is_symlink()):
            return
        try:
            details = json.loads(state.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError):
            return
        if not isinstance(details, dict) or "stamps" in details or not isinstance(details.get("stamp"), str):
            return
        stamps = self._tree_stamp(source)
        if self._tree_digest(stamps) == details["stamp"]:
            self._write_reclaim_record(state, self._reclaim_record(details.get("name"), source, stamps))

    @staticmethod
    def _write_reclaim_record(state: Path, details: dict) -> None:
        temporary = state.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(details, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, state)
        directory = os.open(state.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    @staticmethod
    def _link_digest(path: Path, mode: int) -> str | None:
        if stat.S_ISLNK(mode):
            return hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
        if stat.S_ISREG(mode):
            with path.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
        return None

    def _reclaim_record(self, name: str, source: Path, stamps: dict[Path, tuple[int, ...]]) -> dict:
        shared = {}
        for relative, stamp in stamps.items():
            if stamp[5] <= 1 or stat.S_ISDIR(stamp[2]):
                continue
            path = source / relative
            # A checksum can account for another link being removed later. It
            # must describe the file at capture, before it became eligible.
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                if self._file_stamp(path) == stamp:
                    digest = self._link_digest(path, stamp[2])
                    if digest is not None and self._file_stamp(path) == stamp:
                        shared[str(relative)] = digest
        return {"name": name, "stamps": {str(path): list(stamp) for path, stamp in stamps.items()}, "shared": shared}

    def _matches_reclaim_record(self, source: Path, details: dict, stamps: dict[Path, tuple[int, ...]]) -> bool:
        recorded = details["stamps"]
        reclaiming = details.get("reclaiming") is True
        if not reclaiming and len(recorded) != len(stamps):
            return False
        for path, stamp in stamps.items():
            previous = recorded.get(str(path))
            if not isinstance(previous, list) or len(previous) != len(stamp):
                return False
            if not path.parts or reclaiming and stat.S_ISDIR(stamp[2]):
                if previous[:3] != list(stamp[:3]):
                    return False
            elif previous != list(stamp):
                expected = details["shared"].get(str(path))
                if (not expected or previous[:5] != list(stamp[:5])
                        or self._link_digest(source / path, stamp[2]) != expected):
                    return False
        return True

    def _reconcile_original(self, slot: Path) -> None:
        source, state = slot / "original", slot / "state.json"
        temporary = state.with_suffix(".tmp")
        if not os.path.lexists(source):
            state.unlink(missing_ok=True)
            temporary.unlink(missing_ok=True)
            slot.rmdir()
            return
        if not source.is_dir() or source.is_symlink() or state.is_symlink() or temporary.is_symlink():
            raise OSError(f"unexpected cleanup staging contents: {slot}")
        try:
            details = json.loads(state.read_text(encoding="utf-8"))
            name = details["name"]
            if not isinstance(name, str) or not name or Path(name).name != name or name.startswith("."):
                raise ValueError("invalid recovery name")
            if "stamps" in details:
                if not isinstance(details["stamps"], dict) or not isinstance(details.get("shared"), dict):
                    raise ValueError("invalid reclaim records")
            elif not isinstance(details.get("stamp"), str):
                raise ValueError("invalid source stamp")
        except (ValueError, TypeError, KeyError) as exc:
            raise OSError(f"cannot read cleanup staging record {state}: {exc}") from exc

        # Check for already-open handles before scanning. Closing a handle during
        # the scan would otherwise hide the writer that used it.
        if self._original_in_use(source):
            self.report.left.append((source, "original is in use or open handles cannot be checked"))
            return
        stamps = self._tree_stamp(source)
        if "stamps" not in details or not self._matches_reclaim_record(source, details, stamps):
            recovery = slot.parent.parent / RECOVERY
            recovery.mkdir(mode=0o700, exist_ok=True)
            if recovery.is_symlink():
                raise OSError(f"cleanup recovery directory is a symlink: {recovery}")
            destination = self._recovery_path(name, recovery)
            os.rename(source, destination)
            self.report.moved += 1
            self._log("retained", source, "original changed after capture", destination)
        else:
            if details.get("reclaiming") is not True:
                details["reclaiming"] = True
                self._write_reclaim_record(state, details)
            self._reclaim_tree(source, stamps)
        state.unlink()
        temporary.unlink(missing_ok=True)
        slot.rmdir()

    def _reclaim_tree(self, source: Path, stamps: dict[Path, tuple[int, ...]]) -> None:
        reclaimed = 0
        try:
            for relative in sorted(stamps, key=lambda path: (-len(path.parts), path)):
                path = source / relative
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    path.rmdir()
                else:
                    path.unlink()
                    if info.st_nlink == 1:
                        reclaimed += info.st_size
        finally:
            self.report.freed += reclaimed
            if reclaimed:
                self._log("deleted", source, f"original file data reclaimed, {_human(reclaimed)}")
        self.report.removed += 1

    @staticmethod
    def _original_in_use(source: Path) -> bool:
        """Look for visible open descriptors or cwd references under a private original."""
        base = str(source)
        prefix = base + os.sep
        proc = Path("/proc")
        try:
            processes = list(proc.iterdir())
            # A system without readable procfs cannot establish that the original is idle.
            (proc / "self" / "fd").stat()
        except OSError:
            return True
        for process in processes:
            if not process.name.isdigit():
                continue
            try:
                if process.stat().st_uid != os.geteuid():
                    continue
                references = [process / "cwd", *(process / "fd").iterdir()]
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            for reference in references:
                try:
                    path = os.readlink(reference)
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
                if path == base or path.startswith(prefix):
                    return True
        return False

    @staticmethod
    def _file_stamp(path: Path) -> tuple[int, ...]:
        info = path.lstat()
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_nlink, info.st_ctime_ns

    def _worktree_stamp(self, checkout: Path, paths: set[str]) -> dict[str, tuple[int, ...]]:
        stamps = {}
        for name in paths:
            path = checkout / name
            if path.parent.resolve() != path.parent:
                continue
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                stamps[name] = self._file_stamp(path)
        return stamps

    def _patches(self, piece: Path, checkout: Path, head: str, base: str, index: bytes,
                 paths: set[str], missing: bool, tracked: set[str]) -> list[Path]:
        """Build recovery diffs from exact file bytes and the staged blobs."""
        git = self._git_checked
        name = "-".join(checkout.relative_to(piece).parts) or checkout.name
        patch = self._inside(piece / f"{name}-worktree.patch")
        if self.dry:
            status = git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=no")
            return [patch] if missing or status or paths - tracked else []
        objects = os.fsdecode(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects")).rstrip("\n")
        with tempfile.TemporaryDirectory() as temp:
            storage = Path(temp) / "objects"
            storage.mkdir()
            snapshot = Path(temp) / "index"
            # The original index carries flags such as intent-to-add that ls-files --stage omits.
            snapshot.write_bytes(index)
            env = {**_git_environment(), "GIT_INDEX_FILE": str(snapshot), "GIT_OBJECT_DIRECTORY": str(storage),
                   "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
            staged = git(checkout, "write-tree", env=env).decode().strip()
            git(checkout, "read-tree", "--empty", env=env)
            original = self._worktree_entries(checkout, paths, env)
            entries = self._worktree_entries(checkout, paths, env, filtered=True)
            git(checkout, "update-index", "-z", "--index-info", env=env, input=b"".join(entries))
            tree = git(checkout, "write-tree", env=env).decode().strip()

            head_tree = git(checkout, "rev-parse", f"{head}^{{tree}}").decode().strip()
            summary = git(checkout, "log", "--format=%h %s", f"{base}..{head}") if missing else b""
            main = self._diff(checkout, base, tree, summary, env)
            recovery = Path(temp) / "recovery"
            recovery.mkdir()
            git_dir = os.fsdecode(git(checkout, "rev-parse", "--absolute-git-dir")).rstrip("\n")
            recovery_env = {**env, "GIT_DIR": git_dir, "GIT_WORK_TREE": str(recovery)}
            git(recovery, "read-tree", base, env=recovery_env)
            git(recovery, "checkout-index", "--all", env=recovery_env)
            git(recovery, "apply", "--allow-empty", "--whitespace=nowarn", env=recovery_env, input=main)
            recovered = self._worktree_entries(recovery, paths, recovery_env)
            if recovered != original:
                raise OSError(f"recovery patch does not reconstruct the original files in {checkout}")
            if not missing and tree == head_tree and staged == head_tree:
                return []
            staged_patch = self._diff(checkout, head, staged, b"", env) if staged not in (head_tree, tree) else None
        return self._publish_patches(piece, patch, main, staged_patch)

    def _worktree_entries(self, checkout: Path, paths: set[str], env: dict[str, str], *,
                          filtered: bool = False) -> list[bytes]:
        entries = []
        git = self._git_checked
        for name in sorted(paths):
            path = checkout / name
            if path.parent.resolve() != path.parent:
                continue  # a tracked parent directory was replaced by a link
            try:
                info = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISLNK(info.st_mode):
                mode = b"120000"
                args = ("-w",) if filtered else ()
                blob = git(checkout, "hash-object", *args, "--stdin", env=env, input=os.fsencode(os.readlink(path)))
            elif stat.S_ISREG(info.st_mode):
                mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
                args = ("-w", f"--path={name}") if filtered else ()
                with path.open("rb") as source:
                    blob = git(checkout, "hash-object", *args, "--stdin", env=env, stdin=source)
            elif stat.S_ISDIR(info.st_mode) and not name.endswith("/"):
                continue  # a tracked file was replaced by a directory
            else:
                raise OSError(f"cannot represent {path} in a git patch")
            entries.append(mode + b" " + blob.strip() + b"\t" + os.fsencode(name) + b"\0")
        return entries

    def _publish_patches(self, piece: Path, patch: Path, main: bytes, staged: bytes | None) -> list[Path]:
        # A failed retirement may leave an earlier snapshot of this checkout.
        version = 1
        while True:
            name = patch.stem if version == 1 else f"{patch.stem}-{version}"
            paths = {patch.with_name(f"{name}.patch"): main, patch.with_name(f"{name}-staged.patch"): staged}
            if all(not os.path.lexists(path) or (data is not None and not path.is_symlink()
                   and path.is_file() and path.read_bytes() == data) for path, data in paths.items()):
                break
            version += 1
        stamp = newest(piece)
        published = []
        for path, data in paths.items():
            if data is None:
                continue
            with tempfile.NamedTemporaryFile(dir=piece) as temporary:
                temporary.write(data)
                temporary.flush()
                os.utime(temporary.name, (stamp, stamp))
                os.fsync(temporary.fileno())
                try:
                    os.link(temporary.name, path)
                except FileExistsError:
                    if path.is_symlink() or path.read_bytes() != data:
                        raise
            published.append(path)
        return published

    def _diff(self, checkout: Path, base: str, tree: str, summary: bytes, env: dict[str, str]) -> bytes:
        git = self._git_checked
        diff = git(checkout, "diff", "--binary", "--no-renames", "--no-textconv", "--no-ext-diff",
                   "--no-color", "--src-prefix=a/", "--dst-prefix=b/", base, tree, "--", env=env)
        patch = f"Base-commit: {base}\n".encode() + summary + b"\n" + diff
        git(checkout, "read-tree", base, env=env)
        git(checkout, "apply", "--cached", "--allow-empty", "--whitespace=nowarn", env=env, input=patch)
        if git(checkout, "write-tree", env=env).decode().strip() != tree:
            raise OSError(f"recovery patch does not reconstruct the expected tree for {checkout}")
        return patch

    # --- days 60 and 90 ---------------------------------------------------

    def _archived_entry(self, entry: Path) -> None:
        if entry.name.startswith(".") or entry.name in _OWN_FILES or entry.name in (RECORDS, DESCRIPTIONS):
            return
        if not entry.is_dir() or entry.is_symlink():
            return
        if os.path.lexists(entry.with_name(f".{entry.name}.cleanup-old")):
            self.report.left.append((entry, "gzip swap is unfinished"))
            return
        age = self.now - newest(entry)
        record = self._record(entry.name)
        if age >= self.ages.gzip and not record.get("gzipped"):
            self._gzip(entry)
            record = self._record(entry.name)
            self.report.gzipped.append(entry.name)
        if age >= self.ages.tar:
            target = entry.with_name(f"{entry.name}.tar")
            if os.path.lexists(target):
                self.report.left.append((entry, f"{target} already exists in the archive"))
                return
            self._tar(entry)
            record["tarred"] = _date(self.now)
            self._save_record(entry.name, record)
            self.report.tarred.append(entry.name)

    def _gzip(self, piece: Path) -> None:
        """Each file of ``piece`` gzipped, one `.gz` per file, built beside it
        and swapped in, modification times kept."""
        self._log("gzipped", piece, f"unmodified {self.ages.gzip / _DAY:g} days")
        if self.dry:
            return
        new = self._inside(piece.with_name(f".{piece.name}.cleanup-new"))
        old = self._inside(piece.with_name(f".{piece.name}.cleanup-old"))
        if new.exists():
            shutil.rmtree(new)
        for root, dirs, files in os.walk(piece, onerror=_walk_error):
            here = Path(root)
            links = [name for name in dirs if (here / name).is_symlink()]
            dirs[:] = [name for name in dirs if name not in links]
            mirror = new / here.relative_to(piece)
            mirror.mkdir(parents=True, exist_ok=True)
            for name in files + links:
                source = here / name
                # Every name gains `.gz`: one name per file, whatever it was.
                target = mirror / f"{name}.gz"
                if source.is_symlink():
                    target.symlink_to(self._gzip_link(source, piece, piece))
                    info = source.lstat()
                    os.utime(target, (info.st_atime, info.st_mtime), follow_symlinks=False)
                    continue
                info = source.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise OSError(f"cannot gzip non-regular file {source}")
                # "x": the staging tree never has a file written over.
                with source.open("rb") as raw, open(target, "xb") as out, \
                        gzip.GzipFile(fileobj=out, mode="wb", mtime=int(info.st_mtime), filename="") as packed:
                    shutil.copyfileobj(raw, packed, 1 << 20)
                shutil.copymode(source, target)
                os.utime(target, (info.st_atime, info.st_mtime))
        os.rename(piece, old)
        os.rename(new, piece)
        self._finish_gzip(piece, old)

    @staticmethod
    def _gzip_link(source: Path, tree: Path, visible: Path) -> str:
        link = os.readlink(source)
        if os.path.isabs(link):
            return link
        # Resolve each link before processing the next "..", as the filesystem
        # does. The public piece path refers to the original during verification.
        base = visible / source.relative_to(tree).parent
        target = base
        parts = deque((part, True) for part in link.split("/"))
        followed = 0
        moved_link = False
        linked_leaf = None
        mode = stat.S_IFDIR
        while parts:
            part, authored = parts.popleft()
            if part in ("", ".", ".."):
                if not stat.S_ISDIR(mode):
                    return link
                if part == "..":
                    target = target.parent
                continue
            candidate = target / part
            original = tree / candidate.relative_to(visible) if candidate.is_relative_to(visible) else candidate
            try:
                mode = original.lstat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                return link
            if stat.S_ISLNK(mode):
                followed += 1
                if followed > 40:
                    return link
                inside = candidate.is_relative_to(visible)
                if authored and not parts:
                    linked_leaf = inside
                    if inside and moved_link:
                        link = os.path.relpath(candidate, base)
                moved_link |= inside
                redirected = os.readlink(original)
                if os.path.isabs(redirected):
                    target = Path("/")
                parts.extendleft((part, False) for part in reversed(redirected.split("/")))
                mode = stat.S_IFDIR
            elif parts and not stat.S_ISDIR(mode):
                return link
            else:
                target = candidate
        compressed_file = stat.S_ISREG(mode) and target.is_relative_to(visible)
        if linked_leaf is True:
            return link + ".gz"
        # A renamed intermediate link can invalidate the original spelling.
        if moved_link or (linked_leaf is False and compressed_file):
            if compressed_file:
                target = target.with_name(target.name + ".gz")
            return os.path.relpath(target, base)
        return link + ".gz" if compressed_file else link

    def _gzip_matches(self, old: Path, packed: Path) -> bool:
        """Verify a complete gzip mirror against the original tree."""
        if not (old.is_dir() and packed.is_dir()) or old.is_symlink() or packed.is_symlink():
            return False
        expected = set()
        visible = old.with_name(old.name[1:].removesuffix(".cleanup-old"))
        try:
            for root, dirs, files in os.walk(old, onerror=_walk_error):
                here = Path(root)
                links = [name for name in dirs if (here / name).is_symlink()]
                dirs[:] = [name for name in dirs if name not in links]
                relative = here.relative_to(old)
                for name in dirs:
                    directory = packed / relative / name
                    if directory.is_symlink() or not directory.is_dir():
                        return False
                    expected.add(relative / name)
                for name in files + links:
                    source = here / name
                    target = packed / relative / f"{name}.gz"
                    expected.add(target.relative_to(packed))
                    if source.is_symlink():
                        if not target.is_symlink() or os.readlink(target) != self._gzip_link(source, old, visible):
                            return False
                    else:
                        info = source.lstat()
                        if (not stat.S_ISREG(info.st_mode) or target.is_symlink() or not target.is_file()
                                or stat.S_IMODE(target.stat().st_mode) != stat.S_IMODE(info.st_mode)):
                            return False
                        with source.open("rb") as plain, gzip.open(target, "rb") as compressed:
                            while chunk := plain.read(1 << 20):
                                if compressed.read(len(chunk)) != chunk:
                                    return False
                            if compressed.read(1):
                                return False
            actual = {Path(root).relative_to(packed) / name
                      for root, dirs, files in os.walk(packed, onerror=_walk_error) for name in dirs + files}
            return expected == actual
        except (OSError, EOFError, zlib.error):
            return False

    def _tree_stamp(self, path: Path) -> dict[Path, tuple[int, ...]]:
        stamps = {Path("."): self._file_stamp(path)}
        for root, dirs, files in os.walk(path, onerror=_walk_error):
            for name in dirs + files:
                entry = Path(root) / name
                stamps[entry.relative_to(path)] = self._file_stamp(entry)
        return stamps

    def _verified_gzip(self, old: Path, packed: Path) -> dict[Path, tuple[int, ...]] | None:
        # The initial stamp follows the original into staging for reconciliation.
        try:
            original, mirror = self._tree_stamp(old), self._tree_stamp(packed)
            if (self._gzip_matches(old, packed) and self._tree_stamp(packed) == mirror
                    and self._tree_stamp(old) == original):
                return original
        except OSError:
            pass
        return None

    def _finish_gzip(self, piece: Path, old: Path) -> None:
        record = self._record(piece.name)
        record.setdefault("gzipped", _date(self.now))
        self._save_record(piece.name, record)
        original = self._verified_gzip(old, piece)
        if original is None:
            recovery = self._recovery_path(f"{piece.name}-gzip-recovery", self.area)
            self._save_record(recovery.name, {"from": str(piece), "gzipped": _date(self.now)})
            self._move(piece, recovery, "gzip copy differs from the original")
            record.pop("gzipped", None)
            self._save_record(piece.name, record)
            os.rename(old, piece)
            raise OSError(f"gzip copy differs from {piece}; restored the original and kept the copy at {recovery}")
        self._stage_original(old, f"{piece.name}-gzip-original", original)

    def _tar(self, piece: Path) -> None:
        """``piece`` as one `.tar` beside it, written aside and renamed into
        place before the directory goes."""
        tar = self._inside(piece.with_name(f"{piece.name}.tar"))
        self._log("tarred", piece, f"unmodified {self.ages.tar / _DAY:g} days", tar)
        if self.dry:
            return
        staged = self._inside(piece.with_name(f".{piece.name}.tar.tmp"))
        stamp = newest(piece)
        original = self._tree_stamp(piece)
        with tarfile.open(staged, "w") as archive:
            archive.add(piece, arcname=piece.name)
        os.utime(staged, (stamp, stamp))
        if not self._tar_covers(staged, piece):
            raise OSError(f"archive does not cover {piece}")
        os.link(staged, tar)
        staged.unlink()
        self._stage_original(piece, f"{piece.name}-tar-original", original)

    def _recover_tar(self, piece: Path, packed: Path) -> None:
        original = self._tree_stamp(piece)
        if self._tar_covers(packed, piece):
            self._stage_original(piece, f"{piece.name}-tar-original", original)

    def _recover(self) -> None:
        """Finish or undo a stage change an interrupted run left half done."""
        if not self.area.is_dir():
            return
        for entry in list(self.area.iterdir()):
            if not entry.exists() and not entry.is_symlink():
                continue  # handled with its pair
            name = entry.name
            if name.startswith(".") and name.endswith(".cleanup-new"):
                piece = self.area / name[1:-len(".cleanup-new")]
                if not piece.with_name(f".{piece.name}.cleanup-old").exists():
                    shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
            elif name.startswith(".") and name.endswith(".cleanup-old"):
                piece = self.area / name[1:-len(".cleanup-old")]
                new = piece.with_name(f".{piece.name}.cleanup-new")
                if not piece.exists() and not new.exists():
                    record = self._record(piece.name)
                    if record.pop("gzipped", None):
                        self._save_record(piece.name, record)
                    os.rename(entry, piece)
                elif not piece.exists() and not self._verified_gzip(entry, new):
                    os.rename(entry, piece)
                    shutil.rmtree(new)
                    self.report.failed.append((piece, "staged gzip copy differs from the original; restored the original"))
                else:
                    if not piece.exists():
                        os.rename(new, piece)
                    self._attempt(piece, lambda path: self._finish_gzip(path, entry))
            elif name.startswith(".") and name.endswith(".tar.tmp"):
                entry.unlink()
            elif name.endswith(".tar") and (piece := self.area / name[:-4]).is_dir():
                if not piece.is_symlink():
                    self._attempt(piece, lambda path: self._recover_tar(path, entry))

    @staticmethod
    def _piece_name(path: Path) -> str | None:
        if path.is_symlink():
            return None
        if path.is_dir():
            return path.name
        if path.suffix == ".tar" and path.is_file():
            with contextlib.suppress(OSError, tarfile.TarError):
                with tarfile.open(path, "r:") as archive:
                    root = archive.next()
                    if root is not None and root.isdir() and root.name == path.stem:
                        return root.name
        return None

    @staticmethod
    def _tar_covers(path: Path, piece: Path) -> bool:
        """Every entry still in the directory has its bytes in the published tar."""
        if path.is_symlink() or not path.is_file():
            return False
        try:
            with tarfile.open(path, "r:") as archive:
                members = {member.name: member for member in archive}
                if piece.name not in members or not members[piece.name].isdir():
                    return False

                for root, dirs, files in os.walk(piece, onerror=_walk_error):
                    for name in dirs + files:
                        current = Path(root) / name
                        member = members.get(str(current.relative_to(piece.parent)))
                        if member is None or member.mode != stat.S_IMODE(current.lstat().st_mode):
                            return False
                        if current.is_symlink():
                            if not member.issym() or member.linkname != os.readlink(current):
                                return False
                        elif current.is_dir():
                            if not member.isdir():
                                return False
                        elif current.is_file():
                            while member.islnk():
                                target = members.get(member.linkname)
                                if target is None or target.offset >= member.offset:
                                    return False
                                member = target
                            if not member.isfile() or member.size != current.stat().st_size:
                                return False
                            packed = archive.extractfile(member)
                            if packed is None:
                                return False
                            with packed, current.open("rb") as plain:
                                while chunk := plain.read(1 << 20):
                                    if packed.read(len(chunk)) != chunk:
                                        return False
                                if packed.read(1):
                                    return False
                        else:
                            return False
        except (OSError, tarfile.TarError, KeyError):
            return False
        return True

    # --- the log and the indexes -----------------------------------------

    def _write_log(self) -> None:
        if not self.report.lines:
            return
        log = self.log
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write("".join(f"{line}\n" for line in self.report.lines))

    def _stage(self, path: Path) -> str:
        if path.is_file() and path.suffix == ".tar":
            return "tarred"
        return "gzipped" if self._record(path.name).get("gzipped") else "archived"

    def _files(self, path: Path) -> list[tuple[str, int]]:
        if path.is_file() and path.suffix == ".tar":
            with tarfile.open(path) as archive:
                return [(member.name, member.size) for member in archive.getmembers() if member.isfile()]
        out = []
        for root, _dirs, files in os.walk(path, onerror=_walk_error):
            for name in sorted(files):
                full = Path(root) / name
                out.append((str(full.relative_to(path.parent)), full.lstat().st_size))
        return sorted(out)

    def _archive_index(self) -> str:
        days = {key: f"{getattr(self.ages, key) / _DAY:g}" for key in ("archive", "gzip", "tar")}
        lines = [
            f"# Archived work from {self.workspace}",
            "",
            "Read this first. Each section is one piece of work that left the workspace. Its stage says how to "
            f"read it: archived (after {days['archive']} days unmodified) is plain files, read them as they are; "
            f"gzipped (after {days['gzip']} days) has one `.gz` per file, search with `zgrep -r PATTERN DIR` and "
            f"read with `zcat FILE.gz`; tarred (after {days['tar']} days) is one `.tar`, its files are listed "
            "below, read one with `tar -xOf PIECE.tar PATH | zcat`. Junk was removed when a piece was archived: "
            f"what went is under each piece and in `{self.log}`. A build directory's configuration, compiler "
            f"identification and finished binaries are under `{BUILD_KEPT}/`.",
            "",
        ]
        for root in (self.area, self.workspace):
            if (directory := root / PENDING).is_dir() and any(directory.iterdir()):
                lines += [f"Original files awaiting reconciliation: `{directory}`.", ""]
            if (directory := root / RECOVERY).is_dir():
                lines += [f"Original files retained for manual recovery: `{directory}`.", ""]
        for path in sorted(self.area.iterdir()):
            if path.name.startswith(".") or path.name in _OWN_FILES or path.name in (RECORDS, DESCRIPTIONS):
                continue
            name = self._piece_name(path)
            if name is None:
                continue
            record = self._record(name)
            try:
                files = self._files(path)
            except (OSError, tarfile.TarError) as exc:
                self.report.failed.append((path, str(exc)))
                continue
            lines += [f"## {name}", "",
                      f"- stage: {self._stage(path)}",
                      f"- path: {path}",
                      f"- came from: {record.get('from', 'unknown')}",
                      f"- last modified: {record.get('last_modified', 'unknown')}; archived {record.get('archived', 'unknown')}"
                      + (f"; gzipped {record['gzipped']}" if record.get("gzipped") else "")
                      + (f"; tarred {record['tarred']}" if record.get("tarred") else ""),
                      f"- size: {_human(sum(amount for _, amount in files))} in {len(files)} files"]
            description = self.area / DESCRIPTIONS / f"{name}.md"
            if description.is_file():
                lines += ["", description.read_text(encoding="utf-8", errors="replace").strip()]
            else:
                lines += ["- description: not written yet"]
            for key, title in (("kept_from_builds", "kept from build directories"), ("patches", "patches")):
                if record.get(key):
                    lines += [f"- {title}: " + ", ".join(f"`{item}`" for item in record[key])]
            if record.get("retired"):
                lines += ["- retired worktrees: " + ", ".join(
                    f"`{item['path']}` of {item['repository']}" + (f" (branch {item['branch']})" if item.get("branch") else "")
                    for item in record["retired"])]
            if record.get("removed"):
                removed = record["removed"]
                lines += [f"- removed when archived: {len(removed)} items, "
                          f"{_human(sum(item['bytes'] for item in removed))}"]
                lines += [f"  - `{item['path']}` {_human(item['bytes'])}, {item['kind']}" for item in removed[:LISTED_FILES_MAX]]
            lines += ["- files:"]
            lines += [f"  - `{name_}` {_human(amount)}" for name_, amount in files[:LISTED_FILES_MAX]]
            if len(files) > LISTED_FILES_MAX:
                lines += [f"  - ... {len(files) - LISTED_FILES_MAX} more"]
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _live_section(self) -> str:
        days = f"{self.ages.archive / _DAY:g}"
        lines = [SECTION_START, "## Live work (kept by js cleanup)", "",
                 f"Work unmodified for {days} days moves to {self.area}; its index is "
                 f"{self.area / INDEX}.", ""]
        for entry in sorted(self.workspace.iterdir()):
            if entry.name.startswith(".") or entry.name in _OWN_FILES or not entry.is_dir() or entry.is_symlink():
                continue
            stamp = newest(entry)
            lines.append(f"- `{entry.name}/` last modified {_date(stamp)}, {_human(size(entry))}")
        lines.append(SECTION_END)
        return "\n".join(lines) + "\n"

    def write_indexes(self) -> None:
        """The archive area's index, whole, and the live section of the
        workspace's index; the rest of that file stays as written."""
        if self.area.is_dir():
            self._replace(self.area / INDEX, self._archive_index())
        index = self.workspace / INDEX
        current = index.read_text(encoding="utf-8") if index.is_file() else ""
        section = self._live_section()
        if SECTION_START in current and SECTION_END in current:
            head, rest = current.split(SECTION_START, 1)
            updated = head + section + rest.split(SECTION_END, 1)[1].lstrip("\n")
        else:
            updated = (current.rstrip() + "\n\n" if current.strip() else "") + section
        self._replace(index, updated)

    def _replace(self, path: Path, text: str) -> None:
        """Write ``text`` to ``path`` whole, and only when it changes it."""
        path = self._inside(path)
        with _quiet():
            if path.read_text(encoding="utf-8") == text:
                return
        staged = path.with_name(f".{path.name}.tmp")
        staged.write_text(text, encoding="utf-8")
        os.replace(staged, path)

    def asked(self, pieces: list[Path]) -> None:
        """Note that the agent was asked about ``pieces`` as they are now."""
        for piece in pieces:
            record = self._record(piece.name)
            record["agent_asked"] = newest(piece, arrived=True)
            self._save_record(piece.name, record)

    def undescribed(self) -> list[Path]:
        """Archived pieces with no description yet."""
        if not self.area.is_dir():
            return []
        out = []
        for path in sorted(self.area.iterdir()):
            if path.name.startswith(".") or path.name in _OWN_FILES or path.name in (RECORDS, DESCRIPTIONS):
                continue
            name = self._piece_name(path)
            if name is not None and not (self.area / DESCRIPTIONS / f"{name}.md").is_file():
                out.append(path)
        return out
