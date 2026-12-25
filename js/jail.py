"""`js -C DIR`: the jail that keeps the agent's tools inside DIR.

Under `-C`:

- every command a tool starts (shell, kernel, terminal, a browser) runs
  under bubblewrap. The system is read-only: the host's whole / in the `full`
  root view, only the `JAIL_SYSTEM_DIRS` entries of / in
  the `system` view (`JAIL_ROOT`, by default the model's `MODEL_POLICY`
  jail_root, `root_view`). `/home` and the operator's home
  are empty tmpfs mounts, and so is `/run/user`; a file made in a home
  outside `_PROGRAM_DIRS` is refused, for it would be gone with the command
  (`_refuse_lost`). A network filesystem
  mount shows as an empty directory: its parent gets the tmpfs and the
  parent's other entries are bound back, so nothing is mounted on the
  network mount itself (a dead server would stall that). The jail's `/tmp` and `~/.js/tmp` are directories private
  to this js process. DIR is bound read-write at its real path. The PATH
  directories, rustup's toolchains and the kernel's interpreter under a hidden
  tree or the host's `/tmp`, the `JAIL_BIND` entries and the `/jail add`
  binds are bound back, but nothing that a link in DIR leads to: a command
  can have made the link.
  Each `JAIL_HIDE` path (~/.js, ~/.ssh and the like) those binds would show
  is mounted empty, so a jail rooted at $HOME still shows no keys. The
  writable directories above such a path are mounts too, so that no command
  renames one and leaves the path open to the next. The
  network is shared, so a TCP listener on the host is reachable. The commands
  have one pid namespace (`Jail.hold`): they see and stop each other's
  processes and none of the host's, and what is left of them ends with js. The
  operator's session keyring is not theirs (`_SOCKET_GUARD`).
- no jailed command reaches a host daemon that would act for it outside the
  jail: each runs in a Landlock domain (`_SOCKET_GUARD`) that refuses to
  connect it to the `DAEMON_SOCKETS` (docker, containerd, podman, libvirt,
  incus, lxd), to any unix socket inside a `JAIL_BIND` or `/jail add` bind
  made outside the jail, and to any abstract unix socket made outside the jail
  (an X11 display, an ICE session). bwrap's no_new_privs stops sudo, pkexec
  and every setuid program.
- the file tools resolve every path and refuse one outside DIR and the bound
  paths (`confine`), and what they then open or change follows no link put
  there since (`JailPath`). Their results name the jail's /tmp and ~/.js/tmp as the
  jail shows them, not the private directory behind them (`shown`).
- what configures the run from inside DIR is not the jailed agent's to
  change: each setup layer js reads there (a project `.js/`, with its
  settings.json, jsrc,
  hooks, agents and tools.yaml) is bound read-only on top of DIR
  (`Jail.guarded`), unless a `JAIL_BIND` or `/jail add` entry opens it.
- no file in DIR opens the jail, since an earlier jailed run can have left it
  there (`distrust`): the settings marked ``host`` come from outside DIR, and
  what a jsrc or a prompt there runs, runs in the jail.
- what js reads by name for the model (a skill, an agent, AGENTS.md, an
  attachment) it does not read through a link in DIR that leads out (`named`).

The stock jail is process-wide; assemblies can scope their own jail state.
The operator's own `exec` commands (js/hookexec.py) are not tools and run on
the host.
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import functools
import itertools
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import cache, cached_property
from pathlib import Path
from typing import NamedTuple

from . import messages as msgs, model_policy, paranoid, paths, settings as _settings

# Filesystem types whose mounts are hidden in the jail. `find /` over an NFS
# home is the sweep the jail exists to stop.
NETWORK_FS = frozenset({
    "nfs", "nfs4", "cifs", "smb3", "smbfs", "sshfs", "fuse.sshfs", "fuse.rclone",
    "9p", "afs", "ceph", "glusterfs", "fuse.glusterfs", "davfs", "fuse.s3fs",
})

# Runs the jailed command with SIGINT ignored in bwrap itself. The kernel tool
# interrupts a cell by sending SIGINT to the kernel's process group, which
# includes bwrap; bwrap would die of it and take the kernel with it. ipykernel
# installs its own SIGINT handler around each cell, so the cell still gets it.
_IGNORE_SIGINT = 'trap "" INT; '
# A terminal's ^C and ^\ go to its whole foreground process group: bwrap's
# monitor too, and its death takes the command with it (--die-with-parent).
# The monitor ignores them; `_SOCKET_GUARD --tty` gives the command back the
# default action before it starts, so they are the command's to handle.
_TTY_SIGNALS_TO_COMMAND = 'trap "" INT QUIT; '

# The jail's user and pid namespace (`Jail.hold`), open at the numbers that
# the shell before bwrap gives them, or `start` without a shell.
_JOINED = ["--userns", "8", "--pidns", "9"]

# Sockets of root daemons that run, for whoever connects, a container or a VM
# outside the jail: root on the host. No jailed command may connect to one,
# whatever DIR, JAIL_BIND and JAIL_HIDE show (`_SOCKET_GUARD`).
DAEMON_SOCKETS = (
    "/run/docker.sock", "/var/run/docker.sock", "/run/docker", "/run/containerd",
    "/run/podman", "/run/libvirt", "/var/run/libvirt", "/run/incus",
    "/var/lib/incus/unix.socket", "/var/lib/incus/unix.socket.user",
    "/var/lib/lxd/unix.socket", "/var/snap/lxd/common/lxd/unix.socket",
)

# Runs inside the jail, after bwrap's mounts (a Landlock domain that handles
# a filesystem right may not mount), and execs the command in a Landlock
# domain that keeps it from host daemons. The network namespace stays the
# host's, so this, not a mount, is what stands between them:
# - LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET: no connecting to an abstract unix
#   socket made outside the domain (an X11 display, an ICE session).
# - LANDLOCK_ACCESS_FS_RESOLVE_UNIX: no connecting to a path unix socket made
#   outside the domain, except beneath a granted path. Granted: every entry
#   of each directory on the way to a denied path but that way itself, and
#   the allowed paths. Its arguments are the denied paths, `--allow`, the
#   allowed paths, `--`, the command. Rules hold inodes, so a socket the
#   daemon makes again later is denied too.
# - LANDLOCK_ACCESS_FS_REFER: handled and granted on / alone, since Landlock
#   denies reparenting (a rename or link into another directory: EXDEV) by default.
# Sockets a jailed process makes stay reachable inside its own domain.
# Where the kernel lacks either, the command does not run.
# First the guard joins an empty session keyring, for the one inherited holds the
# operator's keys. Where keyctl is refused altogether (EPERM, EACCES, ENOSYS)
# the command cannot read a key either.
_SOCKET_GUARD = """\
import ctypes, os, struct, sys
args = sys.argv[1:]
tty = args[:1] == ["--tty"]
if tty:
    args = args[1:]
cut, end = args.index("--allow"), args.index("--")
deny, allow, argv = set(args[:cut]), args[cut + 1:end], args[end + 1:]
c = ctypes.CDLL(None, use_errno=True)
L = ctypes.c_long
RESOLVE_UNIX, REFER = 1 << 16, 1 << 13

def fail(call):
    sys.exit("js: the jail cannot keep commands from the host's unix sockets: " + call + ": "
             + os.strerror(ctypes.get_errno()) + " (it needs Landlock ABI 9 or later)")

if c.syscall(L(KEYCTL), L(1), None) < 0 and ctypes.get_errno() not in (1, 13, 38):
    sys.exit("js: the jail cannot keep commands from the operator's keys: " + os.strerror(ctypes.get_errno()))
attr = struct.pack("=QQQ", RESOLVE_UNIX | REFER, 0, 1)
ruleset = c.syscall(L(444), attr, L(len(attr)), L(0))
if ruleset < 0:
    fail("landlock_create_ruleset")

def grant(path, access=RESOLVE_UNIX):
    try:
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    except OSError:
        return
    c.syscall(L(445), L(ruleset), L(1), struct.pack("=Qi", access, fd), L(0))
    os.close(fd)

way = set()
for path in deny:
    while path != "/":
        path = os.path.dirname(path)
        way.add(path)
for directory in way:
    try:
        entries = os.scandir(directory)
    except OSError:
        continue
    for entry in entries:
        path = entry.path
        if path not in way and path not in deny and not entry.is_symlink():
            grant(path)
for path in allow:
    if path not in way:
        grant(path)
grant("/", REFER)
if c.prctl(38, L(1), L(0), L(0), L(0)) or c.syscall(L(446), L(ruleset), L(0)):
    fail("landlock_restrict_self")
os.close(ruleset)
if tty:
    import signal
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
try:
    os.execvp(argv[0], argv)
except OSError as exc:
    sys.stderr.write("js: " + argv[0] + ": " + exc.strerror + "\\n")
    os._exit(127)
""".replace("KEYCTL", "250" if os.uname().machine == "x86_64" else "219")


class JailError(Exception):
    """A path the jail does not let a tool reach. The message is one line."""


class Refusal(str):
    """A tool result that reports a JailError. Retrying the call cannot change
    it, so the runtime gives it no retry count."""


@dataclass(frozen=True)
class Bind:
    path: Path
    rw: bool = False

    def spec(self) -> str:
        return f"{self.path}:rw" if self.rw else str(self.path)


def spelled_out(text: str) -> str:
    """The path ``text`` names, absolute or starting with ``~``; "" for any other."""
    path = os.path.expanduser(text)
    return os.path.abspath(path) if os.path.isabs(path) else ""


def parse_bind(spec: str) -> Bind:
    """``path``, ``path:ro`` or ``path:rw``. The path is absolute or starts
    with ``~``. Raises ValueError."""
    given = str(spec).strip()
    text = given.removesuffix(":rw").removesuffix(":ro")
    if not text:
        raise ValueError(msgs.JAIL_SETTING_EMPTY_BIND.format(spec=spec))
    path = spelled_out(text)
    if not path:
        raise ValueError(msgs.JAIL_SETTING_BIND_PATH_MUST_BE_ABSOLUTE_OR_START.format(spec=spec))
    return Bind(Path(path), given.endswith(":rw"))


def parse_binds(specs) -> list[Bind]:
    """The `JAIL_BIND` setting's value as binds. Raises ValueError."""
    if not isinstance(specs, (list, tuple)):
        raise ValueError(msgs.JAIL_SETTING_JAIL_BIND_IS_A_JSON_LIST_OF.format())
    return [parse_bind(item) for item in specs]


def parse_hide(spec: str) -> Path:
    """One `JAIL_HIDE` entry: a path, absolute or starting with ``~``.
    Raises ValueError."""
    path = spelled_out(str(spec).strip())
    if not path:
        raise ValueError(msgs.JAIL_SETTING_HIDE_PATH_MUST_BE_ABSOLUTE_OR_START.format(spec=spec))
    return Path(path)


def parse_hides(specs) -> list[Path]:
    """The `JAIL_HIDE` setting's value as paths. Raises ValueError."""
    if not isinstance(specs, (list, tuple)):
        raise ValueError(msgs.JAIL_SETTING_JAIL_HIDE_IS_A_JSON_LIST_OF.format())
    return [parse_hide(item) for item in specs]


def real_path(path: Path) -> Path:
    """``path`` with symlinks resolved, as far as it can be."""
    return Path(os.path.realpath(path))


# The plan of a jail compares paths by the hundred, so from here on one is a
# string, absolute and as `Path` writes it, and a set of trees is a tuple of
# prefixes.

def _trees(paths: Iterable[str]) -> tuple[str, ...]:
    """Each of ``paths`` as what every path below it starts with."""
    return tuple([path if path == "/" else f"{path}/" for path in paths])


def _in(path: str | Path, trees: tuple[str, ...]) -> bool:
    """Whether ``path`` is one of ``trees`` or lies below one."""
    return f"{path}/".startswith(trees)


def _below(path: str, trees: tuple[str, ...]) -> bool:
    """Whether ``path`` lies below one of ``trees``."""
    return path.startswith(trees) and path != "/"


def _under(path: str, root: str) -> bool:
    """Whether ``path`` is ``root`` or lies below it."""
    return f"{path}/".startswith(root if root == "/" else f"{root}/")


def _parts(path: str) -> list[str]:
    """The names in ``path``, `..` among them."""
    return [part for part in path.split("/") if part and part != "."]


def _depth(path: str) -> int:
    return f"/{path.strip('/')}".rstrip("/").count("/")


def _moved(path: str, root: str, at: str) -> str:
    """Where ``path``, which is or lies below ``root``, is when ``root`` is at ``at``."""
    below = path[len(root):].strip("/")
    return os.path.join(at, below) if below else at


class JailPath(Path):
    """A path as `Jail.confine` gives it. A jailed program can put a link in its
    place, or in that of a folder above it, once `confine` has looked, so what
    a tool opens or makes by it is reached through none (`pinned`)."""

    def open(self, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        return open(self, mode, buffering, encoding, errors, newline, opener=lambda _name, flags: opener(self, flags))

    def mkdir(self, mode=0o777, parents=False, exist_ok=False):
        if parents and not self.parent.is_dir():
            self.parent.mkdir(parents=True, exist_ok=True)
        with pinned(self) as path:
            path.mkdir(mode, exist_ok=exist_ok)


@contextlib.contextmanager
def pinned(path: Path) -> Iterator[Path]:
    """``path`` to make, move or remove by name: a `JailPath` as its name in its
    folder, reached through no link and held open. The name can be a link."""
    if not isinstance(path, JailPath):
        yield path
        return
    how = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    folder = os.open("/", how)
    try:
        for part in path.parts[1:-1]:
            above, folder = folder, os.open(part, how, dir_fd=folder)
            os.close(above)
        yield Path(f"/proc/self/fd/{folder}", path.name)
    except OSError as exc:
        exc.filename = f'{path}{str(exc.filename).partition(f"/{folder}/{path.name}")[2]}'
        raise
    finally:
        os.close(folder)


def opener(path: str | Path, flags: int) -> int:
    """`open`'s own opener, but a `JailPath` is opened through no link."""
    if not isinstance(path, JailPath):
        return os.open(path, flags, 0o666)
    with pinned(path) as at:
        return os.open(at, flags | os.O_NOFOLLOW, 0o666)


def operator_homes() -> list[str]:
    """The operator's home, by $HOME and by the password database."""
    homes = [str(paths.user_home())]
    with contextlib.suppress(KeyError, OSError):
        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    return homes


class _Mount(NamedTuple):
    device: str          # major:minor
    root: str            # the directory of the filesystem mounted here
    point: str
    fstype: str


def _unescape(text: str) -> str:
    """Undo mountinfo's octal escapes (`\\040` is a space)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text) if "\\" in text else text


def _mounts() -> list[_Mount]:
    with contextlib.suppress(OSError), open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as file:
        return _parsed_mounts(file.read())
    return []


@functools.lru_cache(maxsize=1)
def _parsed_mounts(table: str) -> list[_Mount]:
    mounts: list[_Mount] = []
    for line in table.splitlines():
        left, _, right = line.partition(" - ")
        fields, tail = left.split(maxsplit=5), right.split(maxsplit=1)
        if len(fields) >= 5 and tail:
            # A deleted root ends in `//deleted`.
            mounts.append(_Mount(fields[2], os.path.normpath(_unescape(fields[3])), _unescape(fields[4]), tail[0]))
    return mounts


def _network_mount_points(mounts: list[_Mount]) -> set[str]:
    """Network mounts, including idle automounts identified by fstab."""
    network = {m.point for m in mounts if m.fstype in NETWORK_FS}
    automounts = {m.point for m in mounts if m.fstype == "autofs"}
    with contextlib.suppress(OSError):
        for line in Path("/etc/fstab").read_text().splitlines() if automounts else ():
            fields = line.split()
            if (len(fields) >= 3 and not fields[0].startswith("#") and fields[2] in NETWORK_FS
                    and (point := str(Path(_unescape(fields[1])))) in automounts):
                network.add(point)
    return network


def _binds_whole_root(network: set[str]) -> bool:
    """Whether the jail's / can be the host / bound whole: no network mount
    sits directly in /, where nothing above it could cover it."""
    return not any(os.path.dirname(point) == "/" for point in network)


def system_dirs() -> list[str]:
    """The entries of / the system view shows (`JAIL_SYSTEM_DIRS`)."""
    return [os.path.normpath(value) for value in _settings.live_value("JAIL_SYSTEM_DIRS") or ()]


def unshown_roots(view: str) -> list[str]:
    """The entries of the host's / that the jail's / leaves out: none in the
    `full` view; in the `system` view every one `JAIL_SYSTEM_DIRS` does not
    name. Read from /'s own listing, nothing statted."""
    if view != "system":
        return []
    shown = system_dirs()
    return [path for name in sorted(os.listdir("/")) if (path := f"/{name}") not in shown]


# One mount of the jail, as bwrap is told it: the option, the host path (for a
# symlink, its target) when there is one, and the path in the jail, which is
# last. The rows apply in order: a later one covers what it is mounted on.
_Row = tuple[str, ...]
_COVERS = {"--tmpfs", "--bind", "--bind-try", "--ro-bind", "--ro-bind-try", "--overlay-src"}


def _as_it_is(path: str, at: str, link: bool) -> _Row:
    """The row that shows host path ``path`` at ``at``, read-only: a symlink
    (``link``) as the same symlink."""
    return ("--symlink", os.readlink(path), at) if link else ("--ro-bind-try", path, at)


def _root_rows(network: set[str], view: str = "full") -> list[_Row]:
    """The jail's /, on bwrap's own root (made read-only at the end) unless
    the host / is bound whole.

    `full`: the host / bound read-only, or, with a network mount directly in
    /, each other entry of / bound one by one and the mount an empty
    directory. `system`: only the `JAIL_SYSTEM_DIRS` entries. Read from /'s
    own listing; no network mount is looked into."""
    if view != "system" and _binds_whole_root(network):
        return [("--ro-bind", "/", "/")]
    entries = system_dirs() if view == "system" else [entry.path for entry in os.scandir("/")]
    return [("--dir", path) if path in network else _as_it_is(path, path, os.path.islink(path)) for path in entries]


def _network_parents(network: set[str], other_hidden: list[str]) -> list[str]:
    """The directories `_mask_network_mounts` puts a tmpfs on: the parent of
    each network mount outside ``other_hidden`` and outside another network
    mount, outermost only, / left to `_root_args`."""
    parents: list[str] = []
    # A mount inside another network mount goes with the outer one, and its
    # parent (inside the outer mount) is never listed.
    out, inner = _trees(other_hidden), _trees(network)
    for point in sorted(network, key=_depth):
        parent = os.path.dirname(point)
        # `_root_args` leaves a mount directly in / out of the jail's /.
        if parent != "/" and not _in(point, out) and not _below(point, inner) and not _in(parent, _trees(parents)):
            parents.append(parent)
    return parents


def _mask_network_mounts(network: set[str], other_hidden: list[str]) -> list[_Row]:
    """Leave every network mount out of the jail without mounting anything on
    it: mounting over a mount point looks the mount up, and a dead NFS server
    stalls that lookup for seconds on every command. The mount's parent
    directory gets a tmpfs instead, and the parent's other entries are bound
    back, read from the parent's own listing (no stat of a network mount). A
    mount inside another hidden tree needs nothing."""
    out: list[_Row] = []
    for parent in _network_parents(network, other_hidden):
        out += [("--tmpfs", parent), *_rebuild(parent, parent, network)]
    return out


def _read_only_covers(rows: list[_Row], covers: list[str]) -> list[_Row]:
    """A tmpfs that stands in for a read-only directory (its entries bound
    back) is made read-only once everything is mounted in it, unless a later
    mount at or above it is what shows there now."""
    def shows(path: str) -> _Row | None:
        return next((row for row in reversed(rows) if row[0] in _COVERS and _under(path, row[-1])), None)

    return [("--remount-ro", cover) for cover in dict.fromkeys(covers) if shows(cover) == ("--tmpfs", cover)]


# Where programs keep caches and state of their own in a home. A command finds these
# empty and writable, and what it writes there is gone with it; nothing else in
# the jail's home takes a write (`_refuse_lost`).
_PROGRAM_DIRS = (
    ".android", ".ansible", ".arduino15", ".aspnet", ".azure", ".bun", ".bundle", ".cabal", ".cache", ".cargo", ".ccache",
    ".claude", ".clojure", ".cmake", ".codex", ".composer", ".conan2", ".conda", ".config", ".cpan", ".cpanm", ".cursor",
    ".dart-tool", ".dartServer", ".dbus", ".deno", ".docker", ".dotnet", ".elan", ".electron-gyp", ".emacs.d", ".expo",
    ".fontconfig", ".foundry", ".gem", ".gemini", ".ghcup", ".gitlibs", ".gnupg", ".gradle", ".helm", ".hex", ".ipython",
    ".ivy2", ".java", ".julia", ".jupyter", ".keras", ".konan", ".kube", ".lein", ".local", ".luarocks", ".m2", ".minikube",
    ".mix", ".mozilla", ".nimble", ".node-gyp", ".npm", ".nuget", ".nv", ".nvm", ".ollama", ".opam", ".parallel", ".pki",
    ".platformio", ".pm2", ".pnpm-store", ".pub-cache", ".pulumi", ".pyenv", ".rbenv", ".rustup", ".sbt", ".sdkman",
    ".stack", ".swiftpm", ".templateengine", ".terraform.d", ".texlive", ".texlive2023", ".texlive2024", ".texlive2025",
    ".texlive2026", ".thunderbird", ".vagrant.d", ".vim", ".volta", ".vscode", ".wine", ".yarn", "go",
)


@functools.cache
def _program_dirs(home: str) -> tuple[list[_Row], tuple[str, ...]]:
    """The rows that make `_PROGRAM_DIRS` in ``home``, and the trees of the jail
    whose files need not outlive a command."""
    made = [f"{home}/{name}" for name in _PROGRAM_DIRS]
    # gpg warns of a home others can read.
    return [("--perms", "0700", "--dir", path) for path in made], _trees([*made, "/run/user"])


def _refuse_lost(rows: list[_Row], home: str) -> list[_Row]:
    """``rows`` with each tmpfs, and each directory bwrap would make in one on
    the way to a mount, closed to new files, but for the `_PROGRAM_DIRS` of
    ``home``. A write there would say it went well and be gone with the command."""
    mounted, (programs, writable) = {row[-1] for row in rows}, _program_dirs(home)
    out: list[_Row] = []
    for index, row in enumerate(rows):
        out.append(row)
        top = row[-1]
        if row[0] != "--tmpfs" or _in(top, writable):
            continue
        out.append(("--chmod", "0555", top))
        made: dict[str, None] = {}
        for later in rows[index + 1:]:
            way, at = [], later[-1]
            if at.startswith(f"{top}/"):
                while (at := at.rpartition("/")[0]) not in mounted and at not in made:
                    way.append(at)
                if at == top or at in made:
                    made.update(dict.fromkeys(reversed(way)))
        out += [("--perms", "0555", "--dir", at) for at in made if not _in(at, writable)]
        if _under(home, top):
            out += programs
    return out


def _rebuild(parent: str, at: str, network: set[str], hidden: Collection[str] = (), kept: tuple[str, ...] = (),
             blank: Callable[[str], _Row] | None = None, whole: Callable[[str, str], None] | None = None) -> list[_Row]:
    """Show ``parent``'s entries again at jail path ``at``, under a tmpfs: a
    network mount as an empty directory, one of ``hidden`` as an empty one
    (a file by the row ``blank`` gives), and an entry holding either rebuilt
    the same way, unless it holds a hidden path and more than `_REBUILD_MAX`
    entries: then it is bound whole and ``whole`` is told. The jail paths in
    the ``kept`` trees are left to their own bind, which goes on top."""
    out: list[_Row] = []
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return out
    for entry in entries:
        path, here = entry.path, os.path.join(at, entry.name)
        if _in(here, kept):
            continue
        try:
            holds_network = any(_under(point, path) for point in network)
            if path in hidden:
                out.append(("--dir", here) if entry.is_dir(follow_symlinks=False) else blank(here))
            elif path in network:
                out.append(("--dir", here))
            elif entry.is_symlink() or not (holds_network or any(_under(p, path) for p in hidden)):
                out.append(_as_it_is(path, here, entry.is_symlink()))
            elif not holds_network and _many_entries(path):
                out.append(_as_it_is(path, here, False))
                whole(path, here)
            else:
                out += [("--dir", here), *_rebuild(path, here, network, hidden, kept, blank, whole)]
        except OSError:
            continue
    return out


_REBUILD_MAX = 512


def _many_entries(directory: str) -> bool:
    """Whether ``directory`` holds more than `_REBUILD_MAX` entries."""
    with contextlib.suppress(OSError), os.scandir(directory) as entries:
        return sum(1 for _ in itertools.islice(entries, _REBUILD_MAX + 1)) > _REBUILD_MAX
    return False


# A bind as the plan has it: the path, and whether it is writable.
_Bound = tuple[str, bool]


class _Layout:
    """What one call needs to know of the host and of the jail's paths:
    ``setting`` is the `JAIL_BIND` value, ``hide`` the `JAIL_HIDE` one (None is
    the stock list). Each part is read when it is first asked for, once, and
    so is each path (``real``, ``islink``, ``lexists``)."""

    def __init__(self, jail: Jail, setting: object = (), hide: object = None) -> None:
        self.jail = jail
        self.setting = setting
        self.hide = hide
        self.real, self.islink, self.lexists = cache(self._real), cache(os.path.islink), cache(os.path.lexists)
        self.holder, self.reach = cache(self._holder), cache(self._reach)
        self.on_device = cache(lambda device: [mount for mount in self.mounts if mount.device == device])

    def _real(self, path: str) -> str:
        """`os.path.realpath`, through the directory's: many paths share theirs."""
        directory, name = os.path.split(path)
        if name in ("", ".", ".."):
            return os.path.realpath(path)
        at = os.path.join(self.real(directory), name)
        return os.path.realpath(at) if self.islink(at) else at

    def _reach(self, path: str) -> list[str]:
        """The paths to bind so ``path`` resolves in the jail as it does on the
        host: each symlink met on the way, where it is met, and the path it
        finally resolves to."""
        out: list[str] = []
        current = os.path.abspath(path)
        for _ in range(40):
            walked = ""
            parts = _parts(current)
            for index, part in enumerate(parts, 1):
                walked = f"{walked}/{part}"
                if self.islink(walked):
                    out.append(walked)
                    current = os.path.normpath(os.path.join(os.path.dirname(walked), os.readlink(walked), *parts[index:]))
                    break
            else:
                out.append(current)
                return out
        return out

    def led_out(self, path: str) -> bool:
        """Whether ``path`` goes through a link in DIR, which a jailed command
        can have put there: what it names is not the operator's word."""
        return any(_in(link, self.dir) for link in self.reach(path)[:-1])

    @cached_property
    def dir(self) -> tuple[str, ...]:
        """DIR as a tree; none where the jail does not let a command write it."""
        return _trees([str(self.jail.root)] if self.jail.writable else ())

    @cached_property
    def mounts(self) -> list[_Mount]:
        return _mounts()

    @cached_property
    def points(self) -> dict[str, _Mount]:
        """The first mount at each mount point."""
        return {m.point: m for m in reversed(self.mounts)}

    def _holder(self, path: str) -> _Mount | None:
        """The mount ``path`` is on."""
        above = os.path.dirname(path)
        return self.points.get(path) or (self.holder(above) if above != path else None)

    def every_view(self, trees: list[str]) -> list[str]:
        """``trees``, and the other paths that show the same directories: a
        home on a btrfs subvolume is also reachable where the whole filesystem
        is mounted."""
        out = list(trees)
        for tree in trees:
            if (holder := self.holder(tree)) is not None:
                target = _moved(tree, holder.point, holder.root)
                out += [_moved(target, m.root, m.point) for m in self.on_device(holder.device)
                        if m is not holder and _under(target, m.root)]
        return out

    @cached_property
    def network(self) -> set[str]:
        """The network mounts the jail leaves out."""
        return _network_mount_points(self.mounts) if _settings.live_value("JAIL_HIDE_NETWORK_FILESYSTEMS") else set()

    @cached_property
    def homes(self) -> list[str]:
        return list(dict.fromkeys(self.real(home) for home in operator_homes()))

    @cached_property
    def js_tmp(self) -> str:
        """Where the jail shows its private ~/.js/tmp."""
        return str(paths.tmp_root())

    @cached_property
    def binds(self) -> dict[_Bound, str]:
        """The operator's binds (`Jail.binds`), each with its real path. Where
        DIR holds uv's cache, what a command writes there stays, as in all of DIR."""
        found = {(str(bind.path), bind.rw): at for bind, at in self.jail.binds(self.setting, self.real).items()
                 if not self.led_out(str(bind.path))}
        uv = f"{paths.user_home()}/.cache/uv", False
        if uv in found and _in(found[uv], self.dir):
            del found[uv]
        return found

    @cached_property
    def uv_cache(self) -> str:
        """uv's cache where a bind shows it read-only. uv has to write there, so a
        command does, in a layer that ends with it: other programs install from it."""
        path = f"{paths.user_home()}/.cache/uv"
        return path if (path, False) in self.binds and os.path.isdir(path) else ""

    @cached_property
    def explicit(self) -> dict[_Bound, str]:
        """DIR and the operator's binds, each with its real path."""
        root = str(self.jail.root)
        return {(root, self.jail.writable): root, **self.binds}

    @cached_property
    def results(self) -> list[str]:
        return _results_dirs() if self.jail.results else []

    @cached_property
    def hidden_roots(self) -> list[str]:
        """The trees the jail replaces with an empty tmpfs, outermost first:
        /home, the operator's home, /run/user, every network filesystem, and every
        other mount that shows one of those.

        A mount point is taken from the mount table as it is, never statted: a
        dead network mount would block the stat, and with it every jailed
        command. A path inside a tree already in the list is not statted either."""
        base = [str(Path(value)) for value in _settings.live_value("JAIL_BASE_HIDDEN_DIRS")]
        if _settings.live_value("JAIL_HIDE_OPERATOR_HOME"):
            base[1:1] = self.homes
        base.extend(self.network)
        roots: list[str] = []
        for candidate in sorted(dict.fromkeys(self.every_view(base)), key=_depth):
            if (candidate != "/" and not _in(candidate, _trees(roots))
                    and (candidate in self.points or os.path.isdir(candidate))):
                roots.append(candidate)
        return roots

    @cached_property
    def path_dirs(self) -> list[str]:
        """js's PATH directories that sit in a hidden tree or under the host
        /tmp (the ones `Jail.argv` binds back), resolved."""
        found = dict.fromkeys(self.real(entry) for entry in self.on_path(os.environ.get("PATH", "")))
        hidden = _trees(self.hidden_roots)
        return [real for real in found if (_in(real, hidden) or real.startswith("/tmp/")) and os.path.isdir(real)]

    def on_path(self, path: str) -> list[str]:
        """The entries of the PATH ``path`` the jail may show: not the
        operator's home or one above it, whose files it is there to hide."""
        above = {str(at) for home in self.homes for at in (home, *Path(home).parents)}
        return [entry for entry in dict.fromkeys(path.split(os.pathsep))
                if entry.startswith("/") and self.reach(entry)[-1] not in above and not self.led_out(entry)]

    @cached_property
    def _hide_entries(self) -> list[str]:
        """The valid `JAIL_HIDE` entries as written, but those `Jail.unhidden`
        is in. Invalid ones are skipped; `/set` refuses them."""
        out: list[str] = []
        js_home = str(paths.default_home())
        for item in _settings.default_value("JAIL_HIDE") if self.hide is None else self.hide:
            path = spelled_out(str(item).strip())
            if path and not any(_under(at, self.real(path)) for at in self.jail.unhidden):
                out.append(path)
                if path == js_home:
                    out.append(str(paths.home()))
        return out

    @cached_property
    def hides(self) -> list[str]:
        """The `JAIL_HIDE` paths as the host resolves them."""
        # The same directory where another mount shows it (a home on a btrfs
        # subvolume, a bind mount elsewhere) is hidden there too.
        out = self.every_view([*(self.real(path) for path in self._hide_entries), *self.jail.linked])
        # A path inside another hidden path goes with the outer one.
        trees = _trees(out)
        return [path for path in dict.fromkeys(out) if not _below(path, trees)]

    @cached_property
    def _hidden_and_own(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """What `hidden` tests against: the hidden paths, and js's own
        directories that show inside one."""
        named = [os.path.join(self.real(os.path.dirname(entry)), os.path.basename(entry)) for entry in self._hide_entries]
        return _trees([*self.hides, *named]), _trees([self.real(str(self.jail.private)), *self.results])

    def hidden(self, real: str | Path) -> bool:
        """Whether host path ``real`` lies in a `JAIL_HIDE` path, outside js's
        own directories there (the private dir, spilled tool results). An
        entry that is a symlink is hidden by its own name too, for a tool
        that does not follow the last component (remove)."""
        hidden, own = self._hidden_and_own
        return _in(real, hidden) and not _in(real, own)

    @cached_property
    def _over_tmp(self) -> tuple[str, ...]:
        """What the jail shows over its private /tmp, beside the tool results
        and the PATH directories: DIR, the binds, a hidden tree (it stays hidden),
        the private directory at its own path."""
        return _trees([str(self.jail.private), *(path for path, _ in self.explicit), *self.explicit.values(), *self.hidden_roots])

    def host_path(self, path: str | Path) -> str:
        """``path`` as the host sees it: under the jail's /tmp or ~/.js/tmp it
        names a file in the private directory, anywhere else itself."""
        path = os.path.abspath(path)
        # `argv` binds the private ~/.js/tmp last, over DIR and every bind.
        if _under(path, self.js_tmp):
            return _moved(path, self.js_tmp, str(self.jail.js_tmp))
        if (not _under(path, "/tmp") or _in(path, self._over_tmp) or _in(path, _trees(self.results))
                or _in(self.real(path), _trees(self.path_dirs))):
            return path
        return _moved(path, "/tmp", str(self.jail.tmp))

    def areas(self, real: str) -> dict[str, bool]:
        """Every tree a file tool may reach, as the host sees it, that can
        decide about host path ``real``, and whether it is writable."""
        areas = {str(self.jail.private): False, str(self.jail.tmp): True, str(self.jail.js_tmp): True, **{at: rw for (_, rw), at in self.explicit.items()},
                 **dict.fromkeys(self.results, False)}
        # A PATH directory inside DIR or a bind is not bound back read-only by
        # `argv` (its `covered` check), so it keeps that bind's access here too;
        # and one that holds DIR or a bind says nothing about what is in those.
        explicit = _trees(self.explicit.values())
        if not _in(real, explicit):
            areas.update((path, False) for path in self.path_dirs if not _in(path, explicit))
        return areas


@dataclass
class Jail:
    root: Path
    bwrap: str
    private: Path                       # holds the jail's /tmp and ~/.js/tmp, and js's scratch files, which it only reads
    added: list[Bind] = field(default_factory=list)   # /jail add binds
    # What `js.jailed_git` turns off for its own: DIR writable, the chats' tool results shown,
    # a `JAIL_HIDE` entry that would hide one of ``unhidden``.
    writable: bool = True
    results: bool = True
    unhidden: tuple[str, ...] = ()
    # What a `JAIL_HIDE` entry named when it was a link in DIR (`_linked_hides`).
    linked: tuple[str, ...] = ()
    # What js's interpreter runs `_SOCKET_GUARD` from: `enter` puts it in a file, compiled once for all commands.
    guard_program: tuple[str, ...] = ("-c", _SOCKET_GUARD)
    # The first process of the jail's pid namespace, and that namespace with the
    # user namespace it is in, open (`hold`). Without one each command has
    # the host's processes around it.
    init: int = 0
    namespaces: tuple[int, ...] = ()
    holder: subprocess.Popen | None = None
    tmp_covered: bool = False           # the last command's /tmp is a read-only bind
    # The setup layers inside DIR, read-only in the jail (`guard`), and the
    # working directories they were looked up for.
    guarded: list[Bind] = field(default_factory=list)
    _guarded_for: set[Path] = field(default_factory=set, repr=False)
    entered: float = field(default_factory=time.time)   # when the jail was made

    @property
    def tmp(self) -> Path:
        return self.private / "tmp"

    @property
    def js_tmp(self) -> Path:
        return self.private / "js-tmp"

    # --- what is visible -------------------------------------------------

    def binds(self, setting: object = (), real: Callable[[str], str] = os.path.realpath) -> dict[Bind, str]:
        """The guarded setup layers, then the `JAIL_BIND` entries and the
        `/jail add` binds, which win over them: an entry that names a guarded
        layer opens it. Each with the path it resolves to. Invalid entries in
        ``setting`` are skipped; `/set` refuses them."""
        named: dict[Bind, str] = {}
        for item in setting or ():
            with contextlib.suppress(ValueError):
                bind = parse_bind(item)
                named[bind] = real(str(bind.path))
        named.update((bind, real(str(bind.path))) for bind in self.added)
        guarded = {bind: str(bind.path) for bind in self.guarded}
        return {**{bind: at for bind, at in guarded.items() if at not in named.values()}, **named}

    def guard(self, cwd: Path | str | None = None) -> None:
        """Make the setup layers a run working in ``cwd`` (default: DIR)
        reads from inside DIR read-only in the jail: each project `.js/`
        from DIR down to ``cwd`` that was there before the jail was made.
        The jailed agent reads them and cannot change what configures its
        own run. One made or changed since is the agent's own work: it
        stays writable, and nothing in it counts as the operator's."""
        cwd = real_path(Path(cwd)) if cwd is not None else self.root
        if cwd in self._guarded_for:
            return
        self._guarded_for.add(cwd)
        for layer in paths.project_dirs(cwd):
            real = real_path(layer)
            if not real.is_relative_to(self.root) or any(real == bind.path for bind in self.guarded):
                continue
            with contextlib.suppress(OSError):
                if os.stat(real).st_ctime < self.entered:
                    self.guarded.append(Bind(real, False))

    def hidden_test(self, hide: object = None) -> Callable[[str | Path], bool]:
        """Whether a host path, with its symlinks resolved, lies in a
        `JAIL_HIDE` path (`_Layout.hidden`). The paths are read once, for a
        tool that asks about every entry of a walk."""
        return _Layout(self, hide=hide).hidden

    def shown(self, text: str) -> str:
        """``text`` with every host path into the jail's /tmp or ~/.js/tmp
        written as the jail shows it: ``/tmp/…``, and ``~/.js/tmp/…`` with the
        operator's home spelled out. The inverse of `host_path` for those two
        trees."""
        views: dict[str, str] = {}
        for private in dict.fromkeys([self.private, real_path(self.private)]):
            # Under a /tmp bind the private one shows only at its own path.
            if not self.tmp_covered:
                views[str(private / "tmp")] = "/tmp"
            views[str(private / "js-tmp")] = str(paths.tmp_root())
        # A host path ends where a file name character does not follow; a full stop can end a sentence.
        pattern = "(" + "|".join(re.escape(p) for p in sorted(views, key=len, reverse=True)) + r")(?![\w-]|\.+[\w-])"
        return re.sub(pattern, lambda m: views[m.group(1)], text)

    def confine(self, path: Path, *, write: bool = False, follow: bool = True,
                setting: object = (), hide: object = None) -> JailPath:
        """The host path a file tool uses for ``path``. Raises JailError when
        the jail does not show it, or shows it read-only and ``write`` is set."""
        layout = _Layout(self, setting, hide)
        pending = deque(_parts(os.path.join(os.getcwd(), path)))
        current = "/"
        links = 0
        while pending:
            part = pending.popleft()
            if part == "..":
                current = os.path.dirname(current)
                continue
            current = os.path.join(current, part)
            if not pending and not follow:
                break
            try:
                target = os.readlink(layout.host_path(current))
            except OSError:
                continue
            links += 1
            if links > 40:
                raise JailError(f'{path} has too many symbolic links')
            current = "/" if target.startswith("/") else os.path.dirname(current)
            pending.extendleft(reversed(_parts(target)))
        resolved = layout.host_path(current)
        if follow:
            real = os.path.realpath(resolved)
        else:
            real = os.path.join(os.path.realpath(os.path.dirname(resolved)), os.path.basename(resolved))
        areas = layout.areas(real)
        # The innermost area containing the path decides, as the innermost
        # mount does inside the jail.
        best = max((area for area in areas if _under(real, area)), key=len, default=None)
        # The jail's /tmp and ~/.js/tmp hold only what this process's tools put
        # there; a missing path in them is a host path the jail does not show.
        private = _trees([str(self.private)])
        private_miss = (not write and _in(layout.host_path(path), private)
                        and not _in(os.path.abspath(path), private) and not os.path.lexists(real))
        if best is None or private_miss:
            raise JailError(
                f'{path} is outside the jail: js -C keeps the tools in {self.root} and its bound paths'
            )
        if layout.hidden(real):
            raise JailError(f'{path} is hidden in the jail (JAIL_HIDE)')
        if not write:
            return JailPath(real)
        # Removing or moving a tree takes everything under it, hidden or not.
        inside = _trees([real])
        if any(_below(h, inside) for h in layout.hides):
            raise JailError(f'{path} holds a path hidden in the jail (JAIL_HIDE); a tool may not change it')
        if not areas[best]:
            raise JailError(f'{path} is read-only in the jail (bound from {best})')
        if any(not rw and _below(area, inside) for area, rw in areas.items()):
            raise JailError(f'{path} holds a read-only path in the jail; a tool may not change it')
        return JailPath(real)

    def bound(self, path: Path, setting: object = ()) -> bool:
        """Whether ``path`` lies in DIR, a `JAIL_BIND` entry or a /jail add bind."""
        return _in(os.path.realpath(path), _trees(_Layout(self, setting).explicit.values()))

    def led_out(self, path: Path) -> bool:
        """`_Layout.led_out` for one path."""
        return _Layout(self).led_out(str(path))

    def add(self, bind: Bind) -> Bind:
        """Show ``bind`` from the next command on (/jail add); the bind as it is
        kept. A path added again takes the new access. A link in DIR is kept as
        what it names now: a jailed command can point it elsewhere."""
        if self.led_out(bind.path):
            bind = replace(bind, path=real_path(bind.path))
        self.added = [b for b in self.added if b.path != bind.path] + [bind]
        return bind

    def drop(self, path: Path) -> bool:
        """Stop showing a /jail add bind. False when ``path`` was not added."""
        before, self.added = self.added, [b for b in self.added if b.path != path]
        return len(self.added) != len(before)

    # --- bwrap -------------------------------------------------------------

    def argv(self, argv: list[str], *, cwd: Path | str | None = None, env_path: str = "",
             setting: object = (), extra_ro: tuple[Path, ...] = (),
             extra_rw: tuple[Path, ...] = (), ignore_sigint: bool = False,
             tty: bool = False, gpu: bool = False, hide: object = None, view: str = "full",
             read_only: bool = False) -> list[str]:
        """``argv`` wrapped to run in the jail, whose / is ``view``
        (`JAIL_ROOT`: `full` or `system`, `_root_rows`).

        ``env_path`` is the PATH the command runs with; its directories under a
        hidden tree or the host /tmp are bound back read-only. ``extra_ro``/``extra_rw`` bind
        more paths for this one command (the kernel's interpreter, its sockets).
        Each ``hide`` path (`JAIL_HIDE`) a bind would show is mounted empty
        over it; what js binds inside one is bound again on top. The command
        runs under `_SOCKET_GUARD`, on js's own interpreter. With ``tty`` it
        runs on a terminal: ^C and ^\\ are the command's, not the jail's
        (`_TTY_SIGNALS_TO_COMMAND`). With ``gpu`` it may draw on the host's
        GPU: /dev/dri, and read-only the /sys its driver finds it in. With
        ``read_only`` it changes nothing: DIR and every bind are read-only,
        and the rest is as `_read_only` has it."""
        layout = _Layout(self, setting, hide)
        hidden, network, js_tmp = layout.hidden_roots, layout.network, layout.js_tmp
        Path(js_tmp).mkdir(parents=True, exist_ok=True)
        # The entries of / the view leaves out are out of the jail like a
        # hidden tree, but get no tmpfs: nothing shows where they were.
        unshown = unshown_roots(view)
        # Read-only but for its two tmp directories: a link in the place of one,
        # or in js's own files beside them, would be followed on the host.
        private = [("--bind", str(self.js_tmp), js_tmp), ("--ro-bind", str(self.private), str(self.private)),
                   *(("--bind", str(at), str(at)) for at in (self.tmp, self.js_tmp))]
        rows = [*_root_rows(network, view), ("--proc", "/proc"), ("--dev", "/dev")]
        if gpu:
            rows += [("--dev-bind-try", "/dev/dri", "/dev/dri"), ("--ro-bind-try", "/sys", "/sys")]
        rows.append(("--bind", str(self.tmp), "/tmp"))
        # The host /tmp is replaced whole by the private one: a network mount
        # under it is already out of the jail.
        masked = [*(root for root in hidden if root not in network), "/tmp", *unshown]
        rows += _mask_network_mounts(network, masked)
        # A home on a network mount still gets its writable tmpfs: the mask
        # above already covers the mount, so the tmpfs lands on the cover.
        # The homes get theirs in every view.
        homes = {"/home", *layout.homes, "/run/user"}
        gone = _trees(unshown)
        rows += [("--tmpfs", root) for root in hidden if (root in homes or not _in(root, gone))
                 and (root not in network or root in homes and not _under(root, "/tmp"))]
        rows += private

        # Each bind with the path it resolves to.
        writable = {(str(path), True): layout.real(str(path)) for path in extra_rw}
        explicit = {**layout.explicit, **writable}
        given = [path for extra in dict.fromkeys((*map(str, extra_ro), sys.executable, sys.prefix, sys.base_prefix))
                 for path in layout.reach(extra)]
        shown = [path for entry in layout.on_path(env_path) if os.path.isdir(entry) for path in layout.reach(entry)]
        # rustup's ``cargo`` and ``rustc`` in /usr/bin find their toolchains here.
        rustup = os.environ.get("RUSTUP_HOME") or f"{paths.user_home()}/.rustup"
        shown += [*layout.results, *([layout.real(rustup)] if os.path.isdir(rustup) else ()), *given]
        if unshown:
            # The resolver file /etc/resolv.conf names (systemd-resolved keeps it in /run).
            shown += layout.reach("/etc/resolv.conf")
        # The host /tmp is replaced by the private one, so a path under it is
        # as unreachable as one in a hidden tree and is bound back. A replaced
        # root itself on PATH is not bound back: it would cover its replacement.
        replaced, covered = _trees([*hidden, "/tmp", *unshown]), _trees(explicit.values())
        implicit = {(path, False): layout.real(path) for path in dict.fromkeys(shown)
                    if _below(path, replaced) and not _in(path, covered)}
        # Outer paths first, so a bind inside another lands on top of it.
        binds = dict(sorted({**implicit, **explicit}.items(), key=lambda item: _depth(item[0][0])))
        # What a JAIL_HIDE path may not cover: js's own binds (spilled tool
        # results, this command's kernel paths), never DIR, a JAIL_BIND or
        # /jail add entry, or a PATH directory.
        own = {**{(path, False): path for path in layout.results},
               **{(path, False): layout.real(path) for path in given}, **writable}
        plan, placeholders = self._mount_plan(layout, binds, own, replaced, unshown)
        # The selected profile's private tmp and the private directory go on
        # top of DIR, the binds and the blanks.
        rows = _refuse_lost([*rows, *plan, *private], layout.real(str(paths.user_home())))
        rows += _read_only_covers(rows, [*_network_parents(network, masked), *placeholders])
        if read_only:
            # Mounted writable first: bwrap makes the mount points inside them.
            rows += [("--remount-ro", at) for option, source, at in (row for row in rows if len(row) == 3)
                     if option in ("--bind", "--bind-try") and os.path.lexists(source)]
        out = [self.bwrap, "--die-with-parent", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
               *itertools.chain.from_iterable(rows)]
        # A read-only bind over /tmp (`"/tmp"` in JAIL_BIND, to read files the
        # operator left there) covers the private one; temp files go to the
        # private one where it still shows, under the private directory.
        over_tmp = [(_depth(at), rw) for (_, rw), at in explicit.items() if _under("/tmp", at)]
        self.tmp_covered = bool(over_tmp) and not max(over_tmp, key=lambda over: over[0])[1]
        if self.tmp_covered:
            out += ["--setenv", "TMPDIR", str(self.tmp)]
        if layout.uv_cache and "UV_LINK_MODE" not in os.environ:
            # Nothing links or clones out of an overlay; uv says so at each install.
            out += ["--setenv", "UV_LINK_MODE", "copy"]
        if view == "system" or not _binds_whole_root(network):
            out += ["--remount-ro", "/"]
        if read_only:
            out += _SEALED
        if cwd is not None:
            out += ["--chdir", str(cwd)]
        script = _IGNORE_SIGINT if ignore_sigint else _TTY_SIGNALS_TO_COMMAND if tty else ""
        script += 'exec "$@"'
        if self.init:
            out[1:1] = _JOINED
            script += f" 8</proc/{self.init}/ns/user 9</proc/{self.init}/ns/pid"
        prefix = ["/bin/sh", "-c", script, "sh"] if script != 'exec "$@"' else []
        deny, allow = ([], []) if read_only else self._socket_paths(layout, extra_rw)
        guard = [sys.executable, "-I", "-S", *self.guard_program, *(["--tty"] if tty else []),
                 *deny, "--allow", *allow]
        return [*prefix, *out, "--", *guard, "--", *argv]

    def _socket_paths(self, layout: _Layout, extra_rw: tuple[Path, ...]) -> tuple[list[str], list[str]]:
        """The paths `_SOCKET_GUARD` denies and allows a jailed command to
        connect beneath. Denied: each `DAEMON_SOCKETS` path that exists, and
        each `JAIL_BIND` and /jail add bind but one that names a socket itself.
        Allowed: DIR, the private /tmp and ~/.js/tmp where the jail shows
        them, and ``extra_rw`` (the kernel's own sockets). Each is named as
        the jail sees it: a rule holds an inode, so one on the private /tmp
        would hold what is mounted under the jail's /tmp too."""
        deny = [layout.real(name) for name in DAEMON_SOCKETS if os.path.lexists(name)]
        for (path, _), at in layout.binds.items():
            with contextlib.suppress(OSError):
                if not stat.S_ISSOCK(os.stat(path).st_mode):
                    deny += [path, at]
        allow = [str(self.root), str(self.tmp) if self.tmp_covered else "/tmp", layout.js_tmp, *map(str, extra_rw)]
        return list(dict.fromkeys(deny)), list(dict.fromkeys(allow))

    def _mount_plan(self, layout: _Layout, binds: dict[_Bound, str], own: dict[_Bound, str],
                    replaced: tuple[str, ...], unshown: list[str]) -> tuple[list[_Row], list[str]]:
        """The rows of the binds and the `JAIL_HIDE` blanks, in one
        order: outer paths first, so a writable bind (DIR, a :rw entry) inside
        a blanked or covered tree is mounted again on top and keeps its mode.

        A hidden path the jail would show through a read-only view (a
        read-only bind, an alias of one, or the read-only /) is hidden from
        its parent: the parent gets a tmpfs and its other entries are bound
        back, so the hidden entry stays an empty one even when the host
        creates or replaces it later. In a writable tree (DIR, a :rw bind)
        a tmpfs on the parent would swallow what the command writes, so an
        existing hidden path is blanked where it is, and one that does not
        exist yet is not mounted; file tools refuse it by name either way.
        A hidden entry of / or of a directory of more than `_REBUILD_MAX`
        entries, at any depth of a rebuild, is treated the same way, which
        keeps the bwrap arguments bounded. A rebuild never goes into DIR or a
        writable bind: each is bound whole, writable, on top of the cover. A
        hidden path inside a network mount the jail leaves out needs nothing,
        and no network mount is a source or target of a rebuilt parent. Then
        the jail's own directories inside a blank (``own``) are bound back. A hidden
        entry of / that the view leaves out (``unshown``) needs nothing either,
        unless a bind shows it.

        Returns the rows and the jail paths of the covered parents."""
        hides, network, exists = layout.hides, layout.network, layout.lexists
        hidden_trees, network_trees = _trees(hides), _trees(network)
        shown: list[_Row] = []
        inner_first = sorted(binds.items(), key=lambda bind: len(bind[1]), reverse=True)

        def area(path: str) -> _Bound | None:
            """The innermost bind showing host path ``path``, or None."""
            return next((bind for bind, at in inner_first if _under(path, at)), None)

        def spot(path: str, gone: tuple[str, ...] = replaced, among: dict[_Bound, str] = binds) -> str:
            """Where a bind of ``path`` is mounted. Nothing mounts on a symlink:
            where the jail shows the link itself (outside the trees ``gone``, or
            in another bind ``among``), that is what the link names."""
            if not layout.islink(path):
                return path
            holder = layout.real(os.path.dirname(path))
            shown = not _in(path, gone) or any(
                other != path and (_under(path, other) or other == at and _under(holder, at))
                for (other, _), at in among.items())
            return layout.real(path) if shown else path

        for (path, rw), real in binds.items():
            # A bind inside a hidden path would show it again, DIR included
            # (`enter` refuses a DIR inside one).
            if _in(real, hidden_trees):
                continue
            at = spot(path)
            if at != path and any(_under(at, other) and (other_rw or not rw)
                                  for (other, other_rw), own_real in binds.items() if other == own_real):
                continue  # another bind shows what the link names
            if path == layout.uv_cache and not rw:
                shown.append(("--overlay-src", at, "--tmp-overlay", at))
            else:
                shown.append(("--bind-try" if rw else "--ro-bind-try", at, at))

        # The binds mounted at a path reached through a symlink.
        linked = {(path, rw): at for (path, rw), at in binds.items() if path != at and spot(path) == path}

        def views(real: str) -> dict[str, bool]:
            """Where in the jail host path ``real`` shows, and whether it is
            writable there: at itself (through a bind or the read-only /) and
            under every bind reached through a symlink."""
            out_views: dict[str, bool] = {}
            holder = area(real)
            if holder is not None or not _in(real, replaced):
                out_views[real] = holder is not None and holder[1]
            for (path, rw), at in linked.items():
                if _under(real, at):
                    out_views.setdefault(_moved(real, at, path), rw)
            return out_views

        def blank(at: str) -> _Row:
            """An empty file nothing may write, at jail path ``at``."""
            empty = self.private / "empty"
            if not empty.exists():
                empty.touch(mode=0o444)
            return ("--ro-bind", str(empty), at)

        held: dict[str, _Row] = {}
        points = {row[-1] for row in shown}

        def hold(real: str, at: str) -> None:
            """Mount each writable directory above host path ``real``, shown at
            ``at``, on itself: a command could rename one, and the next command
            would find ``real`` there under a name that hides nothing."""
            while (at := os.path.dirname(at)) not in points and at not in held and views(real := os.path.dirname(real)).get(at):
                held[at] = ("--bind", real, at)

        placeholders: dict[str, str] = {}   # jail path of a covered parent -> host parent
        direct: list[str] = []              # jail paths blanked where they are
        for hidden in hides:
            if _in(hidden, network_trees):
                # Out of the jail with its mount unless a bind shows it; a bind
                # inside it is the operator's choice to look it up.
                if area(hidden) is not None and exists(hidden):
                    direct += views(hidden)
                continue
            if hidden in unshown and area(hidden) is None:
                continue
            parent = os.path.dirname(hidden)
            while not exists(parent) and parent != "/":
                parent = os.path.dirname(parent)
            for at, writable in views(parent).items():
                # / and a large directory are not rebuilt (bwrap takes 9000
                # arguments at most): their hidden entries are blanked in place.
                if not (writable or parent == "/" or _many_entries(parent)):
                    placeholders.setdefault(at, parent)
                elif exists(hidden):
                    direct.append(_moved(hidden, parent, at))
                    hold(hidden, direct[-1])
            # A bind of the hidden path itself, through a symlink, is blanked at the link.
            direct += [path for (path, _), at in linked.items() if _under(at, hidden) and exists(hidden)]

        def blank_inside(path: str, at: str) -> None:
            direct.extend(_moved(p, path, at) for p in hides if _under(p, path) and exists(p))

        writable_trees = _trees([path for path, rw in binds if rw])
        for (path, _), real in binds.items():
            if _below(path, writable_trees) and layout.lexists(real):
                hold(real, path)
        writable = [spot(path) for path, rw in binds if rw]
        rebuilt: list[_Row] = []
        covers: list[_Row] = []
        for at, parent in placeholders.items():
            if _in(parent, network_trees) or at in network:
                continue
            covers.append(("--tmpfs", at))
            kept = _trees([root for root in writable if _under(root, at)])
            rebuilt += _rebuild(parent, at, network, hides, kept, blank, blank_inside)
        # Outer paths first; at one path a bind covers a rebuilt entry, and a
        # tmpfs both.
        out = sorted([*rebuilt, *held.values(), *shown, *covers], key=lambda row: _depth(row[-1]))
        for target in sorted(dict.fromkeys(direct), key=_depth):
            out.append(("--tmpfs", target) if os.path.isdir(layout.real(target)) else blank(target))
        blanked, covered = _trees([*direct, *hides]), _trees(placeholders.values())
        for (path, rw), real in sorted(own.items(), key=lambda item: _depth(item[0][0])):
            if _below(real, blanked) or _in(real, covered):
                at = spot(path, blanked, own)
                out.append(("--bind-try" if rw else "--ro-bind-try", at, at))
        return out, list(placeholders)

    def hold(self, *, setting: object = (), hide: object = None) -> str | None:
        """Start the process that holds the jail's own pid namespace, itself in
        the jail: commands see and signal each other's processes, no other
        ones, and all of them end with it, as it does with js. None when it
        runs, else bwrap's first error line."""
        # An ignored SIGCHLD leaves no zombies: this is their init.
        words = self.argv(["/bin/sh", "-c", "trap '' CHLD; echo >&2; read _"], cwd=self.root,
                          setting=setting, hide=hide)
        # For a /dev of its own bwrap makes a second user namespace, which does not own the pid one.
        dev = words.index("--dev")
        words[dev:dev + 2] = ["--dev-bind", "/dev/null", "/dev/null"]
        words[1:1] = ["--unshare-user", "--unshare-pid", "--as-pid-1", "--info-fd", "1"]
        try:
            self.holder = subprocess.Popen(words, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           start_new_session=True, env={"PATH": os.environ.get("PATH", os.defpath)})
            if failure := self.holder.stderr.readline().decode(errors="replace").strip():
                return failure
            self.init = json.loads(self.holder.stdout.read())["child-pid"]
            self.namespaces = tuple(os.open(f"/proc/{self.init}/ns/{kind}", os.O_RDONLY) for kind in ("user", "pid"))
        except (OSError, ValueError) as exc:
            return str(exc)
        return None

    def cleanup(self) -> None:
        """End what still runs in the jail, and remove its directory."""
        if self.holder is not None:
            # bwrap ends once the namespace's first process has, which is once all in it have.
            if self.holder.poll() is None:
                with contextlib.suppress(OSError):
                    os.kill(self.init or self.holder.pid, signal.SIGKILL)
            self.holder.communicate()
        for fd in self.namespaces:
            os.close(fd)
        self.init, self.namespaces, self.holder = 0, (), None
        shutil.rmtree(self.private, ignore_errors=True)


ACTIVE: Jail | None = None


def active() -> Jail | None:
    return ACTIVE


# bwrap's --die-with-parent kills the jailed command when the thread that
# started bwrap ends. This one ends with js, so a jailed kernel or background
# command lives until then.
@functools.cache
def _starter() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="js-jail-start")


# One starter is made: the thread of a second one would end with its caller.
_making_starter = threading.Lock()


def start(launch: Callable, *args, **kwargs):
    """``launch(*args, **kwargs)``, which starts a process `wrap` made the
    command of: under a jail on the thread that lives as long as js."""
    jail = active()
    if jail is None:
        return launch(*args, **kwargs)
    if launch is subprocess.Popen and jail.namespaces and args[0][5:9] == _JOINED and args[0][2].startswith("exec"):
        # The namespaces by js's own descriptors save the shell that opens them.
        words, (user, pid) = args[0], jail.namespaces
        args = ([words[4], "--userns", str(user), "--pidns", str(pid), *words[9:]], *args[1:])
        kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), user, pid)
    with _making_starter:
        starter = _starter()
    return starter.submit(contextvars.copy_context().run, launch, *args, **kwargs).result()


def apply_environment_map(env: dict[str, str], source: object) -> None:
    """Give each `JAIL_ENV` destination of ``source`` (a tool context, or the
    record of a process started from one) its host source's value in the
    child. An unset or empty source removes the destination from the child.
    With PARANOID_MODE on nothing is given: the child keeps only the names
    `SHELL_ENV_KEEP` lists."""
    if paranoid.filters_environment(source):
        return
    setting = getattr(source, "jail_env", ())
    pairs = setting.items() if isinstance(setting, dict) else (setting or ())
    for name, source in pairs:
        value = os.environ.get(source)
        if value:
            env[name] = value
        else:
            env.pop(name, None)


def named(path: Path) -> Path:
    """``path``, whose text js itself gives the model. Under a jail an OSError
    when a link in DIR or a bind, which a jailed program may have made, leads
    to what the jail does not show; else where it leads."""
    jail = active()
    if jail is None:
        return path
    setting, hide = _settings.live_value("JAIL_BIND") or (), _settings.live_value("JAIL_HIDE")
    layout = _Layout(jail, setting, hide)
    *links, real = layout.reach(str(path))
    theirs = _trees([str(jail.private), *layout.explicit.values()])
    if any(_in(link, theirs) and not layout.hidden(link) for link in links):
        try:
            return jail.confine(Path(real), setting=setting, hide=hide)
        except JailError as exc:
            said = msgs.JAIL_LINK_HIDDEN if layout.hidden(real) else msgs.JAIL_LINK_OUTSIDE
            raise PermissionError(said.format(path=path, target=real)) from exc
    return JailPath(real)


_left_out: set[str] = set()


def follows(*found: Path) -> bool:
    """Whether `named` takes every one of ``found``. What js can run without
    is left out when it does not, which is said once."""
    try:
        for path in found if active() is not None else ():
            named(path)
    except PermissionError as exc:
        if str(exc) not in _left_out:
            _left_out.add(str(exc))
            msgs.warn(msgs.JAIL_LEFT_OUT, error=exc)
        return False
    return True


def left_out(setting: object) -> list[msgs.Said]:
    """What to say of each bind, with `JAIL_BIND` as ``setting``, that goes through a
    link in DIR: what it leads to, which the jail does not show (`_Layout.led_out`)."""
    said: list[msgs.Said] = []
    if (jail := active()) is not None:
        layout = _Layout(jail)
        for bind in jail.binds(setting):
            if layout.led_out(str(bind.path)):
                try:
                    named(bind.path)
                except PermissionError as exc:
                    said.append(msgs.JAIL_LEFT_OUT.said(error=exc))
    return said


def root_view(source: object) -> str:
    """The jail's root view for ``source``, a tool context or a jailed
    process's record: its `JAIL_ROOT`, or with `auto` its model's
    `MODEL_POLICY` jail_root, else `full`."""
    return model_policy.jail_root(getattr(source, "jail_root", "auto"), getattr(source, "model", ""),
                                  getattr(source, "model_policy", None))


def shape(source: object) -> tuple:
    """The settings a long-running jailed process (a kernel, a terminal
    session) is built from, as its record or a tool context holds them:
    JAIL_BIND, JAIL_HIDE, the kept environment (None for all of it, with
    PARANOID_MODE off), JAIL_ENV and the root view. A process started under another shape
    than the context's now must not run anything more. Without a jail there
    is nothing they shape."""
    if active() is None:
        return ()
    hide = getattr(source, "jail_hide", None)
    kept = (tuple(getattr(source, "shell_env_allow", None) or getattr(source, "env_allow", ()) or ())
            if paranoid.filters_environment(source) else None)
    return (tuple(getattr(source, "jail_bind", ()) or ()),
            tuple(hide) if hide is not None else None,
            kept,
            tuple(getattr(source, "jail_env", ()) or ()) if kept is None else (),
            root_view(source))


def shown(text: str) -> str:
    """``text`` as `Jail.shown` writes it under a jail, else itself."""
    jail = active()
    return text if jail is None else jail.shown(text)


def hider(context: object) -> Callable[[Path], bool]:
    """Under a jail, a test of whether a path, with its symlinks resolved,
    lies in a `JAIL_HIDE` path of ``context``; the paths are read once."""
    jail = active()
    if jail is None:
        return lambda path: False
    test = jail.hidden_test(getattr(context, "jail_hide", None))
    return lambda path: test(real_path(Path(path)))


def hidden_under(root: Path, context: object) -> list[Path]:
    """Under a jail, the `JAIL_HIDE` paths of ``context`` inside host
    directory ``root``: what a tool walking ``root`` on the host leaves out."""
    jail = active()
    if jail is None:
        return []
    inside = _trees([os.path.realpath(root)])
    return [Path(h) for h in _Layout(jail, hide=getattr(context, "jail_hide", None)).hides if _below(h, inside)]


# The tool-results directories of the chats this process works for
# (`share_results`), each shown read-only in the jail.
_RESULT_DIRS: dict[Path, None] = {}


def share_results(directory: Path) -> None:
    """Show ``directory``, a chat's `tool-results/`, read-only to every
    jailed command and file tool of this process from now on."""
    _RESULT_DIRS[Path(directory)] = None


def shown_dir(directory: Path, chat: Path | None) -> Path:
    """``directory``, where a tool leaves its pictures for ``chat``, shown to
    the jail so they can be read back; with no chat, one of its name in the
    scratch directory, which the jail shows."""
    if chat is None and active() is not None:
        return scratch_dir() / directory.name
    share_results(directory)
    return directory


def _results_dirs() -> list[str]:
    """The directories of spilled tool results, every shared chat's, each made
    when missing. A run that saves no chat spills into the jail's own scratch
    directory, which needs no bind."""
    for directory in _RESULT_DIRS:
        with contextlib.suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
    return list(dict.fromkeys(map(os.path.realpath, _RESULT_DIRS)))


def scratch_dir() -> Path:
    """Where js puts a scratch file a jailed command must read: the jail's
    private directory (read-only inside, at the host path), else js's scratch directory."""
    jail = active()
    return jail.private if jail is not None else paths.tmp_dir()


# What a command that changes nothing has beside read-only mounts: no network,
# no other process to signal, and its own empty /dev/shm for its temp files.
_SEALED = ["--unshare-net", "--unshare-pid", "--unshare-ipc", "--setenv", "TMPDIR", "/dev/shm"]


def _read_only(argv: list[str]) -> list[str]:
    """``argv`` where it can read all this user can and change nothing: every
    mount read-only, `_SEALED`, and no unix socket made outside to connect
    to, a daemon's or a terminal's (`_SOCKET_GUARD` with nothing granted)."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise JailError("a read-only shell needs bwrap (bubblewrap), which is not on PATH")
    return [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", *_SEALED, "--",
            sys.executable, "-I", "-S", "-c", _SOCKET_GUARD, "--allow", "--", *argv]


def wrap(argv: list[str], context: object, *, cwd: Path | str | None = None,
         env: dict[str, str] | None = None, extra_ro: tuple[Path, ...] = (),
         extra_rw: tuple[Path, ...] = (), ignore_sigint: bool = False,
         tty: bool = False, gpu: bool = False, map_env: bool = True, read_only: bool = False) -> list[str]:
    """``argv`` to run in the jail when there is one, else ``argv`` itself,
    or with ``read_only`` a command that can change nothing (`_read_only`).
    ``env`` is the environment the command gets; its PATH decides which PATH
    directories are bound back, and under a jail it is given the context's
    `JAIL_ENV` variables. ``context`` is the ToolContext whose `JAIL_BIND`,
    `JAIL_HIDE` and `JAIL_ENV` apply, and whose `JAIL_ROOT` and model decide
    the root view (`root_view`). Callers with a resolved environment
    snapshot pass ``map_env=False``; a command on a terminal passes
    ``tty=True``, a browser ``gpu=True`` (`Jail.argv`)."""
    jail = active()
    if jail is None:
        return _read_only(argv) if read_only else list(argv)
    jail.guard(getattr(context, "cwd", None))
    if env is not None and map_env:
        apply_environment_map(env, context)
    if env is not None:
        drop_hidden_preloads(env, context)
    path_value = (env if env is not None else os.environ).get("PATH", "")
    return jail.argv(list(argv), cwd=cwd, env_path=path_value,
                     setting=getattr(context, "jail_bind", ()),
                     extra_ro=extra_ro, extra_rw=extra_rw, ignore_sigint=ignore_sigint, tty=tty, gpu=gpu,
                     hide=getattr(context, "jail_hide", None), view=root_view(context), read_only=read_only)


@contextlib.contextmanager
def browser_launcher(program: Path, context: object, env: dict[str, str]) -> Iterator[str]:
    """A script that runs the browser ``program`` in the jail with the
    arguments it is given: Playwright starts it itself, in ``env``. It is gone
    afterwards, and lies in the host's ~/.js/tmp, where no jailed command
    can change it. It sees the operator's fonts and their caches: without
    those it reads every font on the machine at each start, for seconds."""
    home = paths.user_home()
    fonts = (Path("/var/cache/fontconfig"), home / ".cache" / "fontconfig", home / ".local" / "share" / "fonts")
    argv = wrap([str(program)], context, cwd=getattr(context, "cwd", None), env=env,
                extra_ro=(program.parent, *fonts), gpu=True)
    fd, name = tempfile.mkstemp(prefix="jail-run-", dir=paths.tmp_dir())
    script = Path(name)
    try:
        with open(fd, "w", encoding="utf-8") as file:
            file.write(f'#!/bin/sh\nexec {shlex.join(argv)} "$@"\n')
        script.chmod(0o700)
        yield str(script)
    finally:
        script.unlink(missing_ok=True)


def drop_hidden_preloads(env: dict[str, str], context: object) -> None:
    """``env``'s LD_PRELOAD without the libraries the jail does not show: a
    js started under a board worker inherits the worker's preload of the
    board shim in ~/.js, which ld.so cannot open in the jail and says so for
    every program the command starts. ``context`` gives the jail's binds and
    hidden paths. Nothing changes outside a jail."""
    jail = active()
    if jail is None or not env.get("LD_PRELOAD"):
        return
    kept = []
    for entry in env["LD_PRELOAD"].replace(":", " ").split():
        with contextlib.suppress(JailError):
            jail.confine(Path(entry), setting=getattr(context, "jail_bind", ()),
                         hide=getattr(context, "jail_hide", None))
            kept.append(entry)
    if kept:
        env["LD_PRELOAD"] = " ".join(kept)
    else:
        env.pop("LD_PRELOAD")


def clear_stale_private_dirs(*, owner_pid: int | None = None) -> None:
    """Remove the private directories of js processes that are gone."""
    if not _settings.live_value("JAIL_CLEAN_PRIVATE_DIRS"):
        return
    root = paths.jail_private_root()
    if not root.is_dir():
        return
    entries = root.iterdir() if owner_pid is None else root.glob(f"{owner_pid}-*")
    for entry in entries:
        pid_text = entry.name.split("-", 1)[0]
        if not pid_text.isdigit():
            continue
        try:
            os.kill(int(pid_text), 0)
        except ProcessLookupError:
            shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _linked_hides(layout: _Layout) -> tuple[str, ...]:
    """What the `JAIL_HIDE` entries that are links in DIR name, now or in an
    earlier jail: a jailed command can move such a link, and what it named
    would show. Remembered in the js home."""
    known = paths.home() / "var" / "lib" / "jail-links"
    seen = known.read_text(encoding="utf-8").splitlines() if known.is_file() else []
    new = [real for entry in layout._hide_entries if layout.led_out(entry) and (real := layout.real(entry)) not in seen]
    if new:
        known.parent.mkdir(parents=True, exist_ok=True)
        known.write_text("".join(f"{path}\n" for path in [*seen, *new]), encoding="utf-8")
    return tuple(path for path in [*seen, *new] if _below(path, layout.dir))


def distrust(directory: Path | str) -> None:
    """Take ``directory`` as DIR before anything in it is read: from here on
    its files do not open the jail (`paths.in_jail_dir`), and js's own PATH
    leaves out its directories, where a jailed command can have put a `git`."""
    if paths.jail_dir == (root := real_path(Path(directory))):
        return
    paths.jail_dir = root
    full = os.environ.get(paranoid.FULL_PATH) or os.environ.get("PATH", "")
    own = os.pathsep.join(entry for entry in full.split(os.pathsep) if os.path.isabs(entry) and not paths.in_jail_dir(entry))
    if own != full:
        os.environ.setdefault(paranoid.FULL_PATH, full)
        os.environ["PATH"] = own


def enter(directory: Path | str, *, setting: object = (), hide: object = None,
          added: list[Bind] | None = None) -> Jail:
    """Put this process's tools in a jail at ``directory``. Raises JailError
    with one line when it cannot: no bwrap, a bad DIR, a failing self-test.
    The self-test builds the jail with the run's `JAIL_BIND` (``setting``) and
    `JAIL_HIDE` (``hide``; None is the stock list), and any
    ``added`` binds restored from a live workspace."""
    global ACTIVE
    import marshal
    from importlib.util import MAGIC_NUMBER

    root = real_path(Path(directory).expanduser())
    if not root.is_dir():
        raise JailError(msgs.JAIL_SETTING_C_TARGET_IS_NOT_A_DIRECTORY.format(directory=directory))
    if root == Path("/"):
        raise JailError(msgs.JAIL_SETTING_C_IS_NOT_A_JAIL_NAME_A.format())
    distrust(root)
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise JailError(msgs.JAIL_SETTING_C_RUNS_TOOLS_UNDER_BUBBLEWRAP_AND_BWRAP.format())
    clear_stale_private_dirs()
    private_root = paths.jail_private_root()
    private_root.mkdir(parents=True, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=private_root))
    jail = Jail(root=root, bwrap=bwrap, private=private, added=list(added or ()))
    jail.linked = _linked_hides(_Layout(jail, hide=hide))
    inside = next((h for h in _Layout(jail, hide=hide).hides if root.is_relative_to(h)), None)
    if inside is not None:
        jail.cleanup()
        raise JailError(msgs.JAIL_SETTING_C_IS_INSIDE_A_PATH_HIDDEN_IN.format(directory=directory, inside=inside))
    jail.tmp.mkdir()
    jail.js_tmp.mkdir()
    guard = private / "guard.pyc"
    guard.write_bytes(MAGIC_NUMBER + bytes(12) + marshal.dumps(compile(_SOCKET_GUARD, "guard", "exec")))
    jail.guard_program = (str(guard),)
    jail.guard()
    failure = jail.hold(setting=setting, hide=hide)
    if failure is not None:
        jail.cleanup()
        raise JailError(msgs.JAIL_SETTING_C_BUBBLEWRAP_CANNOT_START_A_JAIL.format(failure=failure))
    if ACTIVE is not None:
        ACTIVE.cleanup()
    ACTIVE = jail
    os.environ["JS_JAIL"] = str(jail.root)
    atexit.register(jail.cleanup)
    return jail


def leave() -> None:
    """Take this process's tools out of the jail."""
    global ACTIVE
    if ACTIVE is not None:
        ACTIVE.cleanup()
    ACTIVE = None
    os.environ.pop("JS_JAIL", None)
    paths.jail_dir = None
    if (full := os.environ.pop(paranoid.FULL_PATH, None)) is not None:
        os.environ["PATH"] = full
