"""Every location js keeps outside a project, and nothing else.

One home: `--home DIR`, else `$JS_HOME`, else `~/.js/`. Startup resolves it
once to an absolute directory. Project `.js/` directories (jsrc, jsrc.local,
agents, skills, commands, toolbox, JS.md) stay with their project: each one
from the project root (`project_root`) down to the working directory is a
layer over the home, the nearest winning. A `.isolate` marker is a border: no
layer above it is read, the home included (`isolation`).

`ensure_home()` creates every directory of the layout on each start, so the
whole structure is always there:

    ~/.js/
      jsrc           operator overrides; /save writes session changes
      JS.md  tools.yaml   files; not created, only read
      agents/  skills/  commands/  toolbox/  custom/
      auth/          logins.toml and .env
      config/        themes/ and the keybindings file
      sessions/      every chat, filed by its project (`project_namespace`),
                     and history.jsonl, the prompt history
      state/         commit backups, kernel output, the jail's private
                     directories, each agent's latest.json and run.lock
      logs/          logs that belong to no chat
      cache/         what js can rebuild exactly; cache/tmp is scratch,
                     entries older than TMP_AGE_MAX are cleared on start
      work/          work/<agent>/<chat>/, the workspace a chat's agent is given
      worktrees/  plans/  probes/

One chat is one directory, `sessions/<project>/<chat>/` (`chat_dir`):

    session.jsonl  session.txt  screen.log  debug.log
    undo/          copies of files as they were before an edit (`undo_copy_path`)
    images/        the images the chat sent, hard links of `shared_image_path`
    tool-results/  results too large to inline
    agents/<name>-NN/   each subagent the chat started, the same shape

`archive/` is not part of it: `js rotate` makes it, a mirror of the paths
above holding the files it compressed (`archive_root`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import agent_files

_ROOT = Path(os.path.realpath(__file__)).parent.parent
_HOME: Path | None = None
# Whether the command line named the home with --home.
_HOME_NAMED = False
_PROJECT_SCOPES = frozenset({"agents", "skills", "commands", "toolbox", "jsrc", "jsrc.local", "tools.yaml"})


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
    """Whether the `.git` file ``marker`` is a submodule's: its gitdir sits in
    another repository's `.git/modules/`. A worktree's `.git` file points into
    `.git/worktrees/` and is a root of its own."""
    try:
        text = marker.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    line = next((row for row in text.splitlines() if row.startswith("gitdir:")), "")
    if not line:
        return False
    parts = (marker.parent / line[len("gitdir:"):].strip()).resolve(strict=False).parts
    return any(parts[i:i + 2] == (".git", "modules") for i in range(len(parts) - 1))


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


def _home_layers() -> set[Path]:
    return {home().resolve(strict=False), default_home().resolve(strict=False)}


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
    at the nearest existing project `.js/`, and --no-isolate ignores every
    marker."""
    if _ISOLATE is False:
        return None
    current = (cwd or Path.cwd()).resolve(strict=False)
    root = _git_root(current)
    scanned = _scanned(current)
    if _ISOLATE:
        inside = scanned if root is None else tuple(d for d in scanned if d.is_relative_to(root))
        nearest = next((directory for directory in inside if (directory / ".js").is_dir()), None)
        return None if nearest is None else Isolation(nearest, None)
    for directory in scanned:
        marker = _marker_in(directory)
        if marker is None:
            continue
        if root is not None and not directory.is_relative_to(root):
            return Isolation(root, marker)
        return Isolation(directory, marker)
    return None


def uses_home(cwd: Path | None = None) -> bool:
    """Whether a run started in ``cwd`` reads the home's setup: false under isolation."""
    return isolation(cwd) is None


def project_chain(cwd: Path | None = None) -> tuple[Path, ...]:
    """Every directory from the project root down to ``cwd`` (default: here),
    root first. Empty outside any repository and any border. Under isolation
    it starts at the border directory."""
    current = (cwd or Path.cwd()).resolve(strict=False)
    found = isolation(current)
    if found is not None:
        return _chain_from(found.directory, current)
    root = _git_root(current)
    return () if root is None else _chain_from(root, current)


def project_dirs(cwd: Path | None = None) -> tuple[Path, ...]:
    """Each project `.js/` from the root down to ``cwd``, lowest first, that
    exists. A `.js/` that is the home (or, under another profile, the
    operator's `~/.js`) is the global layer, never a project one."""
    skip = _home_layers()
    found = []
    for directory in project_chain(cwd):
        candidate = directory / ".js"
        if candidate.is_dir() and candidate.resolve(strict=False) not in skip:
            found.append(candidate)
    return tuple(found)


def project_skill_dirs(cwd: Path | None = None) -> tuple[tuple[Path, ...], ...]:
    """Each project directory's skill roots, root first: its cross-client
    `.agents/skills`, then its `.js/skills`. `$HOME/.agents/skills` is the
    shared global root (`shared_skills_dir`), so a chain through `$HOME`
    leaves it out."""
    setup = {directory.parent: directory for directory in project_dirs(cwd)}
    user = user_home().resolve(strict=False)
    layers_found = []
    for directory in project_chain(cwd):
        roots = [] if directory == user else [directory / ".agents" / "skills"]
        if directory in setup:
            roots.append(setup[directory] / "skills")
        if roots:
            layers_found.append(tuple(roots))
    return tuple(layers_found)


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
    project `.js/agents` from the root down to ``cwd``."""
    homes = (global_agents_dir(),) if uses_home(cwd) else ()
    return (defaults_dir() / "agents", *homes,
            *(directory / "agents" for directory in project_dirs(cwd)))


_AGENT_COMPONENT = re.compile(r"[A-Za-z0-9_-]+")


def validate_agent_id(agent_id: str) -> str:
    if not isinstance(agent_id, str) or not all(_AGENT_COMPONENT.fullmatch(part) for part in agent_id.split(":")):
        from . import messages as msgs

        raise ValueError(msgs.CONFIG_AGENT_ID_MUST_CONTAIN_ONLY_LETTERS_NUMBERS)
    return agent_id


def agent_path(agent_id: str) -> Path:
    """The prompt directory relative to an agent root, e.g. meta/creator."""
    return Path(*validate_agent_id(agent_id).split(":"))


def agent_dirs(agent_id: str, roots: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    """Agent ``agent_id``'s directory in the highest of ``roots`` (default
    `agent_roots()`) that has one, as a one-entry tuple: a nearer agent
    directory replaces a lower one whole. Every candidate when none has one.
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
                if ":" not in agent_id or agent_files.has_agent_source(entries):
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


def _links_into_network_mount(link: Path) -> bool:
    """Whether ``link`` points under a network filesystem's mount, told from
    the link and the mount table, with the target left untouched: a host that
    is asleep behind such a mount stalls whatever reads through it."""
    from . import jail

    target = os.path.normpath(os.path.join(link.parent, os.readlink(link)))
    return any(target == str(mount.point) or target.startswith(str(mount.point).rstrip("/") + "/")
               for mount in jail._mounts() if mount.fstype in jail.NETWORK_FS)


def walk_agent_dirs(root: Path, *, on_error: Callable[[OSError], None] | None = None) -> Iterator[tuple[str, Path]]:
    """Discover flat agents and nested agents with source files, the same test
    `agent_dirs` applies. Every top-level entry that is a directory or a
    symlink is an agent; a top-level symlink is yielded before its target is
    touched, and a failure to list that target is silent, so an unreachable
    mount keeps its agent; one that points into a network mount is not read
    through at all. Directory symlinks are followed below that, through the
    link's own path; a directory already on the current descent is not
    entered again."""
    def visit(directory: Path, prefix: str, ancestors: frozenset[tuple[int, int]],
              report: Callable[[OSError], None] | None) -> Iterator[tuple[str, Path]]:
        try:
            status = directory.stat()
            identity = (status.st_dev, status.st_ino)
            if identity in ancestors:
                return
            entries = sorted(directory.iterdir())
            if ":" in prefix and agent_files.has_agent_source(entries):
                yield prefix, directory
        except OSError as exc:
            if report:
                report(exc)
            return
        ancestors |= {identity}
        for entry in entries:
            if not _AGENT_COMPONENT.fullmatch(entry.name):
                continue
            agent_id = f"{prefix}:{entry.name}" if prefix else entry.name
            try:
                if not prefix and entry.is_symlink():
                    yield agent_id, entry
                    if not _links_into_network_mount(entry):
                        yield from visit(entry, agent_id, ancestors, None)
                elif entry.is_dir():
                    if not prefix:
                        yield agent_id, entry
                    yield from visit(entry, agent_id, ancestors, on_error)
            except OSError as exc:
                if on_error:
                    on_error(exc)

    if root.is_dir():
        yield from visit(root, "", frozenset(), on_error)


def agent_names(roots: tuple[Path, ...] | None = None) -> list[str]:
    """Sorted qualified agent names across the selected roots."""
    return sorted({name for root in (agent_roots() if roots is None else roots)
                   for name, directory in walk_agent_dirs(root) if not directory.is_symlink() or directory.is_dir()})


def _file_layers(rel: str | Path) -> tuple[Path, ...]:
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"setup path must be relative: {rel}")
    roots = layers()
    if path.parts and path.parts[0] in _PROJECT_SCOPES:
        return roots
    return roots[:2] if uses_home() else roots[:1]


def searched(rel: str | Path = "", roots: Iterable[Path] | None = None) -> str:
    """What a failed lookup read, for its error message: ``rel`` under each of
    ``roots`` (default: every layer that may hold ``rel``), lowest first,
    comma-separated."""
    return ", ".join(str(root / rel) for root in (_file_layers(rel) if roots is None else roots))


# `find` of a path outside the project scopes, by the path, the stock and home
# directories, the start directory, --isolate and the modification time of the
# home directory that would hold it. The stock copy never changes under a run,
# so a file the home gains or loses changes the key.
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
        selected = str(home())
        try:
            changed = os.stat(os.path.dirname(os.path.join(selected, text))).st_mtime_ns
        except OSError:
            changed = None
        key = (text, str(defaults_dir()), selected, os.getcwd(), _ISOLATE, changed)
        # Read once: another thread may clear the cache between a store and a lookup.
        try:
            return _FOUND[key]
        except KeyError:
            pass
        path = Path(text)
        found = next((root / path for root in reversed(_file_layers(path)) if (root / path).is_file()), None)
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
    return home() / "jsrc"


def save_config_file(cwd: Path | None = None) -> Path:
    """The jsrc `/save` writes: the home's, or under isolation the border
    layer's, the topmost layer the run reads."""
    found = isolation(cwd)
    return global_config_file() if found is None else found.layer / "jsrc"


def legacy_global_config_file() -> Path:
    """Pre-jsrc TOML config path, kept only for `js --migrate-config`."""
    return home() / "config.toml"


def global_agents_dir() -> Path:
    return home() / "agents"


def global_skills_dir() -> Path:
    return home() / "skills"


def shared_skills_dir() -> Path:
    """Cross-client skills: ~/.agents/skills, isolated inside a custom profile."""
    if custom_home():
        return home() / ".agents" / "skills"
    return user_home() / ".agents" / "skills"


def global_commands_dir() -> Path:
    """`~/.js/commands`: each NAME.md is the command /NAME."""
    return home() / "commands"


def global_toolbox_dir() -> Path:
    return home() / "toolbox"


def tools_config_file() -> Path:
    return home() / "tools.yaml"


def auth_dir() -> Path:
    """Credentials: `logins.toml` and `.env`."""
    return home() / "auth"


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


def config_dir() -> Path:
    """`themes/` and the key bindings file."""
    return home() / "config"


def keybindings_file() -> Path:
    """The key bindings file (`js.keys`)."""
    return config_dir() / "keybindings"


def sessions_root() -> Path:
    return home() / "sessions"


def archive_root() -> Path:
    """Where rotated files live (`js.archive`): the home's own layout,
    mirrored, one compressed file per original. Made by the first rotation,
    not by `ensure_home()`."""
    return home() / "archive"


def state_root() -> Path:
    return home() / "state"


def kernel_state_root() -> Path:
    """Per-kernel artifact directories: rich output images and kernel.log."""
    return state_root() / "kernel"


def commit_backups_dir() -> Path:
    return state_root() / "commit-backups"


def prompt_history_file() -> Path:
    """Every prompt sent at a REPL prompt, from every run (`js.prompt_history`)."""
    return sessions_root() / "history.jsonl"


def logs_root() -> Path:
    """Logs that belong to no chat: an unsaved run's, and js's own."""
    return home() / "logs"


def transcript_root() -> Path:
    """The screen logs of runs that save no chat."""
    return logs_root() / "transcript"


def cache_root() -> Path:
    return home() / "cache"


def locks_dir() -> Path:
    """Lock files: none sits in or beside a chat directory."""
    return cache_root() / "locks"


def lock_file(target: Path, purpose: str) -> Path:
    """The lock file for ``purpose`` on ``target``: under `locks_dir()`, at
    ``target``'s path relative to the home (or its absolute path outside it),
    named for the purpose."""
    absolute = Path(os.path.abspath(target))
    try:
        relative = absolute.relative_to(home())
    except ValueError:
        relative = Path("@", *absolute.parts[1:])
    return locks_dir() / relative.parent / f"{relative.name}.{purpose}.lock"


def model_catalog_dir() -> Path:
    return cache_root() / "modelsdotdev"


def model_catalog_db_path() -> Path:
    return model_catalog_dir() / "modelsdotdev.sqlite"


def model_catalog_status_path() -> Path:
    return model_catalog_dir() / "status.json"


def work_dir() -> Path:
    return home() / "work"


def notes_dir() -> Path:
    """Where `:n` notes and `:w` buffer saves go."""
    return work_dir() / "notes"


def tmp_root() -> Path:
    """js's scratch directory, swept of entries a day old (`js.home.sweep_tmp`)."""
    return cache_root() / "tmp"


def tmp_dir() -> Path:
    """js's scratch directory, created on demand."""
    path = tmp_root()
    path.mkdir(parents=True, exist_ok=True)
    return path


def plans_dir() -> Path:
    return home() / "plans"


def probes_dir() -> Path:
    return home() / "probes"


def browser_probes_dir() -> Path:
    return probes_dir() / "browser"


def terminal_snapshots_dir() -> Path:
    return probes_dir() / "terminal"


def layout_dirs() -> tuple[Path, ...]:
    """The directories `ensure_home()` creates, in the order the layout lists them."""
    return (
        global_agents_dir(),
        global_skills_dir(),
        global_commands_dir(),
        global_toolbox_dir(),
        home() / "custom",
        auth_dir(),
        config_dir(),
        sessions_root(),
        state_root(),
        logs_root(),
        cache_root(),
        tmp_root(),
        work_dir(),
        home() / "worktrees",
        plans_dir(),
        probes_dir(),
    )


def ensure_home() -> None:
    """Create every directory of the layout that is missing."""
    for directory in layout_dirs():
        directory.mkdir(parents=True, exist_ok=True)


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
AGENTS_DIR = "agents"

# The kinds a chat's name starts with: `js -p`, the REPL, piped stdin, a
# subagent run with no parent chat, and a swarm run.
CHAT_KINDS = ("prompt", "repl", "pipe", "task", "swarm")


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
    ``parent_chat`` lives. A `:` of a nested agent's name becomes `-`."""
    return Path(parent_chat) / AGENTS_DIR / f"{agent.replace(':', '-')}-{number:02d}"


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


def chat_work_dir(agent: str, chat_name: str) -> Path:
    """The workspace js gives agent ``agent`` in chat ``chat_name`` (the
    chat's name under its project, subagent path included)."""
    return work_dir() / agent.replace(":", "-") / chat_name


def file_stamp(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """A file's size and modification time, the pair a cache of what was read
    from it is keyed by; None when it cannot be statted."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return info.st_size, info.st_mtime_ns
