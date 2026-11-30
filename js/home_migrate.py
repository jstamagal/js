"""`js migrate`: a home, or a project `.js/`, in the layout js used before
`etc/`, `lib/` and `var/` (`paths.PREVIOUS_LAYOUT_DIRS`, `paths.OLD_LAYER_DIRS`)
moved into the current one (the `js.paths` docstring is the map).

Where each old path goes is one table, `HOME_RULES` (`PROJECT_RULES` for a
project `.js/`): the old path, the new one, and how many levels of a
directory already there the old one is merged into. The same table says what
an old path written in a file or held by a symlink names now, except that
`agents` and `skills` keep naming theirs through the layout's links.

A migration is a plan made from the layer as it is, then the plan carried out
step by step:

  mkdir    a directory a move needs, or one of the skeleton's
  move     one rename; a directory goes whole, in place of an empty one there
  aside    what stands where a move goes, renamed into the journal's
           `displaced/`
  rmdir    a directory: an old one its moves emptied, or an empty one that a
           file or symlink takes the place of
  link     the `agents` and `skills` links
  relink   a symlink whose target names an old path
  rewrite  a text file naming old paths (jsrc, agent and skill files, saved
           tools, a chat's workspace record, git's worktree pointers), its
           bytes as they were kept in the journal's `before/`
  index    the session index's paths, from `sessions/` to `var/sessions/`

The journal under `var/lib/migrate/` holds the plan and records each step.
A run can resume work that it can verify, and `revert` undoes steps in reverse
order. Filesystems without handles use content evidence and snapshots of the
directories being moved. If such a run stops after starting a move, the
journal directs the operator to revert before retrying. The derived SQLite
cache is kept byte-for-byte in the journal when only content evidence is
available.

A layer is not migrated while it is in use: a chat in it held, another
process with a file under it open, or another process working in it.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from . import archive, init_home, messages as msgs, oslock, paths

DIR, FILE, ANY = "dir", "file", "any"


@dataclass(frozen=True)
class Rule:
    """Old path ``old`` goes to ``new``, both relative to the layer, by
    component; a `*` in ``old`` matches one name and the `*` in ``new`` takes
    it. ``kind`` is what the old path must be. ``merge`` is how many levels of
    a directory already at ``new`` the old directory is merged into before a
    name taken there is set aside. ``named`` is false where a path written
    with the old name still reaches the thing, through the layout's links."""

    old: tuple[str, ...]
    new: tuple[str, ...]
    kind: str = ANY
    merge: int = 1
    named: bool = True


def _rule(old: str, new: str, kind: str = ANY, merge: int = 1, named: bool = True) -> Rule:
    return Rule(tuple(old.split("/")), tuple(new.split("/")), kind, merge, named)


# The stock files a home replaced by a file of the same relative path beside
# `jsrc`; `paths.find` reads them from `etc/` now.
_STOCK = ("fset", "secret-patterns", "help", "snippets", "tool_descriptions", "scaffold", "schedule")

HOME_RULES: tuple[Rule, ...] = (
    _rule("agents", "etc/agents", named=False),
    _rule("skills", "lib/skills", named=False),
    _rule("commands", "etc/commands"),
    _rule("toolbox", "bin"),
    _rule("auth", "etc/auth"),
    _rule("custom", "etc/custom"),
    _rule("config/themes", "etc/themes"),
    _rule("config/keybindings", "etc/keybindings"),
    _rule("config/*", "etc/*"),
    _rule("sessions", "var/sessions", merge=2),
    _rule("logs", "var/log", merge=2),
    _rule("state/commit-backups", "var/lib/commit-backups"),
    _rule("state/kernel", "var/lib/kernel"),
    _rule("state/tool-results", "var/lib/tool-results"),
    _rule("state/jail", "var/cache/jail"),
    _rule("state/kill.log", "var/log/kill.log"),
    # DEBUG_LOG's record of an agent's events, for a run that saves no chat.
    _rule("state/*/debug.log", "var/log/*/events.jsonl", FILE),
    # An agent's latest.json and run.lock (`paths.agent_cache_dir`).
    _rule("state/*", "var/cache/agents/*", DIR),
    _rule("state/*", "var/lib/*", FILE),
    _rule("cache/tmp", "tmp"),
    _rule("cache", "var/cache"),
    _rule("work/notes", "var/lib/notes"),
    _rule("work", "home", merge=2),
    _rule("worktrees", "home/worktrees"),
    _rule("plans", "var/lib/plans"),
    _rule("probes", "var/lib/probes", merge=2),
    _rule("archive/logs", "var/archive/log", merge=2),
    _rule("archive/work", "var/archive/home", merge=2),
    _rule("archive", "var/archive", merge=2),
    *(_rule(name, f"etc/{name}") for name in _STOCK),
)

PROJECT_RULES: tuple[Rule, ...] = (
    _rule("agents", "etc/agents", named=False),
    _rule("skills", "lib/skills", named=False),
    _rule("commands", "etc/commands"),
    _rule("toolbox", "bin"),
)

# What may stand at the top of a layer and stays where it is.
HOME_KEEP = frozenset({"jsrc", "JS.md", "JS.local.md", "tools.yaml", "config.toml", "bin", "etc", "lib", "var",
                       "tmp", "home", ".agents"})
PROJECT_KEEP = frozenset({"jsrc", "jsrc.local", "JS.md", "JS.local.md", "tools.yaml", paths.ISOLATE_MARKER,
                          "etc", "lib", "bin", ".gitignore", ".gitkeep"})
# The text files at the top of a layer that may name old paths.
_TOP_TEXT = ("jsrc", "jsrc.local", "JS.md", "JS.local.md", "tools.yaml")
# A layer's trees whose text files may name old paths: its configuration.
_CONFIG_TREES = ("etc", "lib", "bin")
# In those trees, what is a record of what happened, not configuration: a
# `.log` file, and anything under a `memory/` directory (an agent's memory).
# A record keeps the paths it was written with.
_RECORD_SUFFIX = ".log"
_RECORD_DIR = "memory"


def is_record(layer_root: Path, path: Path) -> bool:
    """Whether ``path`` under ``layer_root`` is a record (`_RECORD_SUFFIX`,
    `_RECORD_DIR`), which the migration leaves as it was written."""
    if path.name.endswith(_RECORD_SUFFIX):
        return True
    try:
        parts = path.relative_to(layer_root).parts[:-1]
    except ValueError:
        parts = path.parts[:-1]
    return _RECORD_DIR in parts
# The skeleton a migrated home gets, as `paths.layout_dirs` names it.
_HOME_SKELETON = ("bin", "etc", "etc/agents", "lib", "lib/skills", "var", "var/sessions", "var/log", "var/cache",
                  "var/lib", "tmp", "home")
# A text file larger than this is not searched for old paths.
TEXT_MAX = 8 << 20
_SQLITE_SIDES = ("-wal", "-shm", "-journal")
JOURNAL_ROOT = Path("var", "lib", "migrate")
PLAN_FILE = "plan.jsonl"
DONE_FILE = "done"
_GITDIR = re.compile(r"^gitdir: *(.+?) *$", re.MULTILINE)


@dataclass(frozen=True)
class Layer:
    """What is migrated: the home, or one project's `.js/`."""

    root: Path
    is_home: bool

    @property
    def rules(self) -> tuple[Rule, ...]:
        return HOME_RULES if self.is_home else PROJECT_RULES

    @property
    def keep(self) -> frozenset[str]:
        return HOME_KEEP if self.is_home else PROJECT_KEEP


@dataclass
class Step:
    """One step of a plan; ``path`` and ``target`` are absolute. For a rewrite,
    ``before`` and ``after`` are the file's sha256 before and after, and
    ``edits`` each [start, end, old, new] of it, the bytes as surrogate-escaped
    text, with ``lines`` the line of each. For a move, ``before`` is `empty`
    when it takes the place of an empty directory. The source device and
    inode and filesystem handle identify moved entries, displaced entries,
    and the session index across renames and writes. For a relink, ``before`` is
    the link's target before and ``target`` after. For the index, ``before``
    and ``target`` are the path prefixes."""

    kind: str
    path: str
    target: str = ""
    before: str = ""
    after: str = ""
    edits: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    source_inode: int | None = None
    source_device: int | None = None
    source_handle: str | None = None
    source_origin: str = ""
    index_sidecars: dict[str, list[int | str | None]] | None = None
    index_tracked: bool = False


@dataclass
class Plan:
    layer: Layer
    journal: Path
    steps: list[Step] = field(default_factory=list)
    # (path, why): what the plan leaves as it is, and says so.
    left: list[tuple[Path, str]] = field(default_factory=list)
    # (path, why): what keeps the plan from being carried out.
    blocked: list[tuple[Path, str]] = field(default_factory=list)


# --- the table ---------------------------------------------------------------------------


def _matches(pattern: tuple[str, ...], rel: tuple[str, ...]) -> bool:
    return len(pattern) == len(rel) and all(p in ("*", r) for p, r in zip(pattern, rel))


def rule_for(rules: tuple[Rule, ...], rel: tuple[str, ...], is_dir: bool | None) -> Rule | None:
    """The rule for the old path ``rel``: of those matching it, the one with
    the most leading components named rather than `*`, the earlier of two
    alike. ``is_dir`` is None when the kind is not known, and a rule of either
    kind matches then."""
    found = [rule for rule in rules if _matches(rule.old, rel)
             and (rule.kind == ANY or is_dir is None or (rule.kind == DIR) == is_dir)]
    return max(found, key=lambda rule: tuple(part != "*" for part in rule.old), default=None)


def _deeper(rules: tuple[Rule, ...], rel: tuple[str, ...]) -> bool:
    """Whether some rule names a path below ``rel``."""
    return any(len(rule.old) > len(rel) and _matches(rule.old[:len(rel)], rel) for rule in rules)


def _new_rel(rule: Rule, rel: tuple[str, ...]) -> tuple[str, ...]:
    taken = iter(part for part, pattern in zip(rel, rule.old) if pattern == "*")
    return tuple(next(taken) if part == "*" else part for part in rule.new)


def _target_prefix(base: Path, parts: tuple[str, ...]) -> tuple[Path, tuple[str, ...]]:
    """Fold parent lookups through real directories and keep the rest of the traversal."""
    parents = parts.count("..")
    for index, part in enumerate(parts):
        if part == "..":
            base = base.parent
            parents -= 1
        elif part != ".":
            base /= part
            if parents and not _real_dir(base):
                return base, parts[index + 1:]
    return base, parts[-1:] if parts[-1:] == (".",) else ()


def map_rel(layer: Layer, rel: tuple[str, ...], *, named: bool) -> tuple[str, ...] | None:
    """Where the old path ``rel`` (components under the layer) is in the
    current layout, by the longest leading part of it a rule names; None when
    no rule names it. With ``named``, keep the layout's aliases. A parent
    traversal through the old layout can also be rebased to a stable path."""
    parts = tuple(part for part in rel[:-1] if part != ".") + rel[-1:]
    rebased = False
    if ".." in parts:
        prefix, tail = _target_prefix(layer.root, parts)
        if prefix.is_relative_to(layer.root):
            relative = prefix.relative_to(layer.root)
        else:
            relative = Path(os.path.relpath(prefix, layer.root))
        direct = relative.parts + tail or (".",)
        rebased = direct != parts
        parts = direct
    for length in range(len(parts), 0, -1):
        head = parts[:length]
        if length < len(parts):
            is_dir: bool | None = True
        else:
            here = layer.root.joinpath(*head)
            is_dir = here.is_dir() if os.path.lexists(here) else None
        rule = rule_for(layer.rules, head, is_dir)
        if rule is not None:
            # Deeper rules only apply inside directories the planner can walk.
            parents = (layer.root.joinpath(*head[:i]) for i in range(1, length))
            if any(os.path.lexists(parent) and not _real_dir(parent) for parent in parents):
                continue
            if named and not rule.named:
                return parts if rebased else rel
            return _new_rel(rule, head) + parts[length:]
    return parts if rebased else None


def _old_tops(layer: Layer) -> frozenset[str]:
    return frozenset(rule.old[0] for rule in layer.rules)


# --- planning ----------------------------------------------------------------------------


def _real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _redirected_directory(path: Path, root: Path) -> Path | None:
    """The first existing component that is not a real directory."""
    for directory in (*reversed(path.parents), path):
        if directory.is_relative_to(root) and os.path.lexists(directory) and not _real_dir(directory):
            return directory
    return None


def _is_empty(path: Path) -> bool:
    with os.scandir(path) as entries:
        return next(entries, None) is None


def _device(path: Path) -> int | None:
    """The filesystem of ``path``, or of its nearest ancestor that exists."""
    for candidate in (path, *path.parents):
        with contextlib.suppress(OSError):
            return os.lstat(candidate).st_dev
    return None


def _shown(layer: Layer, path: Path | str) -> str:
    """``path`` as the report shows it: relative to the layer when inside it."""
    path = Path(path)
    try:
        return path.relative_to(layer.root).as_posix()
    except ValueError:
        return str(path)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sorted_entries(directory: Path) -> list[os.DirEntry]:
    with os.scandir(directory) as entries:
        return sorted(entries, key=lambda entry: entry.name)


class _Planner:
    """Builds a `Plan` against a picture of the layer as the steps so far leave
    it: what they made, what they took away, and what the moves carried
    where."""

    def __init__(self, layer: Layer, journal: Path) -> None:
        self.layer = layer
        self.plan = Plan(layer, journal)
        self.moves: list[tuple[Path, Path]] = []
        self._move_identities: dict[Path, dict[str, int | str]] = {}
        self._relocations: dict[tuple[str, ...], list[tuple[int, Path | None]]] = {}
        self._made: set[Path] = set()     # made by a mkdir or a link, or the journal's
        self._links: set[Path] = set()    # made by a link
        self._gone: set[Path] = set()     # moved away, set aside or removed
        self._asides: list[Path] = []
        for directory in (journal, *journal.parents):
            if directory == layer.root or not directory.is_relative_to(layer.root):
                break
            self._made.add(directory)
        self._prefix_layers: dict[bytes, Layer] = {}
        for named_layer in self._named_layers():
            for prefix in self._prefixes(named_layer):
                self._prefix_layers.setdefault(prefix, named_layer)
        alternatives = b"|".join(re.escape(prefix) for prefix in sorted(self._prefix_layers, key=len, reverse=True))
        base = rb"(?P<base>" + alternatives + rb")/"
        self._reference = re.compile(rb"(?<![\w./~$%{-])" + base + rb"(?P<relative>[\w.@%+=:~/-]*)")
        known_path = rb"(?:" + alternatives + rb")/"
        path_start = known_path + rb"|/|~/|\.\.?/"
        self._quoted = re.compile(
            rb"""(?P<quote>["'])(?=:*(?:""" + path_start + rb"""))(?P<body>(?:(?!(?P=quote))[^\r\n])*)(?P=quote)"""
        )
        self._quoted_reference = re.compile(base + rb"(?P<relative>.*)")
        self._known_separator = re.compile(rb":(?=" + known_path + rb")")
        self._path_separator = re.compile(rb":(?=/|~/|\.\.?/)")

    # The picture.

    def _carried(self, path: Path) -> tuple[Path, Path] | None:
        """The move whose target ``path`` is at or under, the nearest: (its
        source, its target)."""
        best: tuple[Path, Path] | None = None
        for source, target in self.moves:
            if (path == target or path.is_relative_to(target)) and (best is None or len(target.parts) >= len(best[1].parts)):
                best = (source, target)
        return best

    def _gone_at(self, path: Path, stop: Path, *, stop_too: bool = True) -> bool:
        """Whether ``path`` or an ancestor of it down to ``stop`` (with
        ``stop_too``, ``stop`` included) is gone."""
        for ancestor in (path, *path.parents):
            if ancestor == stop and not stop_too:
                return False
            if ancestor in self._gone:
                return True
            if ancestor == stop:
                return False
        return False

    def _on_disk(self, path: Path) -> Path | None:
        """The path on disk that holds now what the plan leaves at ``path``;
        None when nothing on disk will be there."""
        carried = self._carried(path)
        if carried is not None:
            source, target = carried
            inner = source / path.relative_to(target)
            if self._gone_at(path, target) or self._gone_at(inner, source, stop_too=False):
                return None
            return inner
        if self._gone_at(path, self.layer.root):
            return None
        return path

    def exists(self, path: Path) -> bool:
        if path in self._made:
            return True
        disk = self._on_disk(path)
        return disk is not None and os.path.lexists(disk)

    def is_dir(self, path: Path) -> bool:
        if path in self._made:
            return path not in self._links
        disk = self._on_disk(path)
        return disk is not None and _real_dir(disk)

    def children(self, path: Path) -> set[str]:
        names = {made.name for made in self._made if made.parent == path}
        disk = self._on_disk(path) if path not in self._made else None
        if disk is not None and _real_dir(disk):
            names |= {entry.name for entry in _sorted_entries(disk) if self.exists(path / entry.name)}
        return names

    def _empty_dir(self, path: Path) -> bool:
        return self.is_dir(path) and not self.children(path)

    def _add(self, step: Step) -> None:
        self.plan.steps.append(step)

    def _dir(self, path: Path) -> None:
        if self.exists(path):
            return
        self._dir(path.parent)
        self._add(Step("mkdir", str(path)))
        self._made.add(path)

    def _check_destination(self, parent: Path) -> bool:
        if (redirected := _redirected_directory(parent, self.layer.root)) is not None:
            blocked = (redirected, msgs.MIGRATE_DESTINATION_DIRECTORY.text(path=redirected))
            if blocked not in self.plan.blocked:
                self.plan.blocked.append(blocked)
            return False
        return True

    def _planned_identity(self, path: Path) -> dict[str, int | str] | None:
        try:
            device, inode, handle = _identity(path)
        except OSError as exc:
            self.plan.blocked.append((path, str(exc)))
            return None
        if handle is None:
            self.plan.blocked.append((path, msgs.MIGRATE_HANDLE_UNAVAILABLE.text(path=path)))
            return None
        identity = {"source_device": device, "source_inode": inode, "source_handle": handle}
        if _tree_identity(handle):
            identity["source_origin"] = str(path)
        return identity

    def _move(self, source: Path, target: Path, *, empty: bool = False) -> None:
        identity = self._planned_identity(source)
        if identity is None:
            return
        self._move_identities[target] = identity
        self._add(Step("move", str(source), str(target), before="empty" if empty else "", **identity))
        self.moves.append((source, target))
        self._relocations.setdefault(source.parts, []).append((len(self.plan.steps), target))
        self._gone.add(source)
        self._gone.discard(target)

    def _aside(self, path: Path) -> None:
        """Set ``path`` aside into the journal, and beside an SQLite database
        its write-ahead log, shared memory and rollback journal with it."""
        sides = [path.with_name(path.name + side) for side in _SQLITE_SIDES] if path.suffix in (".sqlite", ".db") else []
        for each in (path, *sides):
            if not self.exists(each):
                continue
            disk = self._on_disk(each)
            if disk is None:
                self.plan.blocked.append((each, msgs.MIGRATE_ASIDE_SOURCE.text()))
                continue
            identity = self._planned_identity(disk)
            if identity is None:
                continue
            displaced = self.plan.journal / "displaced" / each.relative_to(self.layer.root)
            self._add(Step("aside", str(each), str(displaced), **identity))
            self._asides.append(each)
            self._relocations.setdefault(each.parts, []).append((len(self.plan.steps), None))
            self._gone.add(each)
            self._made.discard(each)

    def _rmdir(self, path: Path) -> None:
        self._add(Step("rmdir", str(path)))
        self._gone.add(path)
        self._made.discard(path)

    def _blocked(self, source: Path, target: Path) -> bool:
        if not self._check_destination(target.parent):
            return True
        try:
            info = os.lstat(source)
        except OSError as exc:
            self.plan.blocked.append((source, str(exc)))
            return True
        if _real_dir(source) and info.st_dev != _device(source.parent):
            self.plan.blocked.append((source, msgs.MIGRATE_WHY_MOUNT.text()))
            return True
        if info.st_dev != _device(target.parent):
            self.plan.blocked.append((source, msgs.MIGRATE_WHY_DEVICE.text(target=_shown(self.layer, target))))
            return True
        return False

    def move_tree(self, source: Path, target: Path, merge: int) -> None:
        """``source`` to ``target``: renamed whole when ``target`` is free or
        an empty directory, merged ``merge`` levels into a directory there,
        else with what is there set aside first."""
        if self._blocked(source, target):
            return
        if not self.exists(target):
            self._dir(target.parent)
            self._move(source, target)
        elif self._empty_dir(target):
            if _real_dir(source):
                self._move(source, target, empty=True)
            else:
                self._rmdir(target)
                self._move(source, target)
        elif merge > 0 and _real_dir(source) and self.is_dir(target):
            if self.layer.is_home and source == self.layer.root / "cache":
                self._separate_index_bundles(source, target)
            for child in _sorted_entries(source):
                if not self._gone_at(Path(child.path), source):
                    self.move_tree(Path(child.path), target / child.name, merge - 1)
            self._rmdir(source)
        else:
            self._aside(target)
            self._dir(target.parent)
            self._move(source, target)

    def _separate_index_bundles(self, source: Path, target: Path) -> None:
        """Keep both caches' files together when merging their directories."""
        old = source / "sessions.sqlite"
        new = target / old.name
        if os.path.lexists(old):
            self._aside(new)
        elif any(self.exists(member) for member in _index_files(new)):
            for sidecar in _index_sidecars(old):
                if os.path.lexists(sidecar):
                    self.plan.blocked.append((sidecar, msgs.MIGRATE_INDEX_ORPHAN.text(path=sidecar)))

    def place(self, path: Path, rel: tuple[str, ...]) -> None:
        """Plan the old path ``path`` (``rel`` under the layer) by the table."""
        rules = self.layer.rules
        own = rule_for(rules, rel, path.is_dir())
        if _real_dir(path) and _deeper(rules, rel):
            unplaced = False
            for child in _sorted_entries(path):
                child_rel, child_path = rel + (child.name,), Path(child.path)
                if rule_for(rules, child_rel, child_path.is_dir()) is not None or _deeper(rules, child_rel):
                    self.place(child_path, child_rel)
                elif own is None:
                    self.plan.left.append((child_path, msgs.MIGRATE_WHY_UNKNOWN.text()))
                    unplaced = True
            if own is not None:
                self.move_tree(path, self.layer.root.joinpath(*_new_rel(own, rel)), own.merge)
            elif not unplaced:
                self._rmdir(path)
            return
        if own is None:
            self.plan.left.append((path, msgs.MIGRATE_WHY_UNKNOWN.text()))
            return
        self.move_tree(path, self.layer.root.joinpath(*_new_rel(own, rel)), own.merge)

    def _layout_link(self, name: str) -> bool:
        """Whether the top-level ``name`` is the layout's link of that name, or
        a link leading where it leads."""
        link = self.layer.root / name
        target = dict(paths.LAYER_LINKS).get(name)
        return (target is not None and link.is_symlink()
                and os.path.realpath(link) == os.path.realpath(self.layer.root / target))

    def lay_out(self) -> None:
        """The moves: each top-level entry by the table."""
        tops = _old_tops(self.layer)
        for entry in _sorted_entries(self.layer.root):
            if entry.name in self.layer.keep or self._layout_link(entry.name):
                continue
            path = Path(entry.path)
            if entry.name in tops:
                self.place(path, (entry.name,))
            else:
                why = msgs.MIGRATE_WHY_UNKNOWN if self.layer.is_home else msgs.MIGRATE_WHY_PROJECT_UNKNOWN
                self.plan.left.append((path, why.text()))

    def finish_layout(self) -> None:
        """The home's skeleton, and the two links where their names are free."""
        if self.layer.is_home:
            for rel in _HOME_SKELETON:
                path = self.layer.root / rel
                if self._check_destination(path.parent):
                    self._dir(path)
        for name, target in paths.LAYER_LINKS:
            link = self.layer.root / name
            if self.exists(link) or not self.exists(self.layer.root / target):
                continue
            self._add(Step("link", str(link), str(target)))
            self._made.add(link)
            self._links.add(link)

    # Where things are after the moves.

    def after(self, path: Path) -> Path | None:
        """Where ``path`` is once the moves are done; None when it is set aside."""
        last_step = 0
        while True:
            parts = path.parts
            # Only the path and its ancestors can carry it. Among them the
            # earliest remaining journal step applies first, even on a chain.
            match = min(
                ((step, depth, target) for depth in range(1, len(parts) + 1)
                 for step, target in self._relocations.get(parts[:depth], ()) if step > last_step),
                default=None,
            )
            if match is None:
                return path
            last_step, depth, target = match
            if target is None:
                return None
            path = target.joinpath(*parts[depth:])

    # The fixes.

    def _named_layers(self) -> list[Layer]:
        """The layers whose old paths a file here may name: this one, and for a
        project `.js/` the home too."""
        home = Layer(paths.home(), True)
        return [self.layer] if self.layer.is_home or home.root == self.layer.root else [self.layer, home]

    @staticmethod
    def _prefixes(layer: Layer) -> list[bytes]:
        """How a file may spell ``layer``'s directory: its path (resolved too),
        and for the home `$JS_HOME` in each spelling js expands, and `~/.js`,
        `$HOME/.js` and `${HOME}/.js` when it is the operator's own."""
        spelled = {str(layer.root), os.path.realpath(layer.root)}
        if layer.is_home:
            spelled |= {"$JS_HOME", "${JS_HOME}", "{{JS_HOME}}", "%%JS_HOME%%"}
            if layer.root == paths.default_home().resolve(strict=False):
                spelled |= {"~/.js", "$HOME/.js", "${HOME}/.js"}
        return sorted((os.fsencode(text) for text in spelled), key=len, reverse=True)

    def _reference_spans(self, data: bytes) -> Iterator[tuple[re.Match[bytes], bool]]:
        """Match quoted path components and unquoted references in their original bytes."""
        cursor = 0
        for quote in self._quoted.finditer(data):
            for found in self._reference.finditer(data, cursor, quote.start()):
                yield found, False
            start, end = quote.span("body")
            for separator in self._known_separator.finditer(data, start, end):
                yield from self._quoted_paths(data, start, separator.start())
                start = separator.end()
            yield from self._quoted_paths(data, start, end)
            cursor = quote.end()
        for found in self._reference.finditer(data, cursor):
            yield found, False

    def _quoted_paths(self, data: bytes, start: int, end: int) -> Iterator[tuple[re.Match[bytes], bool]]:
        whole = self._quoted_reference.fullmatch(data, start, end)
        if whole is not None and self._reference_exists(whole):
            yield whole, True
            return
        for separator in self._path_separator.finditer(data, start, end):
            if self._literal_colon(data, start, separator.end()):
                continue
            if found := self._quoted_reference.fullmatch(data, start, separator.start()):
                yield found, True
            start = separator.end()
        if found := self._quoted_reference.fullmatch(data, start, end):
            yield found, True

    def _literal_colon(self, data: bytes, start: int, end: int) -> bool:
        """An on-disk path component can end in a colon, even inside a quoted list."""
        found = self._quoted_reference.fullmatch(data, start, end)
        return found is not None and self._reference_exists(found)

    def _reference_exists(self, found: re.Match[bytes]) -> bool:
        layer = self._prefix_layers[found.group("base")]
        return os.path.lexists(layer.root / os.fsdecode(found.group("relative")).lstrip("/"))

    def references(self, data: bytes) -> tuple[list[list], list[int], list[tuple[int, str]]]:
        """The edits that make ``data`` name the current layout where it names
        an old path, the line of each, and each (line, path) written that has
        no one place now. A path under this layer is read before one under the
        home that spells it too."""
        edits: list[list] = []
        lines: list[int] = []
        unplaced: list[tuple[int, str]] = []
        for found, quoted in self._reference_spans(data):
            base = found.group("base")
            layer = self._prefix_layers[base]
            relative = found.group("relative")
            trimmed = relative if quoted else relative.rstrip(b".,:;")
            parts = tuple(part for part in os.fsdecode(trimmed).split("/") if part)
            if not parts or parts[0] not in _old_tops(layer):
                continue
            line = data.count(b"\n", 0, found.start()) + 1
            mapped = map_rel(layer, parts, named=True)
            if mapped is None:
                unplaced.append((line, os.fsdecode(base + b"/" + trimmed)))
                continue
            if mapped == parts:
                continue
            new = "/".join(mapped) + ("/" if trimmed.endswith(b"/") else "")
            start, end = found.start("relative"), found.start("relative") + len(trimmed)
            edits.append([start, end, os.fsdecode(data[start:end]), new])
            lines.append(line)
        return edits, lines, unplaced

    def _rewrite(self, later: Path, edits: list[list], lines: list[int], data: bytes) -> None:
        if edits:
            self._add(Step("rewrite", str(later), before=_sha(data), after=_sha(_apply_edits(data, edits)),
                           edits=edits, lines=lines, **self._move_identities.get(later, {})))

    def text_file(self, now: Path, later: Path) -> None:
        """Plan the rewrite of the text file now at ``now``, at ``later`` after the moves."""
        try:
            if now.is_symlink() or not now.is_file():
                return
            if now.stat().st_size > TEXT_MAX:
                self.plan.left.append((later, msgs.MIGRATE_WHY_LARGE.text(size=TEXT_MAX)))
                return
            data = now.read_bytes()
        except OSError as exc:
            self.plan.left.append((later, str(exc)))
            return
        if b"\0" in data[:8192]:
            return
        edits, lines, unplaced = self.references(data)
        for line, reference in unplaced:
            self.plan.left.append((later, msgs.MIGRATE_WHY_REFERENCE.text(line=line, reference=reference)))
        self._rewrite(later, edits, lines, data)

    def link(self, now: Path, later: Path) -> None:
        """Plan the relink of the symlink now at ``now``, at ``later`` after the
        moves: an absolute target by the table, a relative one to where its
        target is after the moves, from where the link is then."""
        try:
            target = os.readlink(now)
        except OSError:
            return
        if os.path.isabs(target):
            new = self._map_reference(target) or target
        else:
            parts = tuple(part for part in target.split("/") if part)
            old_target, tail = _target_prefix(now.parent, parts)
            moved = self.after(old_target) or old_target
            still = (now.parent == later.parent and old_target == moved) or (
                not tail and Path(os.path.normpath(later.parent / target)) == moved)
            if still:
                new = target
            else:
                new = "/".join((os.path.relpath(moved, later.parent), *tail))
                if target.endswith("/"):
                    new += "/"
        if new != target:
            self._add(Step("relink", str(later), new, before=target, **self._move_identities.get(later, {})))

    def _map_reference(self, text: str) -> str | None:
        """The absolute path ``text``, under this layer or the home, as the
        table maps it; None when it names no old path."""
        for layer in self._named_layers():
            for root in (str(layer.root), os.path.realpath(layer.root)):
                prefix = root.rstrip("/") + "/"
                if text.startswith(prefix):
                    parts = tuple(part for part in text[len(prefix):].split("/") if part)
                    if parts and parts[0] in _old_tops(layer):
                        mapped = map_rel(layer, parts, named=True)
                        if mapped is not None and mapped != parts:
                            return prefix + "/".join(mapped)
                        return None
        return None

    def _git_line(self, record: Path, later: Path, new_for) -> None:
        """Rewrite the `gitdir:` line of the `.git` file ``record`` (at ``later``
        after the moves) to ``new_for(written)``."""
        try:
            data = record.read_bytes()
        except OSError:
            return
        text = os.fsdecode(data)
        match = _GITDIR.search(text)
        if match is None:
            return
        written = match.group(1)
        new = new_for(written)
        if new != written:
            start, end = len(os.fsencode(text[:match.start(1)])), len(os.fsencode(text[:match.end(1)]))
            self._rewrite(later, [[start, end, written, new]], [text.count("\n", 0, match.start()) + 1], data)

    def git_file(self, now: Path, later: Path) -> None:
        """A linked worktree's or submodule's `.git` file: its `gitdir:` line
        to where that directory is after the moves, and the worktree's entry
        in its repository (`gitdir` there) to where this file is then."""
        try:
            match = _GITDIR.search(os.fsdecode(now.read_bytes()))
        except OSError:
            return
        if match is None:
            return
        admin = Path(os.path.normpath(now.parent / match.group(1)))
        admin_later = self.after(admin) or admin

        def new_for(written: str) -> str:
            return str(admin_later) if os.path.isabs(written) else os.path.relpath(admin_later, later.parent)

        self._git_line(now, later, new_for)
        record = admin / "gitdir"
        try:
            data = record.read_bytes()
        except OSError:
            return
        written = os.fsdecode(data).strip()
        if now == later or not written or os.path.realpath(written) != os.path.realpath(now):
            return
        start = data.index(os.fsencode(written))
        self._rewrite(self.after(record) or record, [[start, start + len(os.fsencode(written)), written, str(later)]],
                      [1], data)

    def git_dir(self, now: Path) -> None:
        """A repository's `.git` directory in a moved tree: each linked worktree
        it has outside the moves keeps its `.git` file pointing at its entry."""
        try:
            entries = _sorted_entries(now / "worktrees")
        except OSError:
            return
        for entry in entries:
            try:
                worktree_git = Path(os.fsdecode((Path(entry.path) / "gitdir").read_bytes()).strip())
            except OSError:
                continue
            if self.after(worktree_git) != worktree_git or not worktree_git.is_file():
                continue  # a worktree inside the moves is fixed from its own `.git` file
            self._git_line(worktree_git, worktree_git,
                           lambda written: str(self.after(Path(written)) or written) if os.path.isabs(written) else written)

    def workspace(self, now: Path, later: Path) -> None:
        """A chat's `workspace` record: the workspace's path under the home, by
        the table."""
        try:
            data = now.read_bytes()
        except OSError:
            return
        written = os.fsdecode(data).strip()
        parts = tuple(written.split("/"))
        if not written or os.path.isabs(written) or ".." in parts or parts[0] not in _old_tops(self.layer):
            return
        mapped = map_rel(self.layer, parts, named=True)
        if mapped is None or mapped == parts:
            return
        start = data.index(os.fsencode(written))
        self._rewrite(later, [[start, start + len(os.fsencode(written)), written, "/".join(mapped)]], [1], data)

    def fix(self) -> None:
        """The relinks and rewrites the moves need, the session index, and a
        theme the jsrc picks."""
        sessions = self.layer.root / "sessions"
        sources = {source for source, _target in self.moves}
        # Each moved tree once: a move inside another's source is walked on its own.
        for source, target in self.moves:
            text = target.relative_to(self.layer.root).parts[0] in _CONFIG_TREES
            workspace = source == sessions or source.is_relative_to(sessions)
            for now in _walk(source, sources - {source}, sessions=sessions if workspace else None):
                if (later := self.after(now)) is not None:
                    self._fix_entry(now, later, text=text, workspace=workspace)
        # What stays where it is: the top of the layer and its configuration trees.
        for entry in _sorted_entries(self.layer.root):
            now = Path(entry.path)
            if now in sources or self.after(now) != now:
                continue
            if entry.name in _CONFIG_TREES and _real_dir(now):
                for inner in _walk(now, set(self._asides) | {self.plan.journal}):
                    if self.after(inner) == inner:
                        self._fix_entry(inner, inner, text=True, workspace=False)
            elif entry.is_symlink():
                self.link(now, now)
            elif entry.name in _TOP_TEXT:
                self.text_file(now, now)
        self._index()
        self._theme()

    def _fix_entry(self, now: Path, later: Path, *, text: bool, workspace: bool) -> None:
        """Plan what ``now`` needs at ``later``. Under the chats (``workspace``)
        that is a symlink or a chat's workspace record: a `.git` or a virtual
        environment there is an undo copy, which nothing runs."""
        if now.is_symlink():
            self.link(now, later)
        elif workspace:
            if now.name == paths.WORKSPACE_FILE and now.is_file():
                self.workspace(now, later)
        elif now.name == ".git" and now.is_file():
            self.git_file(now, later)
        elif now.name == ".git" and now.is_dir():
            self.git_dir(now)
        elif now.name == "pyvenv.cfg" and now != later:
            self.plan.left.append((later.parent, msgs.MIGRATE_WHY_VENV.text()))
        elif text and now.is_file() and not is_record(self.layer.root, now):
            self.text_file(now, later)

    def _index(self) -> None:
        """The session index's paths, when the chats and the index both move."""
        if not self.layer.is_home:
            return
        old = self.layer.root / "cache" / "sessions.sqlite"
        later = self.after(old)
        if (not _real_dir(old.parent) or old.is_symlink() or not old.is_file() or later is None or later == old
                or not _real_dir(self.layer.root / "sessions")):
            return
        if not self._check_destination(later.parent):
            return
        for database in (old, later):
            for member in _index_files(database):
                if member.is_symlink():
                    self.plan.blocked.append((member, msgs.MIGRATE_INDEX_PATH.text(path=member)))
                    return
        root = os.path.realpath(self.layer.root)
        before, after = os.path.join(root, "sessions") + "/", os.path.join(root, "var", "sessions") + "/"
        identity = self._planned_identity(old)
        if identity is not None:
            sidecars = {}
            for member in _index_files(later):
                if member != later and (disk := self._on_disk(member)) is not None and os.path.lexists(disk):
                    sidecars[member.name] = _durable_identity(disk)
            self._add(Step("index", str(later), after, before=before, index_tracked=True,
                           index_sidecars=sidecars, **identity))

    def _theme(self) -> None:
        """Say so when the home's jsrc picks a theme the migrated home will not have."""
        if not self.layer.is_home:
            return
        try:
            text = (self.layer.root / "jsrc").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        for found in re.finditer(r"^\s*fset\s+THEME\s+(\S+)", text, re.MULTILINE):
            name = found.group(1)
            places = (self.layer.root / "config" / "themes" / name, self.layer.root / "etc" / "themes" / name,
                      paths.defaults_dir() / "themes" / name)
            if not any(place.is_file() and self.after(place) is not None for place in places):
                self.plan.left.append((self.layer.root / "jsrc", msgs.MIGRATE_WHY_THEME.text(name=name)))


def _walk(top: Path, skip: set[Path], *, sessions: Path | None = None) -> Iterator[Path]:
    """Walk migration candidates, pruning skipped paths, Git metadata,
    symlink targets and chat undo directories."""
    def undo_copy(path: Path) -> bool:
        return sessions is not None and paths.UNDO_DIR in path.relative_to(sessions).parts[2:]

    if undo_copy(top):
        return
    yield top
    if not _real_dir(top) or top.name == ".git":
        return
    for directory, dirs, files in os.walk(top, onerror=lambda _exc: None):
        here = Path(directory)
        dirs[:] = [name for name in dirs if here / name not in skip and not undo_copy(here / name)]
        for name in (*dirs, *files):
            path = here / name
            if path not in skip and not undo_copy(path):
                yield path
        dirs[:] = [name for name in dirs if name != ".git"]


def plan(layer: Layer, journal: Path | None = None) -> Plan:
    """The migration of ``layer`` as it stands; nothing is changed."""
    planner = _Planner(layer, journal or new_journal())
    if (redirected := _redirected_directory(planner.plan.journal.parent, paths.home())) is not None:
        planner.plan.blocked.append((redirected, msgs.MIGRATE_DESTINATION_DIRECTORY.text(path=redirected)))
        return planner.plan
    planner.lay_out()
    planner.finish_layout()
    planner.fix()
    return planner.plan


def needed(layer: Layer) -> bool:
    """Whether anything at the top of ``layer`` is of the layout before."""
    planner = _Planner(layer, new_journal())
    planner.lay_out()
    return bool(planner.moves or planner.plan.blocked or any(step.kind == "rmdir" for step in planner.plan.steps))


# --- the journal -------------------------------------------------------------------------


def journals_dir() -> Path:
    """Where every migration's journal is: the home's `var/lib/migrate/`."""
    return paths.home() / JOURNAL_ROOT


def new_journal() -> Path:
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S")
    return journals_dir() / f"{stamp}~{time.time_ns():020d}-{secrets.token_hex(4)}"


@dataclass
class Journal:
    directory: Path
    layer: Layer
    steps: list[Step]
    done: set[int]
    complete: bool
    reverted: bool
    reverting: bool
    undone: set[int]
    sequence: int = 0


def _write_plan(the_plan: Plan) -> None:
    journal = the_plan.journal
    sequence = max((entry.sequence for entry in _iter_journals(the_plan.layer)), default=0) + 1
    header = {"layer": str(the_plan.layer.root), "home": the_plan.layer.is_home, "sequence": sequence}
    journal.mkdir(parents=True)
    staged = journal / f".{PLAN_FILE}.partial"
    with open(staged, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(header) + "\n")
        for step in the_plan.steps:
            stream.write(json.dumps(asdict(step)) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(staged, journal / PLAN_FILE)


def read_journal(directory: Path) -> Journal | None:
    try:
        lines = (directory / PLAN_FILE).read_text(encoding="utf-8").splitlines()
        head = json.loads(lines[0])
        layer = Layer(Path(head["layer"]), bool(head["home"]))
        sequence = int(head.get("sequence", 0))
        steps = [Step(**json.loads(line)) for line in lines[1:] if line.strip()]
        marks = _marks(directory)
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        return None
    done = {int(word) for word in marks if word.isdecimal()}
    undone = {int(word[7:]) for word in marks if word.startswith("undone:") and word[7:].isdecimal()}
    return Journal(directory, layer, steps, done, "complete" in marks, "reverted" in marks,
                   "reverting" in marks, undone, sequence)


def _iter_journals(layer: Layer) -> Iterator[Journal]:
    try:
        entries = _sorted_entries(journals_dir())
    except OSError:
        return
    found = (read_journal(Path(entry.path)) for entry in entries)
    yield from sorted((journal for journal in found if journal is not None and journal.layer == layer),
                      key=lambda journal: (journal.sequence, journal.directory.name), reverse=True)


def journals(layer: Layer) -> list[Journal]:
    """The journals of ``layer``'s migrations, newest first."""
    return list(_iter_journals(layer))


def _unfinished(layer: Layer) -> Journal | None:
    for journal in _iter_journals(layer):
        if not journal.reverted and (not journal.complete or journal.reverting):
            return journal
    return None


def startup_pending(layer: Layer) -> msgs.Said | None:
    """The startup warning for an interrupted home migration or revert."""
    journal = _unfinished(layer)
    if journal is None:
        return None
    if journal.reverting:
        indices = _revert_indices(journal)
        if indices:
            steps = _with_prior_identities(journal.steps)
            if reason := _legacy_revert_refusal(steps[indices[0]]):
                return msgs.MIGRATE_STARTUP_RECOVERY.said(layer=layer.root, reason=reason)
        return msgs.MIGRATE_REVERT_PENDING.said(layer=layer.root)
    if reason := _resume_refusal(journal):
        return msgs.MIGRATE_STARTUP_RECOVERY.said(layer=layer.root, reason=reason)
    return msgs.MIGRATE_STARTUP_PENDING.said(layer=layer.root, command="js migrate")


def _marks(journal: Path) -> list[str]:
    try:
        data = (journal / DONE_FILE).read_bytes()
    except FileNotFoundError:
        return []
    return data.rpartition(b"\n")[0].decode("ascii").splitlines()


def _mark(journal: Path, word: str) -> None:
    with open(journal / DONE_FILE, "a+b") as stream:
        # A stopped write may have left an incomplete final record.
        stream.seek(0, os.SEEK_END)
        end = stream.tell()
        if end:
            stream.seek(max(0, end - 64))
            tail = stream.read()
            if not tail.endswith(b"\n"):
                stream.truncate(end - len(tail) + tail.rfind(b"\n") + 1)
        stream.write((word + "\n").encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())


# --- carrying a step out, and undoing it -------------------------------------------------


class StepFailed(OSError):
    """The layer is not as the step expects."""


class Changed(StepFailed):
    """A file or link the step rewrites changed since the plan was made."""


def _apply_edits(data: bytes, edits: list[list]) -> bytes:
    out = bytearray()
    cursor = 0
    for start, end, old, new in sorted(edits, key=lambda edit: edit[0]):
        if data[start:end] != os.fsencode(old):
            raise Changed(msgs.MIGRATE_FAIL_CHANGED.text())
        out += data[cursor:start] + os.fsencode(new)
        cursor = end
    return bytes(out + data[cursor:])


def _stage_bytes(path: Path, data: bytes, mode: int, times: tuple[int, int] | None = None,
                 record: Callable[[Path], None] | None = None) -> None:
    staged = path.with_name(f".{path.name}.migrate-{secrets.token_hex(4)}")
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            if times is not None:
                os.utime(stream.fileno(), ns=times)
            os.fsync(stream.fileno())
        if record is not None:
            record(staged)
        os.replace(staged, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(staged)
        raise


def _kept(journal: Path, index: int, path: Path) -> Path:
    """Where the bytes step ``index`` rewrote in ``path`` are kept."""
    return journal / "before" / f"{index:05d}-{path.name}"


def _keep(journal: Path, index: int, path: Path, data: bytes) -> None:
    kept = _kept(journal, index, path)
    kept.parent.mkdir(parents=True, exist_ok=True)
    if not kept.exists() or kept.read_bytes() != data:
        _stage_bytes(kept, data, 0o600)
    archive._fsync_dir(kept.parent)
    archive._fsync_dir(journal)


def _relink(path: Path, target: str, record: Callable[[Path], None] | None = None) -> None:
    staged = path.with_name(f".{path.name}.migrate-{secrets.token_hex(4)}")
    os.symlink(target, staged)
    try:
        if record is not None:
            record(staged)
        os.replace(staged, path)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def _rename(source: Path, target: Path, *, onto_empty: bool = False) -> None:
    """``source`` to ``target``, which is free, or with ``onto_empty`` may be an
    empty directory."""
    if os.path.lexists(target) and not (onto_empty and _real_dir(target) and _is_empty(target)):
        raise StepFailed(msgs.MIGRATE_FAIL_TAKEN.text(path=target))
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, target)


class InvalidIndex(ValueError):
    """The cache is missing the SQLite header or the sessions path column."""


@contextlib.contextmanager
def _open_index(database: Path) -> Iterator[sqlite3.Connection]:
    # Opening a non-database with SQLite may change its sidecars.
    with database.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\0":
            raise InvalidIndex("session index has no SQLite header")
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=30)) as connection:
        with connection:
            if not any(column[1] == "path" for column in connection.execute("PRAGMA table_info(sessions)")):
                raise InvalidIndex("session index has no sessions.path column")
            yield connection


def _reroot(connection: sqlite3.Connection, before: str, after: str) -> list[tuple[int, str, str]]:
    changed = connection.execute(
        "UPDATE OR IGNORE sessions SET path = ? || substr(path, ?) WHERE substr(path, 1, ?) = ? RETURNING rowid, path",
        (after, len(before) + 1, len(before), before),
    )
    return [(row, before + path[len(after):], path) for row, path in changed]


def _index_changes(journal: Path, index: int) -> Path:
    return journal / f"index-{index:05d}.json"


class _FileHandle(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("kind", ctypes.c_int), ("data", ctypes.c_ubyte * 128)]


_name_to_handle_at = getattr(ctypes.CDLL(None, use_errno=True), "name_to_handle_at", None)
if _name_to_handle_at is not None:
    _name_to_handle_at.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(_FileHandle),
                                   ctypes.POINTER(ctypes.c_int), ctypes.c_int]
    _name_to_handle_at.restype = ctypes.c_int


def _file_handle(path: Path) -> str | None:
    """Ask Linux for the filesystem's opaque identity, including its inode generation."""
    if _name_to_handle_at is None:
        return None
    # AT_HANDLE_FID asks only for identity, without requiring reopen support.
    for flags in (0, 0x200):
        handle = _FileHandle(128)
        mount = ctypes.c_int()
        result = _name_to_handle_at(-100, os.fsencode(path), ctypes.byref(handle), ctypes.byref(mount), flags)
        if result == 0:
            return f"{handle.kind}:{bytes(handle.data[:handle.size]).hex()}"
        error = ctypes.get_errno()
        if error not in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EOVERFLOW, errno.EINVAL, errno.EPERM):
            raise OSError(error, os.strerror(error), path)
    return None


def _content_identity(data: bytes) -> str:
    return "data:" + _sha(data)


def _fallback_identity(path: Path, info: os.stat_result) -> str | None:
    if stat.S_ISREG(info.st_mode):
        with path.open("rb") as stream:
            return "data:" + hashlib.file_digest(stream, "sha256").hexdigest()
    if stat.S_ISLNK(info.st_mode):
        return "link:" + _sha(os.fsencode(os.readlink(path)))
    if not stat.S_ISDIR(info.st_mode):
        return None

    digest = hashlib.sha256()
    for directory, dirs, files in os.walk(path, onerror=_raise_walk_error):
        dirs.sort()
        for name in sorted((*dirs, *files)):
            child = Path(directory) / name
            child_info = child.lstat()
            if child_info.st_dev != info.st_dev:
                raise StepFailed(msgs.MIGRATE_WHY_MOUNT.text())
            data = "" if stat.S_ISDIR(child_info.st_mode) else _fallback_identity(child, child_info)
            entry = [str(child.relative_to(path)), child_info.st_ino, child_info.st_mode, child_info.st_mtime_ns, data]
            digest.update(json.dumps(entry).encode("ascii"))
            digest.update(b"\n")
    digest.update(str(info.st_mtime_ns).encode("ascii"))
    return "tree:" + digest.hexdigest()


def _raise_walk_error(error: OSError) -> None:
    raise error


def _tree_identity(handle: str | None) -> bool:
    return handle is not None and handle.startswith("tree:")


def _identity(path: Path) -> list[int | str | None]:
    info = path.lstat()
    handle = _file_handle(path) or _fallback_identity(path, info)
    return [info.st_dev, info.st_ino, handle]


def _durable_identity(path: Path) -> list[int | str | None]:
    identity = _identity(path)
    if identity[2] is None:
        raise StepFailed(msgs.MIGRATE_HANDLE_UNAVAILABLE.text(path=path))
    return identity


def _replay_index(database: Path, step: Step, index: int, journal: Path, *, undoing: bool) -> None:
    """Replay only rows changed by the original transaction, in either direction."""
    changes = _index_changes(journal, index)
    record = json.loads(changes.read_bytes())
    if len(record["database"]) != 3 or record["database"][2] is None:
        msgs.warn(msgs.MIGRATE_INDEX_IDENTITY, path=database)
        return
    if not record["rows"]:
        return
    identity = _identity(database)
    if identity != record["database"] or not _matches_source(step, identity):
        if undoing:
            return  # js rebuilt this cache after migration.
        raise Changed(msgs.MIGRATE_MOVE_CHANGED.text(path=database))
    _check_index_paths(database, changes)
    _verify_index_sidecars(database, step, journal, index)
    with _open_index(database) as connection:
        rows = ((before, row, after) if undoing else (after, row, before)
                for row, before, after in record["rows"])
        connection.executemany("UPDATE sessions SET path = ? WHERE rowid = ? AND path = ?", rows)


def _index_backup(journal: Path, index: int) -> Path:
    return journal / "invalid-index" / f"{index:05d}"


def _index_files(path: Path) -> Iterator[Path]:
    yield path
    yield from _index_sidecars(path)


def _index_sidecars(path: Path) -> Iterator[Path]:
    for suffix in _SQLITE_SIDES:
        yield path.with_name(path.name + suffix)


def _malformed_index(exc: Exception) -> bool:
    from .session_index import _is_corrupt

    return isinstance(exc, InvalidIndex) or (isinstance(exc, sqlite3.Error) and _is_corrupt(exc))


def _check_index_paths(path: Path, *journal_paths: Path) -> None:
    root = paths.home()
    for member in (*_index_files(path), *journal_paths):
        if not member.is_relative_to(root) or any(
            part.is_symlink() for part in (member, *member.parents) if part.is_relative_to(root)
        ):
            raise StepFailed(msgs.MIGRATE_INDEX_PATH.text(path=member))


def _probe_index(path: Path, before: str, after: str, journal: Path) -> None:
    """Run the index update on a copy so validation cannot checkpoint the original WAL."""
    with tempfile.TemporaryDirectory(dir=journal) as directory:
        copy = Path(directory) / path.name
        for member in _index_files(path):
            # SQLite reconstructs shared memory from the copied WAL.
            if not member.name.endswith("-shm") and member.exists():
                shutil.copyfile(member, copy.with_name(member.name))
        with _open_index(copy) as connection:
            _reroot(connection, before, after)


def _skip_index(step: Step, index: int, journal: Path) -> bool:
    """Leave a legacy cache in place when its identity or prior update is unknown."""
    return (not _index_changes(journal, index).is_file() and not _index_backup(journal, index).is_dir()
            and (not step.index_tracked or step.source_handle is None))


def _warn_index_untracked(step: Step, path: Path) -> None:
    message = (msgs.MIGRATE_INDEX_IDENTITY if step.index_tracked and step.source_handle is None
               else msgs.MIGRATE_INDEX_UNTRACKED)
    msgs.warn(message, path=path)


def _quarantine_members(path: Path, backup: Path) -> list[tuple[Path, Path]] | None:
    """Verify both namespaces before moving any member of the index bundle."""
    manifest = backup / "identity.json"
    if not manifest.is_file():
        if any(backup.iterdir()):
            raise StepFailed(msgs.MIGRATE_INDEX_BACKUP_UNVERIFIED.text(backup=backup, path=path))
        return None

    saved_identities = json.loads(manifest.read_bytes())
    members = []
    for member in _index_files(path):
        saved = backup / member.name
        live_exists, saved_exists = os.path.lexists(member), os.path.lexists(saved)
        if live_exists and saved_exists:
            raise StepFailed(msgs.MIGRATE_FAIL_TAKEN.text(path=member))
        expected = saved_identities.get(member.name)
        if expected is None and not (live_exists or saved_exists):
            continue
        where = saved if saved_exists else member
        if not (live_exists or saved_exists):
            raise StepFailed(msgs.MIGRATE_FAIL_GONE.text(path=where))
        if expected is None or _identity(where) != expected:
            raise Changed(msgs.MIGRATE_MOVE_CHANGED.text(path=where))
        members.append((member, saved))
    return members


def _prepare_quarantine(path: Path, backup: Path) -> None:
    identities = {member.name: _durable_identity(member) for member in _index_files(path) if os.path.lexists(member)}
    backup.mkdir(parents=True, exist_ok=True)
    _stage_bytes(backup / "identity.json", json.dumps(identities).encode("ascii"), 0o600)
    archive._fsync_dir(backup)
    archive._fsync_dir(backup.parent)
    archive._fsync_dir(backup.parent.parent)


def _index_open_record(journal: Path, index: int) -> Path:
    return journal / f"index-open-{index:05d}.json"


def _verify_index_sidecars(path: Path, step: Step, journal: Path, index: int) -> None:
    record = _index_open_record(journal, index)
    opened = json.loads(record.read_bytes()) if record.is_file() else {}
    for member in _index_files(path):
        if member == path:
            continue
        original = opened.get(str(member)) if step.index_sidecars is None else step.index_sidecars.get(member.name)
        if not os.path.lexists(member):
            if original is None or opened.get(str(member)) == original:
                continue
            raise StepFailed(msgs.MIGRATE_FAIL_GONE.text(path=member))
        if original is None or _identity(member) != original:
            raise Changed(msgs.MIGRATE_MOVE_CHANGED.text(path=member))


def _record_live_index_open(path: Path, journal: Path, index: int) -> None:
    """SQLite can checkpoint and remove sidecars even before the row update commits."""
    record = _index_open_record(journal, index)
    if record.is_file():
        return
    sidecars = {str(member): _durable_identity(member)
                for member in _index_files(path) if member != path and os.path.lexists(member)}
    if sidecars:
        _stage_bytes(record, json.dumps(sidecars).encode("ascii"), 0o600)
        archive._fsync_dir(record.parent)


def _recorded_index_sidecars(steps: list[Step], journal: Path) -> dict[str, list[int | str | None]]:
    sidecars = {}
    for index, step in enumerate(steps):
        if step.kind == "index":
            record = _index_open_record(journal, index)
            if record.is_file():
                sidecars.update(json.loads(record.read_bytes()))
    return sidecars


def _consumed_index_sidecar(step: Step, target: Path, sidecars: dict[str, list[int | str | None]]) -> bool:
    identity = sidecars.get(str(target))
    return (step.kind == "move" and step.source_handle is not None and identity is not None
            and _matches_source(step, identity) and not os.path.lexists(step.path) and not os.path.lexists(target))


def _apply_index(path: Path, step: Step, index: int, journal: Path) -> None:
    if _skip_index(step, index, journal):
        _warn_index_untracked(step, path)
        return
    backup = _index_backup(journal, index)
    changes = _index_changes(journal, index)
    _check_index_paths(path, backup, changes)
    if changes.is_file():
        archive._fsync_dir(changes.parent)
        _replay_index(path, step, index, journal, undoing=False)
        return
    members = _quarantine_members(path, backup) if backup.is_dir() else None
    if members is None:
        if step.source_handle is None:
            _warn_index_untracked(step, path)
            return
        _check_move_source(step, path, journal, path)
        _verify_index_sidecars(path, step, journal, index)
        try:
            if step.source_handle.startswith("data:"):
                raise InvalidIndex(msgs.MIGRATE_INDEX_CONTENT_PROOF.text())
            _probe_index(path, step.before, step.target, backup.parent.parent)
        except (InvalidIndex, sqlite3.DatabaseError) as exc:
            if not _malformed_index(exc):
                raise
            _check_index_paths(path, backup, changes)
            _check_move_source(step, path, journal, path)
            _verify_index_sidecars(path, step, journal, index)
            _prepare_quarantine(path, backup)
            members = _quarantine_members(path, backup)
            msgs.warn(msgs.MIGRATE_INDEX_ASIDE, path=path, backup=backup, why=exc)
        else:
            _check_index_paths(path, backup, changes)
            _check_move_source(step, path, journal, path)
            _verify_index_sidecars(path, step, journal, index)
            _record_live_index_open(path, journal, index)
            _verify_index_sidecars(path, step, journal, index)
            with _open_index(path) as connection:
                rows = _reroot(connection, step.before, step.target)
                record = {"database": _durable_identity(path), "rows": rows}
                # A retry sees this before it can observe a committed SQLite update.
                _stage_bytes(changes, json.dumps(record).encode("ascii"), 0o600)
                archive._fsync_dir(changes.parent)
            return
    for member, saved in members or ():
        if os.path.lexists(member):
            _rename(member, saved)


def _undo_index(path: Path, step: Step, index: int, journal: Path, *, applied: bool) -> None:
    backup = _index_backup(journal, index)
    changes = _index_changes(journal, index)
    if changes.is_file():
        _check_index_paths(path, changes)
        if path.is_file():
            _replay_index(path, step, index, journal, undoing=True)
    elif backup.is_dir():
        _check_index_paths(path, backup)
        members = _quarantine_members(path, backup)
        if members is None:
            if not step.source_handle:
                _warn_index_untracked(step, path)
            return
        # Publish the restored database after its sidecars are back.
        for member, saved in reversed(members):
            if os.path.lexists(saved):
                _rename(saved, member)
    elif applied or not step.index_tracked or step.source_handle is None:
        _warn_index_untracked(step, path)


def _replacement_record(step: Step, journal: Path, target: Path) -> Path:
    return journal / f"inode-{step.source_device}-{step.source_inode}-{_sha(os.fsencode(target))}.json"


def _matches_source(step: Step, identity: list[int | str | None]) -> bool:
    device, inode, handle = identity
    return ((step.source_inode is None or inode == step.source_inode)
            and (step.source_device is None or device == step.source_device)
            and (step.source_handle is None or handle == step.source_handle))


def _check_move_source(step: Step, path: Path, journal: Path, target: Path) -> None:
    if step.source_inode is None:
        return
    if step.source_handle is None:
        raise StepFailed(msgs.MIGRATE_MOVE_UNTRACKED.text(source=step.path, target=target))
    if _tree_identity(step.source_handle) and _trusted_fallback_trees.get():
        info = path.lstat()
        identity = [info.st_dev, info.st_ino, step.source_handle] if stat.S_ISDIR(info.st_mode) else _identity(path)
    else:
        identity = _identity(path)
    if _matches_source(step, identity):
        return
    record = _replacement_record(step, journal, target)
    if record.is_file() and identity in json.loads(record.read_bytes()):
        return
    if _tree_identity(step.source_handle):
        raise Changed(msgs.MIGRATE_FALLBACK_REVERT.text(path=path, source=step.path))
    raise Changed(msgs.MIGRATE_MOVE_CHANGED.text(path=path))


def _record_replacement(step: Step, path: Path, journal: Path) -> Callable[[Path], None]:
    """Publish both inode identities before replacing a moved entry."""
    record = _replacement_record(step, journal, path)

    def save(staged: Path) -> None:
        _check_move_source(step, path, journal, path)
        data = json.dumps([_durable_identity(path), _durable_identity(staged)]).encode("ascii")
        _stage_bytes(record, data, 0o600)
        archive._fsync_dir(record.parent)

    return save


def _partial_rewrite(journal: Path, index: int) -> Path:
    return journal / f"partial-rewrite-{index:05d}.json"


def _rewrite_stamp(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _partial_times(info: os.stat_result, index: int, journal: Path, current: bytes) -> tuple[int, int] | None:
    checkpoint = _partial_rewrite(journal, index)
    try:
        stamp, digest, times = json.loads(checkpoint.read_bytes())
    except (FileNotFoundError, ValueError, TypeError):
        return None
    if (stat.S_ISREG(info.st_mode) and stamp == _rewrite_stamp(info) and digest == _sha(current)
            and isinstance(times, list) and len(times) == 2 and all(isinstance(time, int) for time in times)):
        return times[0], times[1]
    return None


def _rewrite_linked(step: Step, path: Path, index: int, journal: Path, info: os.stat_result,
                    current: bytes, data: bytes, times: tuple[int, int]) -> None:
    """Rewrite an inode shared by hard links and record an observed short write."""
    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW), "r+b", buffering=0) as stream:
        fd = stream.fileno()
        if stream.read() != current or _rewrite_stamp(os.fstat(fd)) != _rewrite_stamp(info):
            raise Changed(msgs.MIGRATE_FAIL_CHANGED.text())
        if current == data:
            os.utime(fd, ns=times)
            os.fsync(fd)
            return
        if step.source_handle and step.source_handle.startswith("data:"):
            identities = [[info.st_dev, info.st_ino, "data:" + digest] for digest in (step.before, step.after)]
            _stage_bytes(_replacement_record(step, journal, path), json.dumps(identities).encode("ascii"), 0o600)
            archive._fsync_dir(journal)
        stream.seek(0)
        written = 0
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
            stream.truncate()
            os.utime(fd, ns=times)
            os.fsync(fd)
        except OSError:
            if written:
                observed = _rewrite_stamp(os.fstat(fd))
                stream.seek(0)
                partial = stream.read()
                if partial == data[:written] + current[written:] and observed == _rewrite_stamp(path.lstat()):
                    os.fsync(fd)
                    receipt = json.dumps([observed, _sha(partial), times]).encode("ascii")
                    _stage_bytes(_partial_rewrite(journal, index), receipt, 0o600)
                    archive._fsync_dir(journal)
            raise


def _rewrite_bytes(step: Step, path: Path, index: int, journal: Path, info: os.stat_result,
                   current: bytes, data: bytes, times: tuple[int, int] | None) -> None:
    times = times or (info.st_atime_ns, info.st_mtime_ns)
    if info.st_nlink > 1:
        _rewrite_linked(step, path, index, journal, info, current, data, times)
    else:
        record = _record_replacement(step, path, journal) if step.source_inode is not None else None
        _stage_bytes(path, data, info.st_mode & 0o7777, times, record)


def _rewrite_original(step: Step, kept: Path) -> bytes:
    original = kept.read_bytes()
    if _sha(original) != step.before:
        raise Changed(msgs.MIGRATE_FAIL_CHANGED.text())
    return original


def _rewrite_state(step: Step, path: Path, index: int, journal: Path
                   ) -> tuple[os.stat_result, bytes, str, tuple[int, int] | None]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise Changed(msgs.MIGRATE_FAIL_CHANGED.text())
    data = path.read_bytes()
    digest = _sha(data)
    times = _partial_times(info, index, journal, data)
    if times is None:
        _check_move_source(step, path, journal, path)
    return info, data, digest, times


def apply(step: Step, index: int, journal: Path) -> None:
    """Carry out ``step``; nothing when what it does is done already."""
    path = Path(step.path)
    kind = step.kind
    if kind in ("move", "aside"):
        target = Path(step.target)
        if kind == "aside" and step.source_handle is None:
            raise StepFailed(msgs.MIGRATE_ASIDE_UNTRACKED.text(path=path))
        if os.path.lexists(path):
            if kind == "move" and step.source_handle is None:
                raise StepFailed(msgs.MIGRATE_PLAN_UNTRACKED.text(source=path, target=target))
            _check_move_source(step, path, journal, target)
            _rename(path, target, onto_empty=step.before == "empty")
        elif os.path.lexists(target):
            if kind == "move" and step.source_inode is None:
                raise StepFailed(msgs.MIGRATE_MOVE_UNTRACKED.text(source=path, target=target))
            _check_move_source(step, target, journal, target)
        else:
            raise StepFailed(msgs.MIGRATE_FAIL_GONE.text(path=path))
    elif kind == "mkdir":
        if not os.path.lexists(path):
            path.mkdir()
        elif not _real_dir(path):
            raise StepFailed(msgs.MIGRATE_FAIL_TAKEN.text(path=path))
    elif kind == "rmdir":
        if os.path.lexists(path):
            if not _real_dir(path) or not _is_empty(path):
                # Something came into it since the plan; the next plan places that.
                raise Changed(msgs.MIGRATE_FAIL_NOT_EMPTY.text(path=path))
            path.rmdir()
    elif kind == "link":
        if not os.path.lexists(path):
            path.symlink_to(step.target, target_is_directory=True)
        elif not (path.is_symlink() and os.readlink(path) == step.target):
            raise StepFailed(msgs.MIGRATE_FAIL_TAKEN.text(path=path))
    elif kind == "relink":
        _check_move_source(step, path, journal, path)
        current = os.readlink(path)
        if current == step.before:
            record = _record_replacement(step, path, journal) if step.source_inode is not None else None
            _relink(path, step.target, record)
        elif current != step.target:
            raise Changed(msgs.MIGRATE_FAIL_CHANGED.text())
    elif kind == "rewrite":
        info, data, digest, times = _rewrite_state(step, path, index, journal)
        if digest == step.after:
            if times is not None:
                _rewrite_bytes(step, path, index, journal, info, data, data, times)
            return
        kept = _kept(journal, index, path)
        if times is not None:
            original = _rewrite_original(step, kept)
        elif digest == step.before:
            _keep(journal, index, path, data)
            original = data
        else:
            if kept.exists():
                raise Changed(msgs.MIGRATE_REWRITE_UNRESOLVED.text(backup=kept))
            raise Changed(msgs.MIGRATE_FAIL_CHANGED.text())
        replacement = _apply_edits(original, step.edits)
        if _sha(replacement) != step.after:
            raise Changed(msgs.MIGRATE_FAIL_CHANGED.text())
        _rewrite_bytes(step, path, index, journal, info, data, replacement, times)
    elif kind == "index":
        _apply_index(path, step, index, journal)
    else:
        raise StepFailed(msgs.MIGRATE_FAIL_KIND.text(kind=kind))


def undo(step: Step, index: int, journal: Path, *, applied: bool) -> str | None:
    """Undo ``step`` where the layer shows it done; why it is left, when it is."""
    path = Path(step.path)
    kind = step.kind
    if kind in ("move", "aside"):
        target = Path(step.target)
        source_exists, target_exists = os.path.lexists(path), os.path.lexists(target)
        restore_empty = step.before == "empty"
        if source_exists and target_exists:
            if restore_empty and _real_dir(target) and _is_empty(target):
                if step.source_handle is not None and not _tree_identity(step.source_handle):
                    _check_move_source(step, path, journal, target)
                return None
            return msgs.MIGRATE_FAIL_TAKEN.text(path=path)
        if target_exists:
            if step.source_inode is None:
                return msgs.MIGRATE_MOVE_UNTRACKED.text(source=path, target=target)
            _check_move_source(step, target, journal, target)
            _rename(target, path)
        elif not source_exists:
            if applied or step.source_inode is not None:
                return msgs.MIGRATE_FAIL_GONE.text(path=path)
            return None
        elif step.source_handle is not None and not _tree_identity(step.source_handle):
            _check_move_source(step, path, journal, target)
        if restore_empty:
            target.mkdir()
    elif kind == "mkdir":
        if _real_dir(path) and _is_empty(path):
            path.rmdir()
    elif kind == "rmdir":
        if not os.path.lexists(path):
            path.mkdir(parents=True)
        elif applied and not _real_dir(path):
            return msgs.MIGRATE_FAIL_TAKEN.text(path=path)
    elif kind == "link":
        if path.is_symlink() and os.readlink(path) == step.target:
            path.unlink()
        elif applied and os.path.lexists(path):
            return msgs.MIGRATE_FAIL_CHANGED.text()
    elif kind == "relink":
        _check_move_source(step, path, journal, path)
        if path.is_symlink() and os.readlink(path) == step.target:
            record = _record_replacement(step, path, journal) if step.source_inode is not None else None
            _relink(path, step.before, record)
        elif applied and not (path.is_symlink() and os.readlink(path) == step.before):
            return msgs.MIGRATE_FAIL_CHANGED.text()
    elif kind == "rewrite":
        info, data, digest, times = _rewrite_state(step, path, index, journal)
        if digest == step.before:
            if times is not None:
                _rewrite_bytes(step, path, index, journal, info, data, data, times)
            return None
        kept = _kept(journal, index, path)
        if digest != step.after and times is None:
            if kept.exists():
                return msgs.MIGRATE_REWRITE_UNRESOLVED.text(backup=kept)
            return msgs.MIGRATE_FAIL_CHANGED.text() if applied else None
        original = _rewrite_original(step, kept)
        _rewrite_bytes(step, path, index, journal, info, data, original, times)
    elif kind == "index":
        _undo_index(path, step, index, journal, applied=applied)
    return None


# --- in use ------------------------------------------------------------------------------


def _ancestors() -> set[int]:
    """This process and every process above it."""
    found = {os.getpid()}
    pid = os.getppid()
    while pid > 1 and pid not in found:
        found.add(pid)
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as stream:
                pid = int(stream.read().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return found


def working_in(directory: Path) -> list[int]:
    """The other processes, this one's ancestors aside, whose working directory
    is at or below ``directory``."""
    root = os.path.realpath(directory)
    prefix = root.rstrip("/") + "/"
    mine = _ancestors()
    found = []
    with contextlib.suppress(OSError):
        for name in os.listdir("/proc"):
            if not name.isdigit() or int(name) in mine:
                continue
            with contextlib.suppress(OSError):
                cwd = os.readlink(f"/proc/{name}/cwd").removesuffix(" (deleted)")
                if cwd == root or cwd.startswith(prefix):
                    found.append(int(name))
    return sorted(found)


def in_use(layer: Layer) -> str | None:
    """What keeps ``layer`` from being migrated now, or None."""
    if layer.is_home:
        reason = init_home.in_use(layer.root)
        if reason is not None:
            return reason
    else:
        others = oslock.processes_in(layer.root)
        if others:
            return msgs.INIT_HOME_OPEN_BY.text(pids=", ".join(str(pid) for pid in others))
    working = working_in(layer.root)
    return msgs.MIGRATE_WORKING_IN.text(pids=", ".join(str(pid) for pid in working)) if working else None


@contextlib.contextmanager
def held(layer: Layer) -> Iterator[None]:
    """Hold the layer against another migration and the home's session
    directories against new chats."""
    fds = [oslock.take(layer.root, oslock.EXCLUSIVE, wait=False)]
    try:
        if layer.is_home:
            oslock.release_home(layer.root)
            for target in (layer.root / "sessions", oslock.home_lock_target(layer.root)):
                if _real_dir(target):
                    fds.append(oslock.take(target, oslock.EXCLUSIVE, wait=False))
        yield
    finally:
        for fd in fds:
            os.close(fd)


# --- the report --------------------------------------------------------------------------


def describe(layer: Layer, step: Step) -> list[tuple[msgs.Message, dict[str, Any]]]:
    """The lines a step is shown as: each an entry and its fields."""
    path = _shown(layer, step.path)
    kind = step.kind
    if kind == "move":
        entry = msgs.MIGRATE_STEP_MOVE_EMPTY if step.before == "empty" else msgs.MIGRATE_STEP_MOVE
        return [(entry, {"path": path, "target": _shown(layer, step.target)})]
    if kind == "aside":
        return [(msgs.MIGRATE_STEP_ASIDE, {"path": path, "target": _shown(layer, step.target)})]
    if kind == "mkdir":
        return [(msgs.MIGRATE_STEP_MKDIR, {"path": path})]
    if kind == "rmdir":
        return [(msgs.MIGRATE_STEP_RMDIR, {"path": path})]
    if kind == "link":
        return [(msgs.MIGRATE_STEP_LINK, {"path": path, "target": step.target})]
    if kind == "relink":
        return [(msgs.MIGRATE_STEP_RELINK, {"path": path, "before": step.before, "target": step.target})]
    if kind == "rewrite":
        return [(msgs.MIGRATE_STEP_REWRITE, {"path": path}),
                *((msgs.MIGRATE_STEP_EDIT, {"line": line, "old": old, "new": new})
                  for line, (_start, _end, old, new) in zip(step.lines, step.edits))]
    if kind == "index":
        return [(msgs.MIGRATE_STEP_INDEX, {"path": path, "before": step.before, "target": step.target})]
    return [(msgs.MIGRATE_STEP_UNKNOWN, {"kind": kind, "path": path})]


def _show(layer: Layer, step: Step, *, undoing: bool = False) -> None:
    for entry, fields in describe(layer, step):
        if undoing:
            msgs.say(msgs.MIGRATE_UNDO, line=entry.words(**fields))
        else:
            msgs.say(entry, **fields)


@dataclass
class Tally:
    moves: int = 0
    asides: int = 0
    rewrites: int = 0
    relinks: int = 0
    others: int = 0

    def add(self, step: Step) -> None:
        if step.kind == "move":
            self.moves += 1
        elif step.kind == "aside":
            self.asides += 1
        elif step.kind in ("rewrite", "index"):
            self.rewrites += 1
        elif step.kind == "relink":
            self.relinks += 1
        else:
            self.others += 1

    def fields(self) -> dict[str, int]:
        return asdict(self)


def _say_left(layer: Layer, the_plan: Plan) -> None:
    for path, why in the_plan.left:
        msgs.say(msgs.MIGRATE_LEFT, path=_shown(layer, path), why=why)
    for path, why in the_plan.blocked:
        msgs.say(msgs.MIGRATE_BLOCKED, path=_shown(layer, path), why=why)


def _relocate_placements(placements: dict[int, Path], source: Path, target: Path) -> None:
    for index, path in placements.items():
        if path.is_relative_to(source):
            placements[index] = target / path.relative_to(source)


def _resume_placements(steps: list[Step], journal: Path, done: set[int]) -> dict[int, Path]:
    """Follow recorded moves through later steps and the possibly replayed next step."""
    placements: dict[int, Path] = {}
    for index, step in enumerate(steps):
        marked = index in done
        path = Path(step.path)
        if step.kind in ("move", "aside"):
            target = Path(step.target)
            if marked or (not os.path.lexists(path) and os.path.lexists(target)):
                _relocate_placements(placements, path, target)
                if marked:
                    placements[index] = target
        elif step.kind == "rmdir" and (marked or not os.path.lexists(path)):
            placements = {i: placed for i, placed in placements.items() if placed != path}
        elif step.kind == "index":
            for member in _index_files(path):
                saved = _index_backup(journal, index) / member.name
                if os.path.lexists(saved):
                    _relocate_placements(placements, member, saved)
        if not marked:
            break
    return placements


def _verify_resume(steps: list[Step], journal: Path, done: set[int]) -> None:
    sidecars = _recorded_index_sidecars(steps, journal)
    next_index = max(done, default=-1) + 1
    for index, placed in _resume_placements(steps, journal, done).items():
        move = steps[index]
        if not os.path.lexists(placed):
            if _consumed_index_sidecar(move, placed, sidecars):
                continue
            raise StepFailed(msgs.MIGRATE_FAIL_GONE.text(path=placed))
        if move.source_handle is not None:
            if (move.source_handle.startswith("data:") and next_index < len(steps)
                    and steps[next_index].kind == "rewrite" and steps[next_index].path == str(placed)):
                info = placed.lstat()
                if ((info.st_dev, info.st_ino) == (move.source_device, move.source_inode)
                        and stat.S_ISREG(info.st_mode) and _partial_times(info, next_index, journal, placed.read_bytes())):
                    continue
            _check_move_source(move, placed, journal, Path(move.target))
        elif move.kind == "aside":
            raise StepFailed(msgs.MIGRATE_ASIDE_UNTRACKED.text(path=placed))
        else:
            raise StepFailed(msgs.MIGRATE_RESUME_UNTRACKED.text(path=placed))


def _with_prior_identities(steps: list[Step]) -> list[Step]:
    """Recover an older step's identity from an exact earlier move of the same entry."""
    resolved: list[Step] = []
    for step in steps:
        if step.source_handle is None and step.kind in ("aside", "index"):
            path = Path(step.path)
            for earlier in reversed(resolved):
                if earlier.kind in ("move", "aside"):
                    source, target = Path(earlier.path), Path(earlier.target)
                    if path == target:
                        if earlier.source_handle is not None and _matches_source(
                            step, [earlier.source_device, earlier.source_inode, earlier.source_handle]
                        ):
                            step = replace(step, source_inode=earlier.source_inode, source_device=earlier.source_device,
                                           source_handle=earlier.source_handle)
                        break
                    if path.is_relative_to(target):
                        path = source / path.relative_to(target)
                    elif path.is_relative_to(source):
                        break
                elif earlier.kind in ("link", "mkdir", "rmdir") and path.is_relative_to(earlier.path):
                    break
        resolved.append(step)
    return resolved


_trusted_fallback_trees = ContextVar("migration_verified_tree_snapshot", default=False)
_FALLBACK_STARTED = "snapshot-started"
_FALLBACK_SEAL = "directories.json"


@contextlib.contextmanager
def _tree_checks_after_snapshot(verified: bool) -> Iterator[None]:
    token = _trusted_fallback_trees.set(verified)
    try:
        yield
    finally:
        _trusted_fallback_trees.reset(token)


def _verify_directory_seal(journal: Path) -> None:
    seal = json.loads((journal / _FALLBACK_SEAL).read_bytes())
    for written, identity in seal:
        path = Path(written)
        if not os.path.lexists(path) or _identity(path) != identity:
            raise StepFailed(msgs.MIGRATE_FALLBACK_SEAL_CHANGED.text(path=path))


def _write_directory_seal(steps: list[Step], journal: Path) -> None:
    directories = []
    for index, placed in _resume_placements(steps, journal, set(range(len(steps)))).items():
        step = steps[index]
        if _tree_identity(step.source_handle):
            _check_move_source(step, placed, journal, Path(step.target))
            directories.append([str(placed), _identity(placed)])
    _stage_bytes(journal / _FALLBACK_SEAL, json.dumps(directories).encode("ascii"), 0o600)
    archive._fsync_dir(journal)


def _check_resume(steps: list[Step], journal: Path, done: set[int]) -> bool:
    """Verify what an apply can resume. True when only the completion mark remains."""
    fallback = [step for step in steps if step.source_origin]
    if fallback:
        if done or _FALLBACK_STARTED in _marks(journal):
            if len(done) == len(steps) and (journal / _FALLBACK_SEAL).is_file():
                _verify_directory_seal(journal)
                return True
            raise StepFailed(msgs.MIGRATE_FALLBACK_INTERRUPTED.text())
        for step in fallback:
            origin = Path(step.source_origin)
            if not _matches_source(step, _identity(origin)):
                raise Changed(msgs.MIGRATE_MOVE_CHANGED.text(path=origin))
    elif done:
        _verify_resume(steps, journal, done)
    return False


def _resume_refusal(journal: Journal) -> str | None:
    steps = _with_prior_identities(journal.steps)
    try:
        if _check_resume(steps, journal.directory, journal.done):
            return None
    except (OSError, ValueError) as exc:
        return str(exc)
    for index, step in enumerate(steps):
        if index not in journal.done and step.source_handle is None:
            if step.kind == "move":
                return msgs.MIGRATE_PLAN_UNTRACKED.text(source=step.path, target=step.target)
            if step.kind == "aside":
                return msgs.MIGRATE_ASIDE_UNTRACKED.text(path=step.path)
    return None


def _carry_out(layer: Layer, steps: list[Step], journal: Path, done: set[int]) -> bool:
    """Each of ``steps`` not in ``done``, shown as it is done, and the journal
    marked complete at the end. A failed step leaves the journal open for retry."""
    steps = _with_prior_identities(steps)
    fallback = any(step.source_origin for step in steps)
    try:
        if _check_resume(steps, journal, done):
            _mark(journal, "complete")
            return True
        if fallback:
            _mark(journal, _FALLBACK_STARTED)
        with _tree_checks_after_snapshot(fallback):
            for index, step in enumerate(steps):
                if index not in done:
                    _show(layer, step)
                    apply(step, index, journal)
                    _mark(journal, str(index))
            if fallback:
                _write_directory_seal(steps, journal)
        _mark(journal, "complete")
    except (OSError, sqlite3.Error) as exc:
        msgs.warn(msgs.MIGRATE_STEP_FAILED, error=exc, journal=journal)
        return False
    return True


# --- what names the layout before outside the home ------------------------------


@dataclass(frozen=True)
class Reference:
    """An old-layout path of the home written in a file outside it: where, the
    path as written, and what it names now ("" when the table names none)."""

    path: Path
    line: int
    old: str
    new: str


# How a path under the home is written in a script or an instruction file,
# besides its absolute path, when the home is ~/.js.
_HOME_FORMS = (r"~/\.js", r"\$HOME/\.js", r"\$\{HOME\}/\.js")


def _reference_pattern(layer: Layer) -> re.Pattern[str]:
    """An old-layout path under ``layer`` as a file outside it writes it: the
    home as written, then a top-level name of the layout before that no link
    reaches now (`Rule.named`), then the rest of the path."""
    root = layer.root
    forms = {re.escape(str(root)), re.escape(os.path.realpath(root))}
    if os.path.realpath(root) == os.path.realpath(paths.user_home() / ".js"):
        forms.update(_HOME_FORMS)
    tops = sorted({rule.old[0] for rule in layer.rules if rule.named}, key=len, reverse=True)
    return re.compile(rf"(?P<base>{'|'.join(sorted(forms, key=len, reverse=True))})/"
                      rf"(?P<rel>(?:{'|'.join(map(re.escape, tops))})(?:/[\w.@%+-]+)*)(?![\w-]|\.\w)")


def _outside_files(layer: Layer, settings: dict | None) -> list[Path]:
    """The files outside ``layer`` that name its paths as others use them:
    each file in a MIGRATE_SCRIPT_DIRS directory and each MIGRATE_INSTRUCTION_FILES
    file there is, the ones that resolve into the layer left out."""
    from . import settings as _settings

    found: list[Path] = []
    for directory in _settings.knob(settings, "MIGRATE_SCRIPT_DIRS") or []:
        try:
            entries = _sorted_entries(Path(directory).expanduser())
        except OSError:
            continue
        found += [Path(entry.path) for entry in entries if entry.is_file()]
    found += [path for path in (Path(name).expanduser() for name in _settings.knob(
        settings, "MIGRATE_INSTRUCTION_FILES") or []) if path.is_file()]
    root = os.path.realpath(layer.root)
    return [path for path in dict.fromkeys(found) if not Path(os.path.realpath(path)).is_relative_to(root)]


def outside_references(layer: Layer, settings: dict | None = None) -> list[Reference]:
    """The old-layout paths of the home ``layer`` that scripts and instruction
    files outside it name (`_outside_files`), each with its file and line.
    `js migrate` changes none of them. Binary files are passed over."""
    if not layer.is_home:
        return []
    pattern = _reference_pattern(layer)
    found: list[Reference] = []
    for path in _outside_files(layer, settings):
        try:
            if path.stat().st_size > TEXT_MAX:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            for match in pattern.finditer(line):
                rel = match.group("rel").rstrip(".")
                mapped = map_rel(layer, tuple(rel.split("/")), named=True)
                new = f"{match.group('base')}/{'/'.join(mapped)}" if mapped is not None else ""
                found.append(Reference(path, number, f"{match.group('base')}/{rel}", new))
    return found


def _run_settings() -> dict | None:
    """The settings a run here loads; None, for the stock values, when they
    cannot be read."""
    from . import config

    try:
        return config.run_settings()
    except (ValueError, OSError):
        return None


def say_outside(layer: Layer) -> None:
    """The references `outside_references` finds, for the end of a dry run."""
    if not layer.is_home:
        return
    references = outside_references(layer, _run_settings())
    if not references:
        msgs.say(msgs.MIGRATE_OUTSIDE_NONE, layer=layer.root)
        return
    msgs.say(msgs.MIGRATE_OUTSIDE_HEAD, layer=layer.root, count=len(references))
    for reference in references:
        if reference.new:
            msgs.say(msgs.MIGRATE_OUTSIDE_REFERENCE, path=reference.path, line=reference.line, old=reference.old,
                     new=reference.new)
        else:
            msgs.say(msgs.MIGRATE_OUTSIDE_REFERENCE_UNMAPPED, path=reference.path, line=reference.line,
                     old=reference.old)


def run(layer: Layer, *, dry_run: bool = False) -> int:
    """`js migrate [--dry-run]` of ``layer``."""
    if dry_run:
        unfinished = _unfinished(layer)
        if unfinished is not None and unfinished.reverting:
            msgs.say(msgs.MIGRATE_REVERT_PENDING, layer=layer.root)
            say_outside(layer)
            return 0
        if unfinished is None and not needed(layer):
            msgs.say(msgs.MIGRATE_CURRENT, layer=layer.root)
            say_outside(layer)
            return 0
        return _dry_run(layer, unfinished)
    tally = Tally()
    try:
        with held(layer):
            unfinished = _unfinished(layer)
            if unfinished is not None and unfinished.reverting:
                msgs.warn(msgs.MIGRATE_REVERT_PENDING, layer=layer.root)
                return 1
            if unfinished is None and not needed(layer):
                msgs.say(msgs.MIGRATE_CURRENT, layer=layer.root)
                return 0
            reason = in_use(layer)
            if reason is not None:
                msgs.warn(msgs.MIGRATE_IN_USE, layer=layer.root, reason=reason)
                return 1
            journal = None
            if unfinished is not None:
                msgs.say(msgs.MIGRATE_RESUMING, journal=unfinished.directory)
                if not _carry_out(layer, unfinished.steps, unfinished.directory, unfinished.done):
                    return 1
                journal = unfinished.directory
                for index, step in enumerate(unfinished.steps):
                    if index not in unfinished.done:
                        tally.add(step)
            if journal is None or needed(layer):
                the_plan = plan(layer)
                if the_plan.blocked:
                    _say_left(layer, the_plan)
                    msgs.warn(msgs.MIGRATE_REFUSED_BLOCKED, layer=layer.root, count=len(the_plan.blocked))
                    return 1
                _write_plan(the_plan)
                msgs.say(msgs.MIGRATE_HEAD, layer=layer.root, journal=the_plan.journal)
                done = _carry_out(layer, the_plan.steps, the_plan.journal, set())
                _say_left(layer, the_plan)
                if not done:
                    return 1
                journal = the_plan.journal
                for step in the_plan.steps:
                    tally.add(step)
    except oslock.Busy:
        msgs.warn(msgs.MIGRATE_IN_USE, layer=layer.root, reason=msgs.INIT_HOME_HELD.text())
        return 1
    except OSError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 1
    msgs.say(msgs.MIGRATE_DONE, layer=layer.root, journal=journal, **tally.fields())
    if needed(layer):
        msgs.warn(msgs.MIGRATE_AGAIN, layer=layer.root)
        return 1
    return 0


def _covers(remaining: list[Step]):
    """Whether a step of a new plan is one of ``remaining`` steps of a journal
    (the same kind on the same path), or lies under a path one of them moves
    or sets aside whole."""
    same = {(step.kind, step.path) for step in remaining}
    moved = [Path(step.path) for step in remaining if step.kind in ("move", "aside")]

    def covered(step: Step) -> bool:
        path = Path(step.path)
        return (step.kind, step.path) in same or any(path.is_relative_to(top) for top in moved)

    return covered


def _dry_run(layer: Layer, unfinished: Journal | None) -> int:
    """What `run` would do: the steps an unfinished journal has left, then
    those of a plan of the layer as it stands that they do not cover."""
    msgs.say(msgs.MIGRATE_DRY_HEAD, layer=layer.root)
    tally = Tally()
    remaining: list[Step] = []
    if unfinished is not None:
        if reason := _resume_refusal(unfinished):
            msgs.say(msgs.MIGRATE_WOULD_REFUSE, reason=reason)
            say_outside(layer)
            return 0
        remaining = [step for index, step in enumerate(unfinished.steps) if index not in unfinished.done]
        msgs.say(msgs.MIGRATE_WOULD_RESUME, journal=unfinished.directory, count=len(remaining))
        for step in remaining:
            tally.add(step)
            _show(layer, step)
    the_plan = plan(layer)
    covered = _covers(remaining)
    for step in the_plan.steps:
        if covered(step):
            continue
        tally.add(step)
        _show(layer, step)
    _say_left(layer, the_plan)
    msgs.say(msgs.MIGRATE_DRY_SUMMARY, left=len(the_plan.left), blocked=len(the_plan.blocked), **tally.fields())
    try:
        with held(layer):
            reason = in_use(layer)
    except oslock.Busy:
        reason = msgs.INIT_HOME_HELD.text()
    if the_plan.blocked:
        reason = msgs.MIGRATE_REFUSED_BLOCKED.text(layer=layer.root, count=len(the_plan.blocked))
    if reason is not None:
        msgs.say(msgs.MIGRATE_WOULD_REFUSE, reason=reason)
    say_outside(layer)
    return 0


def _revert_indices(journal: Journal) -> list[int]:
    # The step after the last one done may have been under way.
    reached = min(max(journal.done, default=-1) + 1, len(journal.steps) - 1)
    return [index for index in range(reached, -1, -1) if index not in journal.undone]


def _legacy_revert_refusal(step: Step) -> str | None:
    if step.kind in ("move", "aside") and step.source_handle is None:
        source, target = Path(step.path), Path(step.target)
        if os.path.lexists(target) and not os.path.lexists(source):
            return msgs.MIGRATE_MOVE_UNTRACKED.text(source=source, target=target)
    return None


def _show_revert(layer: Layer, journal: Journal, steps: list[Step], indices: list[int]) -> None:
    msgs.say(msgs.MIGRATE_REVERT_DRY_HEAD, layer=layer.root, journal=journal.directory)
    for index in indices:
        step = steps[index]
        _show(layer, step, undoing=True)
        if reason := _legacy_revert_refusal(step):
            msgs.say(msgs.MIGRATE_WOULD_REFUSE, reason=reason)
            return


def revert(layer: Layer, *, dry_run: bool = False) -> int:
    """`js migrate --revert`: undo the steps of ``layer``'s newest migration not
    reverted yet, last first."""
    try:
        with held(layer):
            journal = _unfinished(layer) or next(
                (journal for journal in _iter_journals(layer) if not journal.reverted), None)
            if journal is None:
                msgs.say(msgs.MIGRATE_NOTHING_TO_REVERT, layer=layer.root)
                return 0
            indices = _revert_indices(journal)
            steps = _with_prior_identities(journal.steps)
            if dry_run:
                _show_revert(layer, journal, steps, indices)
                return 0
            reason = in_use(layer)
            if reason is not None:
                msgs.warn(msgs.MIGRATE_IN_USE, layer=layer.root, reason=reason)
                return 1
            verified = False
            if not journal.reverting and journal.complete and (journal.directory / _FALLBACK_SEAL).is_file():
                _verify_directory_seal(journal.directory)
                verified = True
            with _tree_checks_after_snapshot(verified):
                if not journal.reverting:
                    _mark(journal.directory, "reverting")
                sidecars = _recorded_index_sidecars(steps, journal.directory)
                for index in indices:
                    step = steps[index]
                    _show(layer, step, undoing=True)
                    try:
                        why = None
                        if not _consumed_index_sidecar(step, Path(step.target), sidecars):
                            why = undo(step, index, journal.directory, applied=index in journal.done)
                    except (OSError, sqlite3.Error, InvalidIndex) as exc:
                        why = str(exc)
                    if why is not None:
                        msgs.warn(msgs.MIGRATE_UNDO_LEFT, path=_shown(layer, step.path), why=why)
                        msgs.warn(msgs.MIGRATE_REVERT_PENDING, layer=layer.root)
                        return 1
                    _mark(journal.directory, f"undone:{index}")
                _mark(journal.directory, "reverted")
    except oslock.Busy:
        msgs.warn(msgs.MIGRATE_IN_USE, layer=layer.root, reason=msgs.INIT_HOME_HELD.text())
        return 1
    except OSError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 1
    msgs.say(msgs.MIGRATE_REVERTED, layer=layer.root, journal=journal.directory, left=0)
    return 0
