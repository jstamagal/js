"""Every location js keeps outside a project, and nothing else.

One home: `--home DIR`, else `$JS_HOME`, else `~/.js/`. Startup resolves it
once to an absolute directory. Project `.js/` directories (laid out as below)
stay with their project: each one from the project root (`project_root`)
down to the working directory is a layer over the home, the nearest winning.
Outside a git repository each `.js/` from the working directory up to, not
including, `$HOME` is one (`setup_scopes`). A `.isolate` marker is a border: no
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
        themes/  web/        colours of the terminal and of `js web`
        keybindings
        custom/              the stock agents' add-in files
        ...                  a file here replaces the stock file of the same
                             relative path in `defaults/etc/` (help/, fset, ...)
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

    session.jsonl  session.txt
    images/        the images the chat sent, hard links of `shared_image_path`
    tool-results/  results too large to inline
    agents/<name>-NN/   each subagent the chat started, the same shape

and, when the chat made them, `kernel/` and `probes/`.
"""

from __future__ import annotations

import os
import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import cache, lru_cache
from pathlib import Path

from . import agent_files

_ROOT = Path(os.path.realpath(__file__)).parent.parent
_DEFAULTS = _ROOT / "defaults"
_HOME: Path | None = None
# Whether the command line named the home with --home.
_HOME_NAMED = False
_PROJECT_SCOPES = frozenset({"settings.json", "settings.local.json", "jsrc", "jsrc.local", "tools.yaml"})

# Where each part of a setup layer is, relative to the layer: `defaults/`, the
# home, or a project's `.js/`.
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
    return home() != default_home().resolve(strict=False)


def gitdir_of(marker: Path) -> Path | None:
    """The git directory a `.git` file names on its `gitdir:` line; None for
    a `.git` directory, and for a file that cannot be read or names none."""
    try:
        text = marker.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    line = next((row for row in text.splitlines() if row.startswith("gitdir:")), None)
    return None if line is None else (marker.parent / line.removeprefix("gitdir:").strip()).resolve(strict=False)


def _submodule_marker(marker: Path) -> bool:
    """A submodule's gitdir sits under `modules/` in the superproject's
    gitdir, including the per-worktree gitdir of a linked checkout."""
    gitdir = gitdir_of(marker)
    if gitdir is None:
        return False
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


def _up(directory: Path) -> list[str]:
    """``directory`` and every directory above it, nearest first."""
    parts = str(directory).split("/")
    return ["/".join(parts[:count]) for count in range(len(parts), 0, -1)]


def _is_there(path: str) -> bool:
    """`os.path.exists`, for a walk up the tree, where nearly every answer is
    no: without an exception made and caught for each."""
    return os.access(path, os.F_OK)


def _git_root(current: Path) -> Path | None:
    found: Path | None = None
    for directory in _up(current):
        marker = directory + "/.git"
        if _is_there(marker):
            if found is None:
                found = Path(directory or "/")
            if not (os.path.isfile(marker) and _submodule_marker(Path(marker))):
                return Path(directory or "/")
    return found


def worktree_repository(directory: Path) -> Path | None:
    """The main checkout of the repository whose linked worktree is
    ``directory``, read from git's files: the `gitdir:` line of
    ``directory``'s `.git` file leads to the worktree's git directory, whose
    `commondir` names the repository's. For a bare repository that is the
    repository directory itself. None when ``directory`` is not a linked
    worktree, or the repository is no longer where those files say."""
    worktree_git = gitdir_of(Path(directory) / ".git")
    if worktree_git is None:
        return None
    try:
        named = (worktree_git / "commondir").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    common = (worktree_git / named).resolve(strict=False)
    if not (common / "HEAD").is_file():
        return None
    return common.parent if common.name == ".git" else common


def _here(cwd: Path | None) -> Path:
    """``cwd`` resolved, or the working directory when it is None, which the
    kernel gives resolved."""
    if cwd is None:
        return Path.cwd()
    try:
        resolved = str(cwd) == os.getcwd()
    except FileNotFoundError:
        resolved = False
    return cwd if resolved else cwd.resolve(strict=False)


def project_root(cwd: Path | None = None) -> Path | None:
    """The top of the project ``cwd`` (default: here) is in: the nearest
    directory at or above it holding a `.git`, lifted out of a submodule to
    the repository that holds it. Outside any repository, an isolation
    border (`isolation`) is a root of its own. None otherwise."""
    current = _here(cwd)
    root = _git_root(current)
    if root is None:
        found = isolation(current)
        root = None if found is None else found.directory
    return root


def project_namespace(cwd: Path | None = None) -> Path:
    """The directory that names the project ``cwd`` (default: here) is in:
    its `project_root`, or ``cwd`` itself outside any project. Sessions are
    filed under it, so every directory of one project shares them."""
    current = _here(cwd)
    root = project_root(current)
    if root == user_home().resolve(strict=False):
        border = isolation(current)
        return border.directory if border is not None else current
    return root or current


def _chain_from(root: Path, current: Path) -> tuple[Path, ...]:
    """``root`` and each directory below it down to ``current``."""
    up = (current, *current.parents)
    return up[up.index(root)::-1]


# --isolate (True) / --no-isolate (False) for this run; None follows the markers.
_ISOLATE: bool | None = None

ISOLATE_MARKER = ".isolate"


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


@cache
def _tracked(marker: Path) -> bool:
    """Whether git tracks ``marker``: a committed `.isolate` is ignored.
    Asked once per run."""
    import subprocess

    from . import jailed_git
    try:
        return jailed_git.run(marker.parent, "ls-files", "--error-unmatch", "--", marker.name, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _dirs_with(names: tuple[str, ...], current: Path) -> list[Path]:
    """The directories that hold one of ``names``, nearest first: ``current``
    and its parents below `$HOME`, or every parent outside `$HOME`. The home
    profile and a directory whose `.js/` is the home are left out, since only
    stock is under the home."""
    found = [Path(directory or "/") for directory in _up(current) for name in names if _is_there(f"{directory}/{name}")]
    if not found:
        return found
    user, homes = user_home().resolve(strict=False), _home_layers()
    outside = not current.is_relative_to(user)
    return [directory for directory in dict.fromkeys(found) if (outside or user in directory.parents)
            and directory not in homes and (directory / ".js").resolve(strict=False) not in homes]


# DIR of a `js -C DIR` run, set before js reads anything in it (`jail.distrust`).
jail_dir: Path | None = None


def in_jail_dir(path: Path | str) -> bool:
    """Whether ``path`` is in DIR, by its name or by what it resolves to: a
    jailed command, of this run or an earlier one, can have written it. The
    js home is not, also where DIR is a directory above it."""
    if jail_dir is None:
        return False
    named, real, tree = os.path.abspath(path), os.path.realpath(path), f"{jail_dir}/"
    return ((f"{named}/".startswith(tree) or f"{real}/".startswith(tree))
            and not any(Path(real).is_relative_to(layer) for layer in _home_layers()))


_MARKERS = (ISOLATE_MARKER, f".js/{ISOLATE_MARKER}")


def tracked_markers(cwd: Path | None = None) -> tuple[Path, ...]:
    """The `.isolate` files around ``cwd`` that git tracks, which isolation ignores."""
    return tuple(path for directory in _dirs_with(_MARKERS, _here(cwd)) for name in _MARKERS
                 if (path := directory / name).exists() and _tracked(path))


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
    current = _here(cwd)
    for directory in _dirs_with((*_MARKERS, ".js") if _ISOLATE else _MARKERS, current):
        marker = next((path for name in _MARKERS if (path := directory / name).exists() and not _tracked(path)), None)
        if marker is None and not _ISOLATE:
            continue
        root = _git_root(current)
        inside = root is None or directory.is_relative_to(root)
        if marker is not None:
            return Isolation(directory if inside else root, marker)
        if inside and (directory / ".js").is_dir():
            return Isolation(directory, None)
    return None


def uses_home(cwd: Path | None = None) -> bool:
    """Whether a run started in ``cwd`` reads the home's setup: false under isolation."""
    return isolation(cwd) is None


def project_dirs(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each project `.js/` from the root down to ``cwd``, lowest first, that
    exists. A `.js/` that is the home (or, under another profile or another
    $HOME, the operator's `~/.js`) is the global layer, never a project one."""
    return setup_scopes(cwd)[2]


def setup_scopes(cwd: Path | None = None) -> tuple[bool, tuple[Path, ...], tuple[Path, ...]]:
    """`uses_home`, the project chain and `project_dirs` of ``cwd``, from one
    walk up the tree. The chain is every directory from the project root down
    to ``cwd`` (default: here), root first. Under isolation it starts at the
    border directory. Outside any repository it starts at the farthest
    directory at or above ``cwd``, below `$HOME` (`_dirs_with`), that holds a
    project `.js/`, and is empty when none does."""
    current = _here(cwd)
    found = isolation(current)
    root = _git_root(current) if found is None else found.directory
    if root is None:
        root = next((directory for directory in reversed(_dirs_with((".js",), current)) if (directory / ".js").is_dir()), None)
    chain = () if root is None else _chain_from(root, current)
    dirs = [Path(layer) for directory in chain if os.path.isdir(layer := f"{directory}/.js")]
    if dirs:
        homes = _home_layers()
        dirs = [layer for layer in dirs if layer.resolve(strict=False) not in homes]
    return found is None, chain, tuple(dirs)


def project_skill_dirs(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each project `.js/lib/skills`, root first."""
    return tuple(directory / SKILLS_REL for directory in project_dirs(cwd))


def defaults_dir() -> Path:
    """js's stock setup, beside the js package: a whole ``~/.js``, so
    ``cp -a defaults/* ~/.js/`` makes a home of it."""
    return _DEFAULTS


def stock_agents_dir() -> Path:
    return defaults_dir() / AGENTS_REL


def stock_etc_dir() -> Path:
    return defaults_dir() / "etc"


def layers(cwd: Path | None = None) -> tuple[Path, ...]:
    """Setup roots, lowest priority first: stock, home, then each project
    `.js/` from the root down to ``cwd``. Project files use their existing scopes."""
    reads_home, _chain, dirs = setup_scopes(cwd)
    return tuple(dict.fromkeys((defaults_dir(), *((home(),) if reads_home else ()), *dirs)))


def agent_roots(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each layer's agents directory, lowest first: stock, home, then each
    project `.js/etc/agents` from the root down to ``cwd``."""
    reads_home, _chain, dirs = setup_scopes(cwd)
    return (stock_agents_dir(), *((global_agents_dir(),) if reads_home else ()),
            *(directory / AGENTS_REL for directory in dirs))


_AGENT_COMPONENT = re.compile(r"[A-Za-z0-9_-]+")
# The separator of a nested agent id's parts, as in `subagents/do`: the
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
    file or directory: `/` becomes `__` (`subagents/do` is
    `subagents__do`) and `:` becomes `+`, so an id never makes nested
    directories."""
    return agent_id.replace(AGENT_SEP, "__").replace(":", "+")


def _local_file(network_mounts: set[Path], report: Callable[[OSError], None] | None) -> Callable[[Path], bool]:
    """A test for a file on no known network mount."""
    def test(path: Path) -> bool:
        try:
            return not _network_status(path, network_mounts)[0] and path.is_file()
        except OSError as exc:
            if report:
                report(exc)
            return False

    return test


def _nested_agents(directory: Path, agent_id: str, network_mounts: set[Path],
                   report: Callable[[OSError], None] | None = None,
                   ancestors: frozenset[tuple[int, int]] = frozenset()) -> Iterator[tuple[str, Path]]:
    """Each nested agent at or below ``directory``, which ``agent_id`` names:
    a directory with agent files, below a top-level one. Nothing on a known
    network mount is read. Directory identity prevents cycles on each descent."""
    try:
        status = directory.stat()
        identity = (status.st_dev, status.st_ino)
        if identity in ancestors:
            return
        entries = sorted(directory.iterdir())
        if AGENT_SEP in agent_id and agent_files.has_agent_source(entries, is_file=_local_file(network_mounts, report)):
            yield agent_id, directory
    except OSError as exc:
        if report:
            report(exc)
        return
    for entry in entries:
        try:
            if (_AGENT_COMPONENT.fullmatch(entry.name) and not _network_status(entry, network_mounts)[0]
                    and entry.is_dir()):
                yield from _nested_agents(entry, f"{agent_id}{AGENT_SEP}{entry.name}", network_mounts, report,
                                          ancestors | {identity})
        except OSError as exc:
            if report:
                report(exc)


def is_namespace_only(directory: Path, entries: Iterable[Path]) -> bool:
    """Whether ``directory``, listed as ``entries``, only groups agents: it has
    no agent file of its own and holds a nested agent. It is a namespace, such
    as `benchmarks` for `benchmarks/web-art`, and not an agent itself."""
    return (not agent_files.has_agent_source(entries)
            and any(True for _ in _nested_agents(directory, directory.name, _network_mount_points())))


def agent_dirs(agent_id: str, roots: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    """Agent ``agent_id``'s directory in the highest of ``roots`` (default
    `agent_roots()`) that has one, as a one-entry tuple: a nearer agent
    directory replaces a lower one whole. Every candidate when none has one.
    A top-level directory is an agent unless it only groups nested agents
    (`is_namespace_only`); a nested one needs agent files.
    A directory that cannot be listed is a ValueError, so a lower layer never
    stands in for it; one that is, or holds, a link out of the jail is left out
    (`jail.follows`)."""
    from . import jail

    relative = agent_path(agent_id)
    candidates = tuple(dict.fromkeys(root / relative for root in (agent_roots() if roots is None else roots)))
    selected = None
    found_non_agent = False
    for candidate in candidates:
        try:
            if candidate.is_dir():
                entries = tuple(candidate.iterdir())
                if not jail.follows(candidate, *(entry for entry in entries
                                                 if entry.suffix in (".md", ".yaml") and entry.is_symlink())):
                    found_non_agent = True
                elif agent_files.has_agent_source(entries) or (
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
    of ``roots`` (`agent_dirs`), given by its name there (`do`) or whole
    (`subagents/do`); "" when no agent under ``namespace`` has that name."""
    prefix = namespace + AGENT_SEP
    full = name if name.startswith(prefix) else prefix + name
    try:
        found = agent_dirs(full, roots)
    except ValueError:
        return ""
    return full if len(found) == 1 and found[0].is_dir() else ""


def _network_mount_points() -> set[Path]:
    from . import jail

    return {Path(point) for point in jail._network_mount_points(jail._mounts())}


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
    targets."""
    network_mounts = _network_mount_points()
    if _network_status(root, network_mounts)[0] or not root.is_dir():
        return
    try:
        status = root.stat()
        entries = sorted(root.iterdir())
    except OSError as exc:
        if on_error:
            on_error(exc)
        return
    top = frozenset({(status.st_dev, status.st_ino)})
    for entry in entries:
        name = entry.name
        if not _AGENT_COMPONENT.fullmatch(name):
            continue
        try:
            network, linked = _network_status(entry, network_mounts)
            if network:
                if linked:
                    yield name, entry
            elif include_unverified_links and entry.is_symlink():
                yield name, entry
                yield from _nested_agents(entry, name, network_mounts, None, top)
            elif entry.is_dir():
                below = list(_nested_agents(entry, name, network_mounts, on_error, top))
                if not below or agent_files.has_agent_source(entry.iterdir(), is_file=_local_file(network_mounts, on_error)):
                    yield name, entry
                yield from below
        except OSError as exc:
            if on_error:
                on_error(exc)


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
    return (stock_etc_dir(), etc_dir()) if uses_home() else (stock_etc_dir(),)


def searched(rel: str | Path = "", roots: Iterable[Path] | None = None) -> str:
    """What a failed lookup read, for its error message: ``rel`` under each of
    ``roots`` (default: every layer that may hold ``rel``), lowest first,
    comma-separated."""
    return ", ".join(str(root / rel) for root in (_file_layers(rel) if roots is None else roots))


def find(rel: str | Path) -> Path | None:
    """The highest layer's file at ``rel``, including a zero-byte file."""
    return next((root / rel for root in reversed(_file_layers(rel)) if os.path.isfile(f"{root}/{rel}")), None)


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


def old_shape_layers() -> tuple[Path, ...]:
    """Each project `.js/` around the working directory still in the shape before `etc/`
    and `lib/`: a real directory `agents/`, `skills/`, `commands/` or
    `toolbox/` at its top. js does not read those."""
    return tuple(directory for directory in project_dirs()
                 if any((directory / name).is_dir() and not (directory / name).is_symlink()
                        for name in OLD_LAYER_DIRS))


def make_layer_links(layer: Path) -> list[str]:
    """Make each of ``layer``'s two links (`LAYER_LINKS`) whose name is free;
    the names of those made."""
    made = []
    for name, target in LAYER_LINKS:
        link = layer / name
        if os.path.lexists(link):
            continue
        try:
            link.symlink_to(target, target_is_directory=True)
        except FileExistsError:
            continue
        made.append(name)
    return made


def etc_dir() -> Path:
    """Configuration: `agents/`, `commands/`, `auth/`, `themes/`, the key
    bindings file, `custom/`, and the home's replacements of stock files (`find`)."""
    return home() / "etc"


def auth_dir() -> Path:
    """Credentials: `logins.toml` and `.env`."""
    return etc_dir() / "auth"


def global_env_file() -> Path:
    return auth_dir() / ".env"


def login_store_dir() -> Path:
    """Where `logins.toml` lives."""
    return auth_dir()


def models_cache_file() -> Path:
    """The model lists the logins' servers last reported (`js.logins`)."""
    return cache_root() / "models-cache.json"


def keybindings_file() -> Path:
    """The key bindings file (`js.keys`)."""
    return etc_dir() / "keybindings"


@lru_cache(maxsize=16)
def _in_home(home: Path, name: str) -> Path:
    """``home / name``: one Path for the places a turn asks for again and
    again, since a Path works out its text once."""
    return home / name


def var_dir() -> Path:
    """Everything js writes: `sessions/`, `log/`, `cache/`, `lib/`, `archive/`."""
    return _in_home(home(), "var")


def sessions_root() -> Path:
    return _in_home(home(), "var/sessions")


def archive_root() -> Path:
    """Rotation mirrors `var/sessions/` and `var/log/` here. Cleanup
    archives workspaces alongside them."""
    return _in_home(home(), "var/archive")


def var_lib_dir() -> Path:
    """State js keeps that belongs to no chat."""
    return var_dir() / "lib"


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
    return _in_home(home(), "var/log")


def schedule_logs_dir(home_dir: Path) -> Path:
    return home_dir / "var" / "log" / "schedule"


def kill_log_file() -> Path:
    """Where a killed command tree is logged when KILL_LOG_FILE is unset."""
    return logs_root() / "kill.log"


def cache_root() -> Path:
    return _in_home(home(), "var/cache")


def agent_cache_dir(agent_id: str) -> Path:
    """Agent ``agent_id``'s `latest.json` (for --last) and `run.lock`."""
    return cache_root() / "agents" / agent_slug(agent_id)


def jail_private_root() -> Path:
    """The private directories of the jails of running js processes."""
    return cache_root() / "jail"


def model_catalog_dir() -> Path:
    return _in_home(home(), "var/cache/modelsdotdev")


def model_catalog_db_path() -> Path:
    return _in_home(home(), "var/cache/modelsdotdev/modelsdotdev.sqlite")


def model_catalog_status_path() -> Path:
    return _in_home(home(), "var/cache/modelsdotdev/status.json")


def work_dir() -> Path:
    """The agents' workspaces: `home/<agent>/<chat>/` (`chat_work_dir`)."""
    return _in_home(home(), "home")


def tmp_root() -> Path:
    """js's scratch directory, swept of entries a day old (`js.home.sweep_tmp`)."""
    return _in_home(home(), "tmp")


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
# What the model has seen of each file (`js.toolkit.reads`).
READS_FILE = "reads.json"
IMAGES_DIR = "images"
TOOL_RESULTS_DIR = "tool-results"
COMPACTIONS_DIR = "compactions"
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


def subagent_run(agent: str, number: int) -> str:
    """The name in its parent chat's `AGENTS_DIR` of the ``number``-th run of
    subagent ``agent`` that chat started."""
    return f"{agent_slug(agent)}-{number:02d}"


def subagent_dir(parent_chat: Path, agent: str, number: int) -> Path:
    """Where the chat in ``parent_chat`` files that run."""
    return Path(parent_chat) / AGENTS_DIR / subagent_run(agent, number)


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
