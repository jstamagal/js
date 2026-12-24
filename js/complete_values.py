"""The values Tab offers for a `js` command line that change from one press to
the next: `python -m js.complete_values [--home DIR] [-C DIR] KIND [PREFIX]`
prints one candidate per line, for the scripts `js completions` writes.

    agents     the names `js --list-agents` shows
    models     provider/model, from the logins' cached model lists
    logins     the saved logins
    sessions   the chats of the project the directory is in
    presets    the settings.NAME.json and jsrc.NAME files a run here can load

The home is --home, else $JS_HOME, else ~/.js; -C is the directory the run is
for. PREFIX keeps the candidates that start with it; for presets it may be a
comma list, whose last name is completed.

js takes most of a second to start, so this imports nothing from js and works
on plain strings. What it needs of `js.paths` (the home, the project's layers,
isolation, the agent walk), `js.session_store` and `js.logins` is written again
here; tests/test_shell_completion.py holds the two to the same answers. A file
that cannot be read completes nothing."""

from __future__ import annotations

import os
import sys

# js.jail.NETWORK_FS: an agent link into one of these is named, never followed,
# so Tab does not hang on a box that is down.
NETWORK_FS = frozenset({
    "nfs", "nfs4", "cifs", "smb3", "smbfs", "sshfs", "fuse.sshfs", "fuse.rclone",
    "9p", "afs", "ceph", "glusterfs", "fuse.glusterfs", "davfs", "fuse.s3fs",
})
_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
RUN_KINDS = ("swarm", "bench")
SESSION_FILE = "session.jsonl"


def _parents(directory: str) -> list[str]:
    """``directory`` and every directory above it, nearest first."""
    found = [directory]
    while (above := os.path.dirname(directory)) != directory:
        found.append(directory := above)
    return found


def _read(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as stream:
        return stream.read()


# --- the project (js.paths) ---------------------------------------------------

def _submodule(marker: str) -> bool:
    try:
        lines = _read(marker).splitlines()
    except OSError:
        return False
    named = next((line[len("gitdir:"):].strip() for line in lines if line.startswith("gitdir:")), "")
    if not named:
        return False
    gitdir = os.path.realpath(os.path.join(os.path.dirname(marker), named))
    parts = gitdir.split("/")
    under = any(part == ".git" and (parts[i + 1] == "modules" or (
        parts[i + 1] == "worktrees" and parts[i + 3:i + 4] == ["modules"] and len(parts) > i + 4))
        for i, part in enumerate(parts[:-1]))
    return under and not os.path.isfile(os.path.join(gitdir, "commondir"))


def _git_root(here: str) -> str | None:
    found = None
    for directory in _parents(here):
        marker = os.path.join(directory, ".git")
        if os.path.exists(marker):
            found = found or directory
            if not (os.path.isfile(marker) and _submodule(marker)):
                return directory
    return found


def _tracked(marker: str) -> bool:
    import subprocess

    try:
        return subprocess.run([sys.executable, "-I", "-m", "js.jailed_git", os.path.dirname(marker), "ls-files",
                               "--error-unmatch", "--", os.path.basename(marker)], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class Place:
    """The home and the directory a command line is for."""

    def __init__(self, home: str, here: str) -> None:
        self.home, self.here = os.path.realpath(home), os.path.realpath(here)
        self.user = os.path.realpath(os.path.expanduser("~"))
        homes = [self.home, os.path.join(self.user, ".js")]
        try:
            import pwd

            homes.append(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".js"))
        except (ImportError, KeyError):
            pass
        self.homes = {os.path.realpath(path) for path in homes}
        self.root = _git_root(self.here)
        self.border = self._border()

    def _scanned(self) -> list[str]:
        found = []
        for directory in _parents(self.here):
            if directory == self.user:
                break
            if directory not in self.homes and os.path.realpath(os.path.join(directory, ".js")) not in self.homes:
                found.append(directory)
        return found

    def _border(self) -> str | None:
        """The directory an untracked `.isolate` borders at, or None."""
        for directory in self._scanned():
            for marker in (os.path.join(directory, ".isolate"), os.path.join(directory, ".js", ".isolate")):
                if os.path.exists(marker) and not _tracked(marker):
                    inside = self.root is None or directory in _below(self.root, self.here)
                    return directory if inside else self.root
        return None

    def layers(self) -> list[str]:
        """The home, unless isolated, then each project `.js/`, root first."""
        top = self.border or self.root
        if top is None:
            holders = [directory for directory in self._scanned() if os.path.isdir(os.path.join(directory, ".js"))]
            top = holders[-1] if holders else None
        found = [self.home] if self.border is None else []
        for directory in _below(top, self.here) if top is not None else []:
            layer = os.path.join(directory, ".js")
            if os.path.isdir(layer) and os.path.realpath(layer) not in self.homes:
                found.append(layer)
        return found

    def namespace(self) -> str:
        """The directory the project's chats are filed under."""
        root = self.root or self.border
        if root == self.user:
            return self.border or self.here
        return root or self.here


def _below(top: str, here: str) -> list[str]:
    """Every directory from ``top`` down to ``here``."""
    chain = _parents(here)
    return chain[chain.index(top)::-1] if top in chain else [top]


# --- agents (js.paths.walk_agent_dirs) ----------------------------------------

def _network_mounts() -> set[str]:
    def plain(text: str) -> str:
        for code, char in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
            text = text.replace(code, char)
        return text

    network, automounts = set(), set()
    try:
        for line in _read("/proc/self/mountinfo").splitlines():
            left, _, right = line.partition(" - ")
            fields, tail = left.split(), right.split()
            if len(fields) > 4 and tail:
                (network if tail[0] in NETWORK_FS else automounts if tail[0] == "autofs" else set()).add(
                    plain(fields[4]))
        if automounts:
            for line in _read("/etc/fstab").splitlines():
                fields = line.split()
                if len(fields) > 2 and fields[2] in NETWORK_FS and plain(fields[1]) in automounts:
                    network.add(plain(fields[1]))
    except OSError:
        pass
    return network


class _Agents:
    def __init__(self) -> None:
        self.network = _network_mounts()

    def resolve(self, path: str) -> str | None:
        """``path`` with its links followed, or None when it leads into a
        network mount, which is found out without touching the mount."""
        if not self.network:
            return os.path.realpath(path)
        done, pending, links = "/", [part for part in path.split("/") if part][::-1], 0
        while pending:
            part = pending.pop()
            if part in ("", "."):
                continue
            if part == "..":
                done = os.path.dirname(done)
                continue
            step = os.path.join(done, part)
            if step in self.network:
                return None
            try:
                target = os.readlink(step)
            except OSError:
                done = step
                continue
            links += 1
            if links > 40:
                return step
            if target.startswith("/"):
                done = "/"
            pending += target.split("/")[::-1]
        return done

    def _is_source(self, entry: os.DirEntry) -> bool:
        """An agent file, by its name (js.agent_files.has_agent_source)."""
        stem, suffix = os.path.splitext(entry.name)
        zero = stem == "00" or stem.startswith(("00-", "00_"))
        if entry.name != "agent.yaml" and not (zero and suffix in (".yaml", ".md")):
            if suffix != ".md":
                return False
            number, _, rest = stem.replace("_", "-", 1).partition("-")
            last = stem.replace("_", "-").rpartition("-")[2]
            if last not in ("prompt", "env", "benchmark") and stem not in ("user", "agent") and not (
                    number.isdecimal() and rest in ("user", "agent")):
                return False
        if not entry.is_symlink():
            return entry.is_file()
        found = self.resolve(entry.path)
        return found is not None and os.path.isfile(found)

    def walk(self, directory: str, prefix: str = "", above: frozenset[str] = frozenset()) -> list[str]:
        """The agents in ``directory``, which is resolved and on no network mount."""
        if directory in above:
            return []
        try:
            with os.scandir(directory) as listing:
                entries = list(listing)
        except OSError:
            return []
        source = any(self._is_source(entry) for entry in entries)
        found = [prefix] if "/" in prefix and source else []
        below: list[str] = []
        for entry in entries:
            if not entry.name or not _NAME_CHARS.issuperset(entry.name):
                continue
            name, linked = f"{prefix}/{entry.name}" if prefix else entry.name, entry.is_symlink()
            if not linked and not entry.is_dir():
                continue
            real = self.resolve(entry.path)
            if not prefix and linked:
                below.append(name)
            if real is not None and os.path.isdir(real):
                below += self.walk(real, name, above | {directory})
        # A top-level directory is an agent unless it only groups agents.
        if prefix and "/" not in prefix and (source or not below):
            found.append(prefix)
        return found + below


def agents(place: Place) -> list[str]:
    stock = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "defaults", "etc", "agents")
    walker, found = _Agents(), []
    for root in (stock, *(os.path.join(layer, "etc", "agents") for layer in place.layers())):
        real = walker.resolve(root)
        if real is not None:
            found += walker.walk(real)
    return found


# --- the home's files ---------------------------------------------------------

def models(place: Place) -> list[str]:
    import json

    cache = json.loads(_read(os.path.join(place.home, "var", "cache", "models-cache.json")))
    found = []
    for provider, record in cache.items():
        listed = record.get("models") if isinstance(record, dict) else record
        if isinstance(listed, list):
            found += [f"{provider}/{model}" for model in listed]
    return found


def logins(place: Place) -> list[str]:
    import tomllib

    saved = tomllib.loads(_read(os.path.join(place.home, "etc", "auth", "logins.toml")))
    return [name for name, login in saved.items() if isinstance(login, dict)]


def presets(place: Place) -> list[str]:
    found = []
    for layer in place.layers():
        for name in os.listdir(layer) if os.path.isdir(layer) else ():
            if name.startswith("settings.") and name.endswith(".json"):
                found.append(name[len("settings."):-len(".json")])
            elif name.startswith("jsrc."):
                found.append(name[len("jsrc."):])
    # settings.json is the layer's own file, and *.local its uncommitted half.
    return [name for name in found if name not in ("", "local")]


def sessions(place: Place) -> list[str]:
    """The project's chats, live or rotated (js.session_store.chats_in): each
    by its name, a member of a swarm or bench run as RUN/MEMBER."""
    slug = place.namespace().replace("/", "-").replace("_", "-")
    live = os.path.join(place.home, "var", "sessions", slug)
    archive = os.path.join(place.home, "var", "archive", "sessions", slug)

    def held(name: str) -> bool:
        record = os.path.join(name, SESSION_FILE)
        return (os.path.isfile(os.path.join(live, record))
                or os.path.isfile(os.path.join(archive, record + ".xz"))
                or os.path.isfile(os.path.join(archive, record + ".gz")))

    def children(name: str) -> set[str]:
        found = set()
        for side in (live, archive):
            try:
                with os.scandir(os.path.join(side, name)) as listing:
                    found.update(entry.name for entry in listing if not entry.name.startswith(".")
                                 and entry.is_dir(follow_symlinks=False))
            except OSError:
                continue
        return found

    found = []
    for chat in children(""):
        if held(chat):
            found.append(chat)
        elif chat.partition("-")[0] in RUN_KINDS:
            found += [member for name in children(chat) if held(member := f"{chat}/{name}")]
    return found


KINDS = {"agents": agents, "models": models, "logins": logins, "sessions": sessions, "presets": presets}


def values(kind: str, prefix: str = "", *, home: str = "", cd: str = "") -> list[str]:
    """The candidates of ``kind`` that start with ``prefix``, sorted."""
    def directory(typed: str) -> str:
        # As typed on the line being completed, which no shell has expanded yet.
        return os.path.abspath(os.path.expanduser(os.path.expandvars(typed)))

    home = directory(home) if home else os.path.expanduser(os.environ.get("JS_HOME") or "~/.js")
    before, comma, last = prefix.rpartition(",") if kind == "presets" else ("", "", prefix)
    try:
        found = KINDS[kind](Place(home, directory(cd) if cd else os.getcwd()))
    except (OSError, ValueError, AttributeError):
        return []
    return [before + comma + name for name in sorted(set(found)) if name.startswith(last) and name.isprintable()]


def main(argv: list[str]) -> int:
    given = {"--home": "", "-C": ""}
    while len(argv) > 1 and argv[0] in given:
        given[argv[0]] = argv[1]
        argv = argv[2:]
    if not argv or argv[0] not in KINDS:
        sys.stderr.write(f"usage: python -m js.complete_values [--home DIR] [-C DIR] {{{','.join(KINDS)}}} [PREFIX]\n")
        return 2
    found = values(argv[0], argv[1] if len(argv) > 1 else "", home=given["--home"], cd=given["-C"])
    sys.stdout.write("".join(name + "\n" for name in found))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
