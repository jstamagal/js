"""Every location js keeps outside a project, and nothing else.

One home: `--home DIR`, else `$JS_HOME`, else `~/.js/`. Startup resolves it
once to an absolute directory. Project `.js/` directories (laid out as below)
stay with their project: each one from the project root (`project_root`)
down to the working directory is a layer over the home, the nearest winning.
Outside a git repository each `.js/` from the working directory up to, not
including, `$HOME` is one (`project_chain`). A `.isolate` marker is a border: no
layer above it is read, the home included (`isolation`).

The home is laid out like a Unix filesystem:

    ~/.js/
      settings.json        the operator's settings; /save writes session changes
      jsrc                 commands js runs as it starts: on, alias, exec, ...
      JS.md  tools.yaml    read, never created
      bin/                 tools agents saved (`js.toolkit.toolbox`)
      etc/                 configuration:
        agents/              agent definitions
        commands/            slash commands: each NAME.md is /NAME
        auth/                logins.toml and .env
        themes/  keybindings
        custom/              the stock agents' add-in files
        ...                  a file here replaces the stock file of the same
                             relative path under `defaults/` (help/, fset, ...)
      lib/
        skills/              skills
      var/                 everything js writes:
        sessions/            every chat, filed by its project (`project_namespace`),
                             and history.jsonl, the prompt history
        log/                 logs that belong to no chat
        cache/               what js can rebuild exactly or that only matters
                             while it runs; safe to delete at any time
        lib/                 state js keeps that belongs to no chat
        archive/             what `js rotate` compressed, mirroring var/
      tmp/                 scratch; entries older than TMP_AGE_MAX are cleared on start
      home/                one directory per agent: home/<agent>/<chat>/, the
                           workspace a chat's agent is given
      agents -> etc/agents   links, so ~/.js/agents/<name> and
      skills -> lib/skills   ~/.js/skills/<name> keep naming them

A project's `.js/` is a layer laid out the same way for the parts it has:
`settings.json`, `settings.local.json`, `jsrc`, `jsrc.local`, `JS.md`, `tools.yaml`, `etc/agents/`, `etc/commands/`,
`lib/skills/`, `bin/` (`AGENTS_REL`, `COMMANDS_REL`, `SKILLS_REL`, `BIN_REL`).
It holds no `var/`, `tmp/` or `home/`: a project's chats are filed in the
home's `var/sessions/<project>/`.

`ensure_home()` makes the skeleton (`layout_dirs`) and the two links on each
start. Every other directory is made by the code that first writes into it,
and code that reads one takes a missing directory as empty.

One chat is one directory, `var/sessions/<project>/<chat>/` (`chat_dir`):

    session.jsonl  session.txt  screen.log  debug.log
    undo/          copies of files as they were before an edit (`undo_copy_path`)
    images/        the images the chat sent, hard links of `shared_image_path`
    tool-results/  results too large to inline
    agents/<name>-NN/   each subagent the chat started, the same shape

and, when the chat made them, `events.jsonl` (DEBUG_LOG), `compactions/`,
`kernel/` and `probes/`.
"""

from __future__ import annotations

import os
import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path

from . import agent_files

_ROOT = Path(os.path.realpath(__file__)).parent.parent
_HOME: Path | None = None
# Whether the command line named the home with --home.
_HOME_NAMED = False
_PROJECT_SCOPES = frozenset({"settings.json", "settings.local.json", "jsrc", "jsrc.local", "tools.yaml"})

# Where each part of a setup layer is, relative to the layer: the home, or a
# project's `.js/`. The stock layer keeps agents and skills at `defaults/agents`
# and `defaults/skills`.
AGENTS_REL = Path("etc", "agents")
COMMANDS_REL = Path("etc", "commands")
SKILLS_REL = Path("lib", "skills")
BIN_REL = Path("bin")
# The links at the top of a layer to the real directories, relative ones:
# `agents -> etc/agents` and `skills -> lib/skills`.
LAYER_LINKS = (("agents", AGENTS_REL), ("skills", SKILLS_REL))
# A project `.js/` in the shape before `etc/` and `lib/`: one of these is a
# real directory at its top (`old_shape_layers`).
OLD_LAYER_DIRS = ("agents", "skills", "commands", "toolbox")


def user_home() -> Path:
    return Path.home()


def default_home() -> Path:
    """The operator's conventional profile location."""
    return user_home() / ".js"


def home() -> Path:
    """The resolved invocation profile; direct callers also honor JS_HOME."""
    if _HOME is not None:
        return _HOME
    value = os.environ.get("JS_HOME") or default_home()
    return Path(value).expanduser().resolve(strict=False)


def configure_home(directory: str | Path | None = None) -> Path:
    """Resolve and create the selected profile once at invocation startup."""
    global _HOME, _HOME_NAMED
    value = directory if directory is not None else os.environ.get("JS_HOME") or default_home()
    selected = Path(value).expanduser().resolve(strict=False)
    if selected.exists() and not selected.is_dir():
        raise ValueError(f"home is not a directory: {selected}")
    try:
        selected.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"cannot create home {selected}: {exc}") from exc
    _HOME = selected
    _HOME_NAMED = directory is not None
    os.environ["JS_HOME"] = str(selected)
    return selected


def home_named() -> bool:
    """Whether this invocation's command line named the home (--home)."""
    return _HOME_NAMED


def custom_home() -> bool:
    """Whether this profile is separate from the operator's default profile."""
    return home() != (default_home()).resolve(strict=False)


def _submodule_marker(marker: Path) -> bool:
    """A submodule's gitdir sits under `modules/` in the superproject's
    gitdir, including the per-worktree gitdir of a linked checkout."""
    try:
        text = marker.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    line = next((row for row in text.splitlines() if row.startswith("gitdir:")), "")
    if not line:
        return False
    gitdir = (marker.parent / line[len("gitdir:"):].strip()).resolve(strict=False)
    parts = gitdir.parts
    under_modules = any(
        part == ".git" and (
            parts[i + 1] == "modules"
            or (parts[i + 1] == "worktrees" and parts[i + 3:i + 4] == ("modules",)
                and len(parts) > i + 4)
        )
        for i, part in enumerate(parts[:-1])
    )
    # A linked worktree of a submodule also lives under modules/, with a
    # commondir pointing back to the submodule's own gitdir.
    return under_modules and not (gitdir / "commondir").is_file()


def _git_root(current: Path) -> Path | None:
    found: Path | None = None
    for directory in (current, *current.parents):
        marker = directory / ".git"
        if marker.is_dir() or marker.is_file():
            if found is None:
                found = directory
            if marker.is_file() and _submodule_marker(marker):
                continue
            return directory
    return found


def worktree_repository(directory: Path) -> Path | None:
    """The main checkout of the repository whose linked worktree is
    ``directory``, read from git's files: the `gitdir:` line of
    ``directory``'s `.git` file leads to the worktree's git directory, whose
    `commondir` names the repository's. For a bare repository that is the
    repository directory itself. None when ``directory`` is not a linked
    worktree, or the repository is no longer where those files say."""
    marker = Path(directory) / ".git"
    try:
        if not marker.is_file():
            return None
        text = marker.read_text(encoding="utf-8", errors="replace")
        line = next((row for row in text.splitlines() if row.startswith("gitdir:")), "")
        if not line:
            return None
        worktree_git = (marker.parent / line[len("gitdir:"):].strip()).resolve(strict=False)
        commondir = worktree_git / "commondir"
        if not commondir.is_file():
            return None
        common = (worktree_git / commondir.read_text(encoding="utf-8", errors="replace").strip()).resolve(strict=False)
        if not (common / "HEAD").is_file():
            return None
    except OSError:
        return None
    return common.parent if common.name == ".git" else common


def project_root(cwd: Path | None = None) -> Path | None:
    """The top of the project ``cwd`` (default: here) is in: the nearest
    directory at or above it holding a `.git`, lifted out of a submodule to
    the repository that holds it. Outside any repository, an isolation
    border (`isolation`) is a root of its own. None otherwise."""
    current = (cwd or Path.cwd()).resolve(strict=False)
    root = _git_root(current)
    if root is None:
        found = isolation(current)
        root = None if found is None else found.directory
    return root


def project_namespace(cwd: Path | None = None) -> Path:
    """The directory that names the project ``cwd`` (default: here) is in:
    its `project_root`, or ``cwd`` itself outside any project. Sessions are
    filed under it, so every directory of one project shares them."""
    current = (cwd or Path.cwd()).resolve(strict=False)
    root = project_root(current)
    if root == user_home().resolve(strict=False):
        border = isolation(current)
        return border.directory if border is not None else current
    return root or current


def _chain_from(root: Path, current: Path) -> tuple[Path, ...]:
    try:
        rel = current.relative_to(root)
    except ValueError:
        return (root,)
    return (root, *(root.joinpath(*rel.parts[:depth]) for depth in range(1, len(rel.parts) + 1)))


# --isolate (True) / --no-isolate (False) for this run; None follows the markers.
_ISOLATE: bool | None = None

ISOLATE_MARKER = ".isolate"

# Whether git tracks a marker, by its path: asked once per run.
_TRACKED: dict[Path, bool] = {}


def configure_isolate(value: bool | None) -> None:
    """Record this run's --isolate (True) or --no-isolate (False); None
    leaves isolation to the `.isolate` markers."""
    global _ISOLATE
    _ISOLATE = value


def isolate_override() -> bool | None:
    return _ISOLATE


@dataclass(frozen=True)
class Isolation:
    """A border: no setup layer above ``directory`` is read, the home
    included. ``directory``'s `.js/` and every chain layer below it stack over
    stock. ``marker`` is the `.isolate` file that set it, None when
    --isolate did; a marker above the repository root borders at the root."""
    directory: Path
    marker: Path | None

    @property
    def layer(self) -> Path:
        """The topmost setup directory read: ``directory``'s `.js/`."""
        return self.directory / ".js"


@cache
def account_home() -> Path | None:
    """The account's own home directory, as the password database has it:
    the same when $HOME names another directory, as a benchmark's or a
    test's run does. None when the database has no entry for this user."""
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        return None


def _home_layers() -> set[Path]:
    """The profiles a `.js/` may be: the home, `$HOME/.js`, and the account's
    own `~/.js`, which stays the operator's profile when $HOME is moved."""
    account = account_home()
    accounts = (account / ".js",) if account is not None else ()
    return {path.resolve(strict=False) for path in (home(), default_home(), *accounts)}


def _tracked(marker: Path) -> bool:
    """Whether git tracks ``marker``: a committed `.isolate` is ignored."""
    if marker not in _TRACKED:
        import subprocess
        try:
            result = subprocess.run(["git", "-C", str(marker.parent), "ls-files", "--error-unmatch", "--", marker.name],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            _TRACKED[marker] = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _TRACKED[marker] = False
    return _TRACKED[marker]


def _scanned(current: Path) -> tuple[Path, ...]:
    """The directories a marker is looked for in, nearest first: ``current``
    and its parents below `$HOME`, or every parent outside `$HOME`. The home
    profile and a directory whose `.js/` is the home are left out, since only
    stock is under the home."""
    user = user_home().resolve(strict=False)
    homes = _home_layers()
    found = []
    for directory in (current, *current.parents):
        if directory == user:
            break
        # ``directory`` is resolved, so its `.js` resolves elsewhere only as a symlink.
        layer = directory / ".js"
        if directory in homes or layer in homes or (layer.is_symlink() and layer.resolve(strict=False) in homes):
            continue
        found.append(directory)
    return tuple(found)


def _marker_in(directory: Path) -> Path | None:
    return next((path for path in (directory / ISOLATE_MARKER, directory / ".js" / ISOLATE_MARKER)
                 if path.exists() and not _tracked(path)), None)


def tracked_markers(cwd: Path | None = None) -> tuple[Path, ...]:
    """The `.isolate` files around ``cwd`` that git tracks, which isolation ignores."""
    current = (cwd or Path.cwd()).resolve(strict=False)
    return tuple(path for directory in _scanned(current)
                 for path in (directory / ISOLATE_MARKER, directory / ".js" / ISOLATE_MARKER)
                 if path.exists() and _tracked(path))


def isolation(cwd: Path | None = None) -> Isolation | None:
    """The border a run started in ``cwd`` (default: here) is under, or None.
    The nearest directory at or above ``cwd`` (up to, not including, `$HOME`)
    with an untracked `.isolate` in it or in its `.js/` sets it. Inside a
    repository a marker at or below the root borders there, and one above
    the root borders at the root, since nothing above the root is read.
    Outside a repository the marked directory is the root. --isolate borders
    at the nearest existing project `.js/` if it is closer than a marker,
    and --no-isolate ignores every marker."""
    if _ISOLATE is False:
        return None
    current = (cwd or Path.cwd()).resolve(strict=False)
    root = _git_root(current)
    scanned = _scanned(current)
    for directory in scanned:
        marker = _marker_in(directory)
        inside = root is None or directory.is_relative_to(root)
        if marker is not None:
            return Isolation(directory if inside else root, marker)
        if _ISOLATE and inside and (directory / ".js").is_dir():
            return Isolation(directory, None)
    return None


def uses_home(cwd: Path | None = None) -> bool:
    """Whether a run started in ``cwd`` reads the home's setup: false under isolation."""
    return isolation(cwd) is None


def project_chain(cwd: Path | None = None) -> tuple[Path, ...]:
    """Every directory from the project root down to ``cwd`` (default: here),
    root first. Under isolation it starts at the border directory. Outside
    any repository it starts at the farthest directory at or above ``cwd``,
    below `$HOME` (`_scanned`), that holds a project `.js/`, and is empty
    when none does."""
    current = (cwd or Path.cwd()).resolve(strict=False)
    found = isolation(current)
    if found is not None:
        return _chain_from(found.directory, current)
    root = _git_root(current)
    if root is not None:
        return _chain_from(root, current)
    holders = [directory for directory in _scanned(current) if (directory / ".js").is_dir()]
    return _chain_from(holders[-1], current) if holders else ()


def project_dirs(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each project `.js/` from the root down to ``cwd``, lowest first, that
    exists. A `.js/` that is the home (or, under another profile or another
    $HOME, the operator's `~/.js`) is the global layer, never a project one."""
    skip = _home_layers()
    found = []
    for directory in project_chain(cwd):
        candidate = directory / ".js"
        if candidate.is_dir() and candidate.resolve(strict=False) not in skip:
            found.append(candidate)
    return tuple(found)


def project_skill_dirs(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each project `.js/lib/skills`, root first."""
    return tuple(directory / SKILLS_REL for directory in project_dirs(cwd))


def defaults_dir() -> Path:
    """js's stock setup, laid out like ``~/.js``, beside the js package."""
    return _ROOT / "defaults"


def layers(cwd: Path | None = None) -> tuple[Path, ...]:
    """Setup roots, lowest priority first: stock, home, then each project
    `.js/` from the root down to ``cwd``. Project files use their existing scopes."""
    homes = (home(),) if uses_home(cwd) else ()
    return tuple(dict.fromkeys((defaults_dir(), *homes, *project_dirs(cwd))))


def agent_roots(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each layer's agents directory, lowest first: stock, home, then each
    project `.js/etc/agents` from the root down to ``cwd``."""
    homes = (global_agents_dir(),) if uses_home(cwd) else ()
    return (defaults_dir() / "agents", *homes,
            *(directory / AGENTS_REL for directory in project_dirs(cwd)))


_AGENT_COMPONENT = re.compile(r"[A-Za-z0-9_-]+")
# The separator of a nested agent id's parts, as in `subagents/coder`: the
# directories of its prompt directory below an agent root.
AGENT_SEP = "/"


def validate_agent_id(agent_id: str) -> str:
    if not isinstance(agent_id, str) or not all(_AGENT_COMPONENT.fullmatch(part)
                                                for part in agent_id.split(AGENT_SEP)):
        from . import messages as msgs

        raise ValueError(msgs.CONFIG_AGENT_ID_MUST_CONTAIN_ONLY_LETTERS_NUMBERS)
    return agent_id


def agent_path(agent_id: str) -> Path:
    """The prompt directory relative to an agent root, e.g. meta/creator."""
    return Path(*validate_agent_id(agent_id).split(AGENT_SEP))


def agent_slug(agent_id: str) -> str:
    """``agent_id`` as one file name, for every place an agent id names a
    file or directory: `/` becomes `__` (`subagents/coder` is
    `subagents__coder`) and `:` becomes `+`, so an id never makes nested
    directories."""
    return agent_id.replace(AGENT_SEP, "__").replace(":", "+")


def _holds_agent(directory: Path, ancestors: frozenset[tuple[int, int]] = frozenset(),
                 network_mounts: set[Path] | None = None) -> bool:
    """Whether a directory below ``directory`` has agent files: a nested agent.
    As in `walk_agent_dirs`, nothing on a known network mount is read or
    counts."""
    if network_mounts is None:
        network_mounts = _network_mount_points()

    def local(path: Path) -> bool:
        return not _network_status(path, network_mounts)[0]

    def local_source(path: Path) -> bool:
        return local(path) and path.is_file()

    try:
        status = directory.stat()
        identity = (status.st_dev, status.st_ino)
        if identity in ancestors:
            return False
        children = [entry for entry in directory.iterdir()
                    if _AGENT_COMPONENT.fullmatch(entry.name) and local(entry) and entry.is_dir()]
    except OSError:
        return False
    for child in children:
        try:
            if (agent_files.has_agent_source(child.iterdir(), is_file=local_source)
                    or _holds_agent(child, ancestors | {identity}, network_mounts)):
                return True
        except OSError:
            continue
    return False


def is_namespace_only(directory: Path, entries: Iterable[Path]) -> bool:
    """Whether ``directory``, listed as ``entries``, only groups agents: it has
    no agent file of its own and holds a nested agent. It is a namespace, such
    as `benchmarks` for `benchmarks/web-art`, and not an agent itself."""
    return not agent_files.has_agent_source(entries) and _holds_agent(directory)


def agent_dirs(agent_id: str, roots: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    """Agent ``agent_id``'s directory in the highest of ``roots`` (default
    `agent_roots()`) that has one, as a one-entry tuple: a nearer agent
    directory replaces a lower one whole. Every candidate when none has one.
    A top-level directory is an agent unless it only groups nested agents
    (`is_namespace_only`); a nested one needs agent files.
    A directory that cannot be listed is a ValueError, so a lower layer never
    stands in for it."""
    relative = agent_path(agent_id)
    candidates = tuple(dict.fromkeys(root / relative for root in (agent_roots() if roots is None else roots)))
    selected = None
    found_non_agent = False
    for candidate in candidates:
        try:
            if candidate.is_dir():
                entries = tuple(candidate.iterdir())
                if agent_files.has_agent_source(entries) or (
                        AGENT_SEP not in agent_id and not is_namespace_only(candidate, entries)):
                    selected = candidate
                else:
                    found_non_agent = True
            elif candidate.is_file():
                found_non_agent = True
        except OSError as exc:
            raise ValueError(f"agent {agent_id!r} at {candidate} is unreadable: {exc}") from exc
    if selected is not None:
        return (selected,)
    if found_non_agent:
        raise ValueError(f"unknown agent {agent_id!r}; searched " + searched(roots=candidates))
    return candidates


def agent_within(namespace: str, name: str, roots: tuple[Path, ...] | None = None) -> str:
    """The full id of the agent ``name`` names under directory ``namespace``
    of ``roots`` (`agent_dirs`), given by its name there (`coder`) or whole
    (`subagents/coder`); "" when no agent under ``namespace`` has that name."""
    prefix = namespace + AGENT_SEP
    full = name if name.startswith(prefix) else prefix + name
    try:
        found = agent_dirs(full, roots)
    except ValueError:
        return ""
    return full if len(found) == 1 and found[0].is_dir() else ""


def _network_mount_points() -> set[Path]:
    from . import jail

    return jail._network_mount_points(jail._mounts())


def links_into_network_mount(link: Path) -> bool:
    """Check whether a link leads into a network mount without reading its target."""
    return _network_status(link, _network_mount_points())[0]


def _network_status(path: Path, network_mounts: set[Path]) -> tuple[bool, bool]:
    """Whether resolving the path reaches a network mount and whether
    its final component was reached as a symlink."""
    if not network_mounts:
        return False, False
    absolute = path.absolute()
    resolved = Path(absolute.anchor)
    pending = deque(absolute.parts[1:])
    links = 0
    final_link = False
    # Check each component before even reading its symlink metadata.
    while pending and resolved not in network_mounts:
        part = pending.popleft()
        if part == "..":
            resolved = resolved.parent
            continue
        candidate = resolved / part
        if candidate in network_mounts:
            return True, final_link
        if not candidate.is_symlink():
            resolved = candidate
            continue
        links += 1
        if links > 40:
            return False, final_link
        if not pending:
            final_link = True
        target = candidate.readlink()
        if target.is_absolute():
            resolved = Path(target.anchor)
            pending.extendleft(reversed(target.parts[1:]))
        else:
            pending.extendleft(reversed(target.parts))
    return resolved in network_mounts, final_link


def walk_agent_dirs(root: Path, *, on_error: Callable[[OSError], None] | None = None,
                    include_unverified_links: bool = True) -> Iterator[tuple[str, Path]]:
    """Discover flat agents and nested agents with source files, the same test
    `agent_dirs` applies. Top-level links into known network mounts are
    listed by name. Discovery skips traversal of known network mounts at
    every depth. Other top-level links can be listed before checking their
    targets. Directory identity prevents cycles on each descent."""
    network_mounts = _network_mount_points()

    def visit(directory: Path, prefix: str, ancestors: frozenset[tuple[int, int]],
              report: Callable[[OSError], None] | None) -> Iterator[tuple[str, Path]]:
        def local_source(path: Path) -> bool:
            try:
                network, _ = _network_status(path, network_mounts)
                return not network and path.is_file()
            except OSError as exc:
                if report:
                    report(exc)
                return False

        try:
            status = directory.stat()
            identity = (status.st_dev, status.st_ino)
            if identity in ancestors:
                return
            entries = sorted(directory.iterdir())
            if AGENT_SEP in prefix and agent_files.has_agent_source(entries, is_file=local_source):
                yield prefix, directory
        except OSError as exc:
            if report:
                report(exc)
            return
        ancestors |= {identity}
        for entry in entries:
            if not _AGENT_COMPONENT.fullmatch(entry.name):
                continue
            agent_id = f"{prefix}{AGENT_SEP}{entry.name}" if prefix else entry.name
            try:
                network, linked = _network_status(entry, network_mounts)
                if network:
                    if not prefix and linked:
                        yield agent_id, entry
                elif not prefix and include_unverified_links and entry.is_symlink():
                    yield agent_id, entry
                    yield from visit(entry, agent_id, ancestors, None)
                elif entry.is_dir():
                    if prefix:
                        yield from visit(entry, agent_id, ancestors, on_error)
                        continue
                    below = list(visit(entry, agent_id, ancestors, on_error))
                    if not below or agent_files.has_agent_source(entry.iterdir(), is_file=local_source):
                        yield agent_id, entry
                    yield from below
            except OSError as exc:
                if on_error:
                    on_error(exc)

    network, _ = _network_status(root, network_mounts)
    if not network and root.is_dir():
        yield from visit(root, "", frozenset(), on_error)


def agent_names(roots: tuple[Path, ...] | None = None) -> list[str]:
    """Sorted qualified agent names across the selected roots."""
    return sorted({name for root in (agent_roots() if roots is None else roots)
                   for name, _ in walk_agent_dirs(root, include_unverified_links=False)})


def _file_layers(rel: str | Path) -> tuple[Path, ...]:
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"setup path must be relative: {rel}")
    if path.parts and path.parts[0] in _PROJECT_SCOPES:
        return layers()
    # Stock setup outside the project scopes is replaced from the home's etc/.
    return (defaults_dir(), etc_dir()) if uses_home() else (defaults_dir(),)


def searched(rel: str | Path = "", roots: Iterable[Path] | None = None) -> str:
    """What a failed lookup read, for its error message: ``rel`` under each of
    ``roots`` (default: every layer that may hold ``rel``), lowest first,
    comma-separated."""
    return ", ".join(str(root / rel) for root in (_file_layers(rel) if roots is None else roots))


# `find` of a path outside the project scopes, keyed by the active roots and
# the modification time of the directory that can hold a home override.
_FOUND: dict[tuple, Path | None] = {}


# What `find` makes of each ``rel`` it was given as a string: its normal
# spelling, and whether it lies outside the project scopes.
_RELS: dict[str, tuple[str, bool]] = {}


def _rel(rel: str | Path) -> tuple[str, bool]:
    text = os.fspath(rel)
    known = _RELS.get(text)
    if known is None:
        path = Path(text)
        known = (str(path), bool(path.parts) and path.parts[0] not in _PROJECT_SCOPES and not path.is_absolute())
        if len(_RELS) >= 256:
            _RELS.clear()
        _RELS[text] = known
    return known


def find(rel: str | Path) -> Path | None:
    """The highest layer's file at ``rel``, including a zero-byte file."""
    text, outside_project = _rel(rel)
    if outside_project:
        path = Path(text)
        roots = _file_layers(path)
        changed = None
        if len(roots) > 1:
            try:
                changed = (roots[-1] / path).parent.stat().st_mtime_ns
            except OSError:
                pass
        key = (text, roots, changed)
        # Read once: another thread may clear the cache between a store and a lookup.
        try:
            return _FOUND[key]
        except KeyError:
            pass
        found = next((root / path for root in reversed(roots) if (root / path).is_file()), None)
        if len(_FOUND) >= 256:
            _FOUND.clear()
        _FOUND[key] = found
        return found
    return next((root / rel for root in reversed(_file_layers(rel)) if (root / rel).is_file()), None)


def names(rel_dir: str | Path) -> list[str]:
    """Sorted union of the immediate names in a setup directory."""
    return sorted({entry.name for root in _file_layers(rel_dir)
                   if (root / rel_dir).is_dir() for entry in (root / rel_dir).iterdir()})


def global_config_file() -> Path:
    """The home's jsrc: the commands js runs as it starts."""
    return home() / "jsrc"


def global_settings_file() -> Path:
    """The home's settings file."""
    return home() / "settings.json"


def home_config_files() -> list[Path]:
    """The home's config files, lower first: its settings file, its jsrc."""
    return [global_settings_file(), global_config_file()]


def save_layer(cwd: Path | None = None) -> Path:
    """The layer `/save` writes into: the home, or under isolation the border
    layer, the topmost layer the run reads."""
    found = isolation(cwd)
    return home() if found is None else found.layer


def save_settings_file(cwd: Path | None = None) -> Path:
    """The settings file `/save` writes: `save_layer`'s `settings.json`."""
    return save_layer(cwd) / "settings.json"


def save_config_file(cwd: Path | None = None) -> Path:
    """The jsrc `/save` writes `on` and `alias` lines into: `save_layer`'s."""
    return save_layer(cwd) / "jsrc"


def migrate_backup_dir() -> Path:
    """Where `js --migrate-config` keeps a copy of each file before it changes it."""
    return var_lib_dir() / "migrate"


def legacy_global_config_file() -> Path:
    """Pre-jsrc TOML config path, kept only for `js --migrate-config`."""
    return home() / "config.toml"


def global_agents_dir() -> Path:
    return home() / AGENTS_REL


def global_skills_dir() -> Path:
    return home() / SKILLS_REL


def global_commands_dir() -> Path:
    """`~/.js/etc/commands`: each NAME.md is the command /NAME."""
    return home() / COMMANDS_REL


def global_toolbox_dir() -> Path:
    """`~/.js/bin`: the tools agents saved."""
    return home() / BIN_REL


def old_shape_layers(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each project `.js/` around ``cwd`` still in the shape before `etc/`
    and `lib/`: a real directory `agents/`, `skills/`, `commands/` or
    `toolbox/` at its top. js does not read those."""
    return tuple(directory for directory in project_dirs(cwd)
                 if any((directory / name).is_dir() and not (directory / name).is_symlink()
                        for name in OLD_LAYER_DIRS))


def make_layer_links(layer: Path) -> list[str]:
    """Make each of ``layer``'s two links (`LAYER_LINKS`) whose name is free;
    the names of those made."""
    made = []
    for name, target in LAYER_LINKS:
        link = layer / name
        if link.exists() or link.is_symlink():
            continue
        try:
            link.symlink_to(target, target_is_directory=True)
        except FileExistsError:
            continue
        made.append(name)
    return made


def tools_config_file() -> Path:
    return home() / "tools.yaml"


def etc_dir() -> Path:
    """Configuration: `agents/`, `commands/`, `auth/`, `themes/`, the key
    bindings file, `custom/`, and the home's replacements of stock files (`find`)."""
    return home() / "etc"


def auth_dir() -> Path:
    """Credentials: `logins.toml` and `.env`."""
    return etc_dir() / "auth"


def global_env_file() -> Path:
    return auth_dir() / ".env"


def global_instruction_files() -> tuple[Path, Path]:
    """js's own always-on operator context, loaded whatever directory js runs in.

    Named JS.md, deliberately NOT AGENTS.md. AGENTS.md is the per-repo convention a
    dozen other tools also read, so a global one would silently apply repo-shaped
    instructions everywhere. ~/.js/AGENTS.md loads only the way any other
    directory's does: by running js from inside ~/.js, where it is the project
    file for that directory.
    """
    root = home()
    return root / "JS.md", root / "JS.local.md"


def login_store_dir() -> Path:
    """Where `logins.toml` lives."""
    return auth_dir()


def models_cache_file() -> Path:
    """The model lists the logins' servers last reported (`js.logins`)."""
    return cache_root() / "models-cache.json"


def keybindings_file() -> Path:
    """The key bindings file (`js.keys`)."""
    return etc_dir() / "keybindings"


def custom_dir() -> Path:
    """The stock agents' add-in files, each embedded by a `!{file ...}` line."""
    return etc_dir() / "custom"


def var_dir() -> Path:
    """Everything js writes: `sessions/`, `log/`, `cache/`, `lib/`, `archive/`."""
    return home() / "var"


def sessions_root() -> Path:
    return var_dir() / "sessions"


def archive_root() -> Path:
    """Rotation mirrors `var/sessions/` and `var/log/` here. Cleanup
    archives workspaces alongside them."""
    return var_dir() / "archive"


def var_lib_dir() -> Path:
    """State js keeps that belongs to no chat."""
    return var_dir() / "lib"


def commit_backups_dir() -> Path:
    """The uncommitted work `js --commit` copied aside, by repository."""
    return var_lib_dir() / "commit-backups"


def probes_dir(chat: Path | None = None) -> Path:
    """Where the browser and terminal tools put what they capture: chat
    ``chat``'s `probes/`, else, for a run that saves no chat, `var/lib/probes`."""
    return Path(chat) / PROBES_DIR if chat is not None else var_lib_dir() / PROBES_DIR


def browser_probes_dir(chat: Path | None = None) -> Path:
    return probes_dir(chat) / "browser"


def terminal_snapshots_dir(chat: Path | None = None) -> Path:
    return probes_dir(chat) / "terminal"


def notes_dir() -> Path:
    """Where `:n` notes and `:w` buffer saves go."""
    return var_lib_dir() / "notes"


def prompt_history_file() -> Path:
    """Every prompt sent at a REPL prompt, from every run (`js.prompt_history`)."""
    return sessions_root() / "history.jsonl"


def logs_root() -> Path:
    """Logs that belong to no chat: an unsaved run's, and js's own."""
    return var_dir() / "log"


def schedule_logs_dir(home_dir: Path) -> Path:
    return home_dir / "var" / "log" / "schedule"


def transcript_root() -> Path:
    """The screen logs of runs that save no chat."""
    return logs_root() / "transcript"


def kill_log_file() -> Path:
    """Where a killed command tree is logged when KILL_LOG_FILE is unset."""
    return logs_root() / "kill.log"


def cache_root() -> Path:
    return var_dir() / "cache"


def agent_cache_dir(agent_id: str) -> Path:
    """Agent ``agent_id``'s `latest.json` (for --last) and `run.lock`."""
    return cache_root() / "agents" / agent_slug(agent_id)


def jail_private_root() -> Path:
    """The private directories of the jails of running js processes."""
    return cache_root() / "jail"


def model_catalog_dir() -> Path:
    return cache_root() / "modelsdotdev"


def model_catalog_db_path() -> Path:
    return model_catalog_dir() / "modelsdotdev.sqlite"


def model_catalog_status_path() -> Path:
    return model_catalog_dir() / "status.json"


def work_dir() -> Path:
    """The agents' workspaces: `home/<agent>/<chat>/` (`chat_work_dir`)."""
    return home() / "home"


def tmp_root() -> Path:
    """js's scratch directory, swept of entries a day old (`js.home.sweep_tmp`)."""
    return home() / "tmp"


def tmp_dir() -> Path:
    """js's scratch directory, created on demand."""
    path = tmp_root()
    path.mkdir(parents=True, exist_ok=True)
    return path


def kernel_dir(chat: Path | None = None) -> Path:
    """Where the Python kernels of chat ``chat`` keep their rich output and
    kernel.log, one directory per kernel; for a run that saves no chat, under
    the scratch directory."""
    return Path(chat) / KERNEL_DIR if chat is not None else tmp_root() / KERNEL_DIR


def layout_dirs() -> tuple[Path, ...]:
    """The directories `ensure_home()` creates: the skeleton of the layout."""
    return (
        global_toolbox_dir(),
        etc_dir(),
        global_agents_dir(),
        home() / "lib",
        global_skills_dir(),
        sessions_root(),
        logs_root(),
        cache_root(),
        var_lib_dir(),
        tmp_root(),
        work_dir(),
    )


# The top-level directories of the layout js used before etc/ and var/
# (`js.home`); `agents` and `skills` count only as real directories.
PREVIOUS_LAYOUT_DIRS = ("agents", "skills", "toolbox", "commands", "auth", "config", "custom", "sessions",
                        "logs", "state", "cache", "work", "worktrees", "plans", "probes", "archive")


def ensure_home() -> None:
    """Create the directories of the skeleton that are missing, and the
    `agents` and `skills` links whose names are free."""
    for directory in layout_dirs():
        directory.mkdir(parents=True, exist_ok=True)
    make_layer_links(home())


# --- one chat ----------------------------------------------------------------
#
# The functions below only name paths: none of them reads or writes anything.

SESSION_FILE = "session.jsonl"
TEXT_FILE = "session.txt"
SCREEN_LOG = "screen.log"
DEBUG_LOG = "debug.log"
UNDO_DIR = "undo"
# The order of a chat's undo copies and what each one is (`js.toolkit.undo`).
UNDO_INDEX = "undo.jsonl"
# The read ledger beside the undo copies (`js.toolkit.reads`).
READS_FILE = "reads.json"
IMAGES_DIR = "images"
TOOL_RESULTS_DIR = "tool-results"
COMPACTIONS_DIR = "compactions"
# The chat's DEBUG_LOG record of every internal event.
EVENTS_LOG = "events.jsonl"
KERNEL_DIR = "kernel"
PROBES_DIR = "probes"
# How a session record names a path inside its own chat (a spilled tool
# result): `$JS_CHAT/tool-results/...`, the chat's directory when it is read.
CHAT_TOKEN = "$JS_CHAT"
AGENTS_DIR = "agents"
# The chat's workspace, as its path under the home (`chat_work_dir`).
WORKSPACE_FILE = "workspace"
# The folders a subagent made or added as git worktrees, one per line: its own
# folder in every run of the chat (`js.board_watch`).
OWN_FOLDERS_FILE = "own-folders"

# The kinds a chat's name starts with: `js -p`, the REPL, piped stdin, a
# subagent run with no parent chat, a swarm run, and a `js --bench` run (a
# directory holding a chat per setup exchange and per benchmark).
CHAT_KINDS = ("prompt", "repl", "pipe", "task", "swarm", "bench")


def project_slug(directory: Path | str) -> str:
    """The directory name the chats of project ``directory`` are filed under:
    its absolute path with `/` and `_` replaced by `-`."""
    absolute = str(Path(directory).expanduser().resolve(strict=False))
    return absolute.replace("/", "-").replace("_", "-")


def chat_name(kind: str, started: datetime, number: int = 1) -> str:
    """A generated chat name: ``kind``, then the local start time to the
    minute, then ``-number`` from the second chat of that kind in that minute."""
    if kind not in CHAT_KINDS:
        raise ValueError(f"unknown chat kind: {kind!r}")
    name = f"{kind}-{started:%Y-%m-%d-%H-%M}"
    return name if number == 1 else f"{name}-{number}"


def chat_dir(project: Path | str, kind: str, started: datetime, number: int = 1) -> Path:
    """Where the ``number``-th chat of ``kind`` started at ``started`` (local
    time) in project directory ``project`` lives."""
    return sessions_root() / project_slug(project) / chat_name(kind, started, number)


def subagent_dir(parent_chat: Path, agent: str, number: int) -> Path:
    """Where the ``number``-th run of subagent ``agent`` started by the chat in
    ``parent_chat`` lives, named by `agent_slug`."""
    return Path(parent_chat) / AGENTS_DIR / f"{agent_slug(agent)}-{number:02d}"


def swarm_member_dir(swarm_chat: Path, session: str) -> Path:
    """Where the swarm member whose session is named ``session`` lives, in the
    swarm run's own directory ``swarm_chat``."""
    return Path(swarm_chat) / session


def undo_relative(file: Path | str) -> Path:
    """The path an undo copy of ``file`` is filed under: relative to the
    user's home when it is under it, else its absolute path under `@`."""
    absolute = Path(os.path.abspath(Path(file).expanduser()))
    try:
        return absolute.relative_to(user_home())
    except ValueError:
        return Path("@", *absolute.parts[1:])


def undo_copy_name(file: Path | str, taken: datetime, number: int = 1, *, directory: bool = False) -> str:
    """The name of an undo copy of ``file`` taken at ``taken`` (local time):
    `HH.MM.SS` and the file's own extension, `-number` from the second copy
    of one file in one second. A copy of a directory has no extension."""
    stamp = f"{taken:%H.%M.%S}" + ("" if number == 1 else f"-{number}")
    return stamp if directory else stamp + Path(file).suffix


def undo_copy_path(chat: Path, file: Path | str, taken: datetime, number: int = 1, *,
                   directory: bool = False) -> Path:
    """Where, in the chat ``chat``, the undo copy of ``file`` taken at
    ``taken`` lives: `undo/<file's path>/<HH.MM.SS><ext>`."""
    return (Path(chat) / UNDO_DIR / undo_relative(file)
            / undo_copy_name(file, taken, number, directory=directory))


def shared_images_dir() -> Path:
    """The one copy of every image a chat sent, by sha256; each chat's
    `images/` holds hard links of these, so this is rebuilt from them."""
    return cache_root() / "images"


def shared_image_path(sha256: str) -> Path:
    return shared_images_dir() / sha256


def image_path(chat: Path, sha256: str) -> Path:
    """Where the image with digest ``sha256`` that chat ``chat`` sent lives."""
    return Path(chat) / IMAGES_DIR / sha256


def tool_results_dir(chat: Path | None = None) -> Path:
    """Where chat ``chat`` spills a tool result too large to inline; a run
    that saves no chat spills into the scratch directory."""
    return Path(chat) / TOOL_RESULTS_DIR if chat is not None else tmp_root() / TOOL_RESULTS_DIR


def chat_work_dir(agent: str, chat_name: str, number: int = 1) -> Path:
    """The ``number``-th candidate for the workspace js gives agent ``agent``
    in chat ``chat_name`` (the chat's name under its project, subagent path
    included): `-number` from the second, for a name another chat took.
    The one a chat got is recorded in its `WORKSPACE_FILE`."""
    directory = work_dir() / agent_slug(agent) / chat_name
    return directory if number == 1 else directory.with_name(f"{directory.name}-{number}")


def file_stamp(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """A file's size and modification time, the pair a cache of what was read
    from it is keyed by; None when it cannot be statted."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return info.st_size, info.st_mtime_ns
