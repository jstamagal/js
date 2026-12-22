"""`js -C DIR`: the jail that keeps the agent's tools inside DIR.

The jail keeps the agent's tools, and the model driving them, inside DIR.
Under `-C`:

- every command a tool starts (shell, kernel, terminal, wiki converters) runs
  under bubblewrap. The system is read-only: the host's whole / in the `full`
  root view, only the `JAIL_SYSTEM_DIRS` entries of / (with a fresh /proc) in
  the `system` view (`JAIL_ROOT`, by default the model's `MODEL_POLICY`
  jail_root, `root_view`). `/home` and the operator's home
  are empty tmpfs mounts, and so is `/run/user`. A network filesystem
  mount shows as an empty directory: its parent gets the tmpfs and the
  parent's other entries are bound back, so nothing is mounted on the
  network mount itself (a dead server would stall that). The jail's `/tmp` and `~/.js/tmp` are directories private
  to this js process. DIR is bound read-write at its real path. The PATH
  directories, rustup's toolchains and the kernel's interpreter under a hidden
  tree or the host's `/tmp`, the `JAIL_BIND` entries and the `/jail add`
  binds are bound back.
  Each `JAIL_HIDE` path (~/.js, ~/.ssh and the like) those binds would show
  is mounted empty, so a jail rooted at $HOME still shows no keys. The
  network is shared, so a TCP listener on the host is reachable.
- no jailed command reaches a host daemon that would act for it outside the
  jail: each runs in a Landlock domain (`_SOCKET_GUARD`) that refuses to
  connect it to the `DAEMON_SOCKETS` (docker, containerd, podman, libvirt,
  incus, lxd), to any unix socket inside a `JAIL_BIND` or `/jail add` bind
  made outside the jail, and to any abstract unix socket made outside the jail
  (an X11 display, an ICE session). bwrap's no_new_privs stops sudo, pkexec
  and every setuid program.
- the file tools resolve every path and refuse one outside DIR and the bound
  paths (`confine`). Their results name the jail's /tmp and ~/.js/tmp as the
  jail shows them, not the private directory behind them (`shown`).
- what configures the run from inside DIR is not the jailed agent's to
  change: each setup layer js reads there (a project `.js/`, with its
  settings.json, jsrc,
  hooks, agents and tools.yaml) is bound read-only on top of DIR
  (`Jail.guarded`), unless a `JAIL_BIND` or `/jail add` entry opens it.

The stock jail is process-wide; assemblies can scope their own jail state.
The operator's `exec` commands (js/hookexec.py) are not tools and run on the
host.
"""

from __future__ import annotations

import atexit
import contextlib
import itertools
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from . import messages as msgs, model_policy, paranoid, paths, settings, settings as _settings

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
_IGNORE_SIGINT = ["/bin/sh", "-c", 'trap "" INT; exec "$@"', "sh"]
# A terminal's ^C and ^\ go to its whole foreground process group: bwrap's
# monitor too, and its death takes the command with it (--die-with-parent).
# The monitor ignores them; `_SOCKET_GUARD --tty` gives the command back the
# default action before it starts, so they are the command's to handle.
_TTY_SIGNALS_TO_COMMAND = ["/bin/sh", "-c", 'trap "" INT QUIT; exec "$@"', "sh"]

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
_SOCKET_GUARD = """\
import ctypes, os, signal, stat, struct, sys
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

attr = struct.pack("=QQQ", RESOLVE_UNIX | REFER, 0, 1)
ruleset = c.syscall(L(444), attr, L(len(attr)), L(0))
if ruleset < 0:
    fail("landlock_create_ruleset")

def grant(path, access=RESOLVE_UNIX):
    try:
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        if not stat.S_ISLNK(os.fstat(fd).st_mode):
            c.syscall(L(445), L(ruleset), L(1), struct.pack("=Qi", access, fd), L(0))
    finally:
        os.close(fd)

way = set()
for path in deny:
    while path != "/":
        path = os.path.dirname(path)
        way.add(path)
for directory in way:
    try:
        names = os.listdir(directory)
    except OSError:
        continue
    for name in names:
        path = os.path.join(directory, name)
        if path not in way and path not in deny:
            grant(path)
for path in allow:
    if path not in way:
        grant(path)
grant("/", REFER)
if c.prctl(38, L(1), L(0), L(0), L(0)) or c.syscall(L(446), L(ruleset), L(0)):
    fail("landlock_restrict_self")
os.close(ruleset)
if tty:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
try:
    os.execvp(argv[0], argv)
except OSError as exc:
    sys.stderr.write("js: " + argv[0] + ": " + exc.strerror + "\\n")
    os._exit(127)
"""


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


def parse_bind(spec: str) -> Bind:
    """``path``, ``path:ro`` or ``path:rw``. The path is absolute or starts
    with ``~``. Raises ValueError."""
    text = str(spec).strip()
    rw = False
    for suffix, writable in ((":rw", True), (":ro", False)):
        if text.endswith(suffix):
            text, rw = text[: -len(suffix)], writable
            break
    if not text:
        raise ValueError(msgs.JAIL_SETTING_EMPTY_BIND.format(spec=spec))
    path = Path(os.path.expanduser(text))
    if not path.is_absolute():
        raise ValueError(msgs.JAIL_SETTING_BIND_PATH_MUST_BE_ABSOLUTE_OR_START.format(spec=spec))
    return Bind(Path(os.path.abspath(path)), rw)


def parse_binds(specs) -> list[Bind]:
    """The `JAIL_BIND` setting's value as binds. Raises ValueError."""
    if not isinstance(specs, (list, tuple)):
        raise ValueError(msgs.JAIL_SETTING_JAIL_BIND_IS_A_JSON_LIST_OF.format())
    return [parse_bind(item) for item in specs]


def parse_hide(spec: str) -> Path:
    """One `JAIL_HIDE` entry: a path, absolute or starting with ``~``.
    Raises ValueError."""
    text = str(spec).strip()
    path = Path(os.path.expanduser(text)) if text else Path()
    if not text or not path.is_absolute():
        raise ValueError(msgs.JAIL_SETTING_HIDE_PATH_MUST_BE_ABSOLUTE_OR_START.format(spec=spec))
    return Path(os.path.abspath(path))


def parse_hides(specs) -> list[Path]:
    """The `JAIL_HIDE` setting's value as paths. Raises ValueError."""
    if not isinstance(specs, (list, tuple)):
        raise ValueError(msgs.JAIL_SETTING_JAIL_HIDE_IS_A_JSON_LIST_OF.format())
    return [parse_hide(item) for item in specs]


def _default_hides() -> tuple[str, ...]:
    return tuple(settings.default_value("JAIL_HIDE") or ())


def real_path(path: Path) -> Path:
    """``path`` with symlinks resolved, or as given when it cannot be."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(path))


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def reach(path: Path) -> list[Path]:
    """The paths to bind so ``path`` resolves in the jail as it does on the
    host: each symlinked directory met on the way, where it is met, and the
    path it finally resolves to."""
    out: list[Path] = []
    current = Path(os.path.abspath(path))
    for _ in range(40):
        walked = Path(current.anchor)
        for index, part in enumerate(current.parts[1:], 1):
            walked = walked / part
            if walked.is_symlink():
                rest = current.parts[index + 1:]
                if rest:
                    out.append(walked)
                current = Path(os.path.normpath(walked.parent / os.readlink(walked))).joinpath(*rest)
                break
        else:
            out.append(current)
            return out
    return out


def operator_homes() -> list[Path]:
    """The operator's home, by $HOME and by the password database."""
    homes = [real_path(paths.user_home())]
    with contextlib.suppress(KeyError, OSError):
        homes.append(real_path(Path(pwd.getpwuid(os.getuid()).pw_dir)))
    return list(dict.fromkeys(homes))


@dataclass(frozen=True)
class _Mount:
    device: str          # major:minor
    root: Path           # the directory of the filesystem mounted here
    point: Path
    fstype: str


def _unescape(text: str) -> str:
    """Undo mountinfo's octal escapes (`\\040` is a space)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


def _mounts() -> list[_Mount]:
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return []
    mounts: list[_Mount] = []
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields, tail = left.split(), right.split()
        if not sep or len(fields) < 5 or not tail:
            continue
        mounts.append(_Mount(fields[2], Path(_unescape(fields[3])), Path(_unescape(fields[4])), tail[0]))
    return mounts


def _network_mount_points(mounts: list[_Mount]) -> set[Path]:
    """Network mounts, including idle automounts identified by fstab."""
    network = {m.point for m in mounts if m.fstype in NETWORK_FS}
    automounts = {m.point for m in mounts if m.fstype == "autofs"}
    if automounts:
        try:
            lines = Path("/etc/fstab").read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            fields = line.split()
            if len(fields) >= 3 and not line.lstrip().startswith("#") and fields[2] in NETWORK_FS:
                point = Path(_unescape(fields[1]))
                if point in automounts:
                    network.add(point)
    return network


def _other_views(tree: Path, mounts: list[_Mount]) -> list[Path]:
    """Other paths that show the same directory as ``tree``: a home on a btrfs
    subvolume is also reachable where the whole filesystem is mounted."""
    holders = [m for m in mounts if _under(tree, m.point)]
    if not holders:
        return []
    holder = max(holders, key=lambda m: len(m.point.parts))
    target = holder.root / tree.relative_to(holder.point)
    views: list[Path] = []
    for mount in mounts:
        if mount is holder or mount.device != holder.device or not _under(target, mount.root):
            continue
        views.append(mount.point / target.relative_to(mount.root))
    return views


def _binds_whole_root(network: set[Path]) -> bool:
    """Whether the jail's / can be the host / bound whole: no network mount
    sits directly in /, where nothing above it could cover it."""
    return not any(point.parent == Path("/") for point in network)


def system_dirs() -> list[Path]:
    """The entries of / the system view shows (`JAIL_SYSTEM_DIRS`)."""
    return [Path(value) for value in _settings.live_value("JAIL_SYSTEM_DIRS") or ()]


def unshown_roots(view: str) -> list[Path]:
    """The entries of the host's / that the jail's / leaves out: none in the
    `full` view; in the `system` view every one `JAIL_SYSTEM_DIRS` does not
    name. Read from /'s own listing, nothing statted."""
    if view != "system":
        return []
    shown = set(system_dirs())
    try:
        names = os.listdir("/")
    except OSError:
        return []
    return [Path("/", name) for name in sorted(names) if Path("/", name) not in shown]


def _root_args(network: set[Path], view: str = "full") -> list[str]:
    """bwrap arguments for the jail's /, on bwrap's own root (made read-only
    at the end) unless the host / is bound whole.

    `full`: the host / bound read-only, or, with a network mount directly in
    /, each other entry of / bound one by one and the mount an empty
    directory. `system`: only the `JAIL_SYSTEM_DIRS` entries, a symlink as
    the same symlink, and a fresh /proc. Read from /'s own listing; no
    network mount is looked into."""
    if view == "system":
        out = []
        for path in system_dirs():
            if path in network:
                out += ["--dir", str(path)]
            elif path.is_symlink():
                out += ["--symlink", os.readlink(path), str(path)]
            else:
                out += ["--ro-bind-try", str(path), str(path)]
        return [*out, "--proc", "/proc"]
    if _binds_whole_root(network):
        return ["--ro-bind", "/", "/"]
    out: list[str] = []
    for entry in os.scandir("/"):
        path = Path(entry.path)
        if path in network:
            out += ["--dir", str(path)]
        elif entry.is_symlink():
            out += ["--symlink", os.readlink(path), str(path)]
        else:
            out += ["--ro-bind-try", str(path), str(path)]
    return out


def _network_parents(network: set[Path], other_hidden: list[Path]) -> list[Path]:
    """The directories `_mask_network_mounts` puts a tmpfs on: the parent of
    each network mount outside ``other_hidden`` and outside another network
    mount, outermost only, / left to `_root_args`."""
    parents: list[Path] = []
    for point in sorted(network, key=lambda p: len(p.parts)):
        if any(_under(point, tree) for tree in other_hidden) or point.parent == point:
            continue
        # A mount inside another network mount goes with the outer one, and
        # its parent (inside the outer mount) is never listed.
        if any(other != point and _under(point, other) for other in network):
            continue
        parent = point.parent
        if parent == Path("/"):
            continue  # `_root_args` leaves it out of the jail's /
        if not any(_under(parent, done) for done in parents):
            parents.append(parent)
    return parents


def _mask_network_mounts(network: set[Path], other_hidden: list[Path]) -> list[str]:
    """bwrap arguments that leave every network mount out of the jail without
    mounting anything on it: mounting over a mount point looks the mount up,
    and a dead NFS server stalls that lookup for seconds on every command.
    The mount's parent directory gets a tmpfs instead, and the parent's other
    entries are bound back, read from the parent's own listing (no stat of a
    network mount). A mount inside another hidden tree needs nothing."""
    out: list[str] = []
    for parent in _network_parents(network, other_hidden):
        out += ["--tmpfs", str(parent), *_bind_back(parent, network)]
    return out


def _read_only_covers(argv: list[str], covers: list[Path]) -> list[str]:
    """``--remount-ro`` for each tmpfs in ``covers`` that bwrap ``argv``
    still shows: a tmpfs that stands in for a read-only directory (its
    entries bound back) is made read-only once everything is mounted in it.
    One with a later mount at or above it is left as it is: that mount is
    what shows there now."""
    mount_ops = {"--tmpfs": 1, "--bind": 2, "--bind-try": 2, "--ro-bind": 2, "--ro-bind-try": 2}
    out: list[str] = []
    for cover in dict.fromkeys(covers):
        last = max((i for i, arg in enumerate(argv[:-1])
                    if arg == "--tmpfs" and argv[i + 1] == str(cover)), default=None)
        if last is None:
            continue
        later = [Path(argv[i + mount_ops[arg]]) for i, arg in enumerate(argv) if i > last
                 and arg in mount_ops and i + mount_ops[arg] < len(argv)]
        if not any(_under(cover, target) for target in later):
            out += ["--remount-ro", str(cover)]
    return out


def _bind_back(directory: Path, network: set[Path]) -> list[str]:
    """bwrap arguments that show ``directory``'s entries again under a tmpfs,
    leaving out the network mounts in it (each stays an empty directory)."""
    out: list[str] = []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return out
    for entry in entries:
        path = Path(entry.path)
        if path in network:
            out += ["--dir", str(path)]
            continue
        try:
            if entry.is_symlink():
                out += ["--symlink", os.readlink(path), str(path)]
            elif any(_under(point, path) for point in network):
                out += ["--dir", str(path), *_bind_back(path, network)]
            else:
                out += ["--ro-bind-try", str(path), str(path)]
        except OSError:
            continue
    return out


_REBUILD_MAX = 512


def _many_entries(directory: Path) -> bool:
    """Whether ``directory`` holds more than `_REBUILD_MAX` entries."""
    try:
        with os.scandir(directory) as entries:
            return sum(1 for _ in itertools.islice(entries, _REBUILD_MAX + 1)) > _REBUILD_MAX
    except OSError:
        return False


def _toolchain_homes(home: Path) -> list[Path]:
    """Trees a PATH shim reads its toolchains from: rustup's ``cargo`` and
    ``rustc`` in /usr/bin find theirs under RUSTUP_HOME, ~/.rustup by default."""
    rustup = Path(os.environ.get("RUSTUP_HOME") or home / ".rustup")
    return [real_path(rustup)] if rustup.is_dir() else []


def _is_dir(path: Path) -> bool:
    return path.is_dir()


def hidden_roots() -> list[Path]:
    """The trees the jail replaces with an empty tmpfs, outermost first:
    /home, the operator's home, /run/user, every network filesystem, and every
    other mount that shows one of those.

    A mount point is taken from the mount table as it is, never statted: a
    dead network mount would block the stat, and with it every jailed
    command. A path inside a tree already in the list is not statted either."""
    mounts = _mounts()
    points = {m.point for m in mounts}
    base = [Path(value) for value in _settings.live_value("JAIL_BASE_HIDDEN_DIRS")]
    if _settings.live_value("JAIL_HIDE_OPERATOR_HOME"):
        base[1:1] = operator_homes()
    if _settings.live_value("JAIL_HIDE_NETWORK_FILESYSTEMS"):
        base.extend(_network_mount_points(mounts))
    candidates = [*base, *(view for tree in base for view in _other_views(tree, mounts))]
    roots: list[Path] = []
    for candidate in sorted(dict.fromkeys(candidates), key=lambda p: len(p.parts)):
        if candidate == Path("/") or any(_under(candidate, root) for root in roots):
            continue
        if candidate not in points and not _is_dir(candidate):
            continue
        roots.append(candidate)
    return roots


@dataclass
class Jail:
    root: Path
    bwrap: str
    private: Path                       # holds the jail's /tmp and ~/.js/tmp
    added: list[Bind] = field(default_factory=list)   # /jail add binds
    tmp_covered: bool = False           # the last command's /tmp is a read-only bind
    # The setup layers inside DIR, read-only in the jail (`guard`), and the
    # working directories they were looked up for.
    guarded: list[Bind] = field(default_factory=list)
    _guarded_for: set[Path] = field(default_factory=set, repr=False)
    entered: float = field(default_factory=time.time)   # when the jail was made
    # This process made `private` and removes it; an adopted jail (`adopt`)
    # shares its parent's and leaves it to the parent.
    owns_private: bool = True

    @property
    def tmp(self) -> Path:
        return self.private / "tmp"

    @property
    def js_tmp(self) -> Path:
        return self.private / "js-tmp"

    # --- what is visible -------------------------------------------------

    def binds(self, setting: object = ()) -> list[Bind]:
        """The guarded setup layers, then the `JAIL_BIND` entries and the
        `/jail add` binds, which win over them: an entry that names a guarded
        layer opens it. Invalid entries in ``setting`` are skipped; `/set`
        refuses them."""
        out: list[Bind] = []
        for item in setting or ():
            with contextlib.suppress(ValueError):
                out.append(parse_bind(item))
        named = {real_path(bind.path) for bind in (*out, *self.added)}
        return [*(bind for bind in self.guarded if bind.path not in named), *out, *self.added]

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
            if not _under(real, self.root) or any(real == bind.path for bind in self.guarded):
                continue
            with contextlib.suppress(OSError):
                if os.stat(real).st_ctime < self.entered:
                    self.guarded.append(Bind(real, False))

    def hides(self, hide: object = None) -> list[Path]:
        """The `JAIL_HIDE` paths as the host resolves them; None is the
        stock list. Invalid entries are skipped; `/set` refuses them."""
        out = [real_path(path) for path in self._hide_entries(hide)]
        # The same directory where another mount shows it (a home on a btrfs
        # subvolume, a bind mount elsewhere) is hidden there too.
        mounts = _mounts()
        out += [view for path in list(out) for view in _other_views(path, mounts)]
        out = list(dict.fromkeys(out))
        # A path inside another hidden path goes with the outer one.
        return [h for h in out if not any(other != h and _under(h, other) for other in out)]

    def _hide_entries(self, hide: object) -> list[Path]:
        """The valid `JAIL_HIDE` entries as written; None is the stock list."""
        out: list[Path] = []
        for item in _default_hides() if hide is None else hide or ():
            with contextlib.suppress(ValueError):
                path = parse_hide(item)
                out.append(path)
                if path == paths.default_home():
                    out.append(paths.home())
        return out

    def hidden_test(self, hide: object = None) -> Callable[[Path], bool]:
        """`hidden` with the `JAIL_HIDE` paths read once, for a tool that
        asks about every entry of a walk."""
        own = [real_path(self.private), *(b.path for b in _results_binds())]
        named = [real_path(entry.parent) / entry.name for entry in self._hide_entries(hide)]
        hidden = [*self.hides(hide), *named]
        return lambda real: (any(_under(real, h) for h in hidden)
                             and not any(_under(real, area) for area in own))

    def hidden(self, real: Path, hide: object = None) -> bool:
        """Whether host path ``real`` lies in a `JAIL_HIDE` path, outside js's
        own directories there (the private dir, spilled tool results). An
        entry that is a symlink is hidden by its own name too, for a tool
        that does not follow the last component (remove)."""
        return self.hidden_test(hide)(real)

    def hidden_under(self, root: Path, hide: object = None) -> list[Path]:
        """The `JAIL_HIDE` paths inside host directory ``root``, for a tool
        that walks it on the host."""
        real_root = real_path(root)
        return [h for h in self.hides(hide) if h != real_root and _under(h, real_root)]

    def _areas(self, setting: object) -> list[Bind]:
        """Every tree a file tool may reach, as the host sees it."""
        explicit = [Bind(self.root, True), *self.binds(setting)]
        areas = [Bind(self.root, True), Bind(self.private, True)]
        areas += [Bind(real_path(b.path), b.rw) for b in self.binds(setting)]
        areas += _results_binds()
        # A PATH directory inside DIR or a bind is not bound back read-only by
        # `argv` (its `covered` check), so it keeps that bind's access here too.
        areas += [Bind(p, False) for p in self._path_dirs(os.environ.get("PATH", ""))
                  if not any(_under(p, real_path(b.path)) for b in explicit)]
        return list({area.path: area for area in areas}.values())

    def _path_dirs(self, path_value: str) -> list[Path]:
        """PATH directories that sit in a hidden tree or under the host /tmp
        (the ones `argv` binds back), resolved."""
        hidden = hidden_roots()
        out: list[Path] = []
        for entry in path_value.split(os.pathsep):
            if not entry or not os.path.isabs(entry):
                continue
            real = real_path(Path(entry))
            if real.is_dir() and (any(_under(real, h) for h in hidden) or Path("/tmp") in real.parents):
                out.append(real)
        return list(dict.fromkeys(out))

    def _path_binds(self, path_value: str) -> list[Path]:
        """What to bind so every PATH directory resolves in the jail."""
        out: list[Path] = []
        for entry in path_value.split(os.pathsep):
            if entry and os.path.isabs(entry) and os.path.isdir(entry):
                out += reach(Path(entry))
        return out

    def host_path(self, path: Path, setting: object = ()) -> Path:
        """``path`` as the host sees it: under the jail's /tmp or ~/.js/tmp it
        names a file in the private directory, anywhere else itself."""
        path = Path(os.path.abspath(path))
        # `argv` binds the private ~/.js/tmp last, over DIR and every bind.
        js_tmp = paths.tmp_root()
        if _under(path, js_tmp):
            return self.js_tmp / path.relative_to(js_tmp)
        if any(_under(path, b.path) or _under(path, real_path(b.path))
               for b in [Bind(self.root), *self.binds(setting)]):
            return path
        # A hidden tree stays hidden even where it sits under /tmp.
        if any(_under(path, root) for root in hidden_roots()):
            return path
        if _under(path, Path("/tmp")):
            # A PATH directory under the host /tmp is bound over the private one.
            if any(_under(real_path(path), d) for d in self._path_dirs(os.environ.get("PATH", ""))):
                return path
            return self.tmp / path.relative_to("/tmp")
        return path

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
        # A host path ends where a file name character does not follow.
        pattern = "(" + "|".join(re.escape(p) for p in sorted(views, key=len, reverse=True)) + r")(?![\w.-])"
        return re.sub(pattern, lambda m: views[m.group(1)], text)

    def confine(self, path: Path, *, write: bool = False, follow: bool = True,
                setting: object = (), hide: object = None) -> Path:
        """The host path a file tool uses for ``path``. Raises JailError when
        the jail does not show it, or shows it read-only and ``write`` is set."""
        mapped = self.host_path(path, setting)
        absolute = path if path.is_absolute() else Path.cwd() / path
        pending = deque(absolute.parts[1:])
        current = Path("/")
        links = 0
        while pending:
            part = pending.popleft()
            if part == "..":
                current = current.parent
                continue
            current /= part
            if not pending and not follow:
                break
            try:
                target = Path(os.readlink(self.host_path(current, setting)))
            except OSError:
                continue
            links += 1
            if links > 40:
                raise JailError(f'{path} has too many symbolic links')
            current = Path("/") if target.is_absolute() else current.parent
            pending.extendleft(reversed(target.parts[1:] if target.is_absolute() else target.parts))
        resolved = self.host_path(current, setting)
        real = real_path(resolved) if follow else real_path(resolved.parent) / resolved.name
        areas = self._areas(setting)
        # The innermost area containing the path decides, as the innermost
        # mount does inside the jail.
        best: Bind | None = None
        for area in areas:
            if _under(real, area.path) and (best is None or len(area.path.parts) >= len(best.path.parts)):
                best = area
        # The jail's /tmp and ~/.js/tmp hold only what this process's tools put
        # there; a missing path in them is a host path the jail does not show.
        private_miss = (not write and _under(mapped, self.private)
                        and not _under(Path(os.path.abspath(path)), self.private)
                        and not os.path.lexists(real))
        if best is None or private_miss:
            raise JailError(
                f'{path} is outside the jail: js -C keeps the tools in {self.root} and its bound paths'
            )
        if self.hidden(real, hide):
            raise JailError(f'{path} is hidden in the jail (JAIL_HIDE)')
        # Removing or moving a tree takes everything under it, hidden or not.
        if write and any(h != real and _under(h, real) for h in self.hides(hide)):
            raise JailError(f'{path} holds a path hidden in the jail (JAIL_HIDE); a tool may not change it')
        if write and not best.rw:
            raise JailError(f'{path} is read-only in the jail (bound from {best.path})')
        if write and any(not area.rw and area.path != real and _under(area.path, real)
                         for area in areas):
            raise JailError(f'{path} holds a read-only path in the jail; a tool may not change it')
        return real

    def bound(self, path: Path, setting: object = ()) -> bool:
        """Whether ``path`` lies in DIR, a `JAIL_BIND` entry or a /jail add bind."""
        real = real_path(path)
        return any(_under(real, real_path(b.path)) for b in [Bind(self.root), *self.binds(setting)])

    def add(self, bind: Bind) -> None:
        """Show ``bind`` from the next command on (/jail add). A path
        added again takes the new access."""
        self.added = [b for b in self.added if b.path != bind.path] + [bind]

    def drop(self, path: Path) -> bool:
        """Stop showing a /jail add bind. False when ``path`` was not added."""
        kept = [b for b in self.added if b.path != path]
        dropped = len(kept) != len(self.added)
        self.added = kept
        return dropped

    # --- bwrap -------------------------------------------------------------

    def argv(self, argv: list[str], *, cwd: Path | str | None = None, env_path: str = "",
             setting: object = (), extra_ro: tuple[Path, ...] = (),
             extra_rw: tuple[Path, ...] = (), ignore_sigint: bool = False,
             tty: bool = False, hide: object = None, view: str = "full") -> list[str]:
        """``argv`` wrapped to run in the jail, whose / is ``view``
        (`JAIL_ROOT`: `full` or `system`, `_root_args`).

        ``env_path`` is the PATH the command runs with; its directories under a
        hidden tree or the host /tmp are bound back read-only. ``extra_ro``/``extra_rw`` bind
        more paths for this one command (the kernel's interpreter, its sockets).
        Each ``hide`` path (`JAIL_HIDE`) a bind would show is mounted empty
        over it; what js binds inside one is bound again on top. The command
        runs under `_SOCKET_GUARD`, on js's own interpreter. With ``tty`` it
        runs on a terminal: ^C and ^\\ are the command's, not the jail's
        (`_TTY_SIGNALS_TO_COMMAND`)."""
        extra_ro = (*extra_ro, Path(sys.executable), Path(sys.prefix), Path(sys.base_prefix))
        hidden = hidden_roots()
        home = paths.user_home()
        js_tmp = paths.tmp_root()
        js_tmp.mkdir(parents=True, exist_ok=True)
        network = (_network_mount_points(_mounts())
                   if _settings.live_value("JAIL_HIDE_NETWORK_FILESYSTEMS") else set())
        # The entries of / the view leaves out are out of the jail like a
        # hidden tree, but get no tmpfs: nothing shows where they were.
        unshown = unshown_roots(view)
        out = [self.bwrap, "--die-with-parent", "--unshare-ipc", "--unshare-uts",
               "--unshare-cgroup-try", *_root_args(network, view), "--dev", "/dev"]
        out += ["--bind", str(self.tmp), "/tmp"]
        # The host /tmp is replaced whole by the private one: a network mount
        # under it is already out of the jail.
        masked = [*(root for root in hidden if root not in network), Path("/tmp"), *unshown]
        out += _mask_network_mounts(network, masked)
        # A home on a network mount still gets its writable tmpfs: the mask
        # above already covers the mount, so the tmpfs lands on the cover.
        # The homes get theirs in every view: programs write their dotfiles there.
        homes = {Path("/home"), *operator_homes(), Path("/run/user")}
        for root in hidden:
            if root not in homes and any(_under(root, gone) for gone in unshown):
                continue
            if root not in network or (root in homes and not _under(root, Path("/tmp"))):
                out += ["--tmpfs", str(root)]
        out += ["--bind", str(self.js_tmp), str(js_tmp),
                "--bind", str(self.private), str(self.private)]

        explicit = [Bind(self.root, True), *self.binds(setting), *(Bind(Path(p), True) for p in extra_rw)]

        def covered(path: Path) -> bool:
            return any(_under(path, real_path(b.path)) for b in explicit)

        implicit = [Bind(p, False) for p in self._path_binds(env_path)]
        implicit += _results_binds()
        implicit += [Bind(p, False) for p in _toolchain_homes(home)]
        implicit += [Bind(p, False) for extra in extra_ro for p in reach(Path(extra))]
        if unshown:
            # The resolver file /etc/resolv.conf names (systemd-resolved keeps it in /run).
            implicit += [Bind(p, False) for p in reach(Path("/etc/resolv.conf"))]
        # What a JAIL_HIDE path may not cover: js's own binds (spilled tool
        # results, this command's kernel paths), never DIR, a JAIL_BIND or
        # /jail add entry, or a PATH directory.
        candidates = [*_results_binds(),
                      *(Bind(p, False) for extra in extra_ro for p in reach(Path(extra))),
                      *(Bind(Path(p), True) for p in extra_rw)]
        # The host /tmp is replaced by the private one, so a path under it is
        # as unreachable as one in a hidden tree and is bound back. A replaced
        # root itself on PATH is not bound back: it would cover its replacement.
        replaced = [*hidden, Path("/tmp"), *unshown]
        implicit = [b for b in implicit
                    if any(_under(b.path, h) and b.path != h for h in replaced)
                    and not covered(b.path)]
        # Outer paths first, so a bind inside another lands on top of it.
        binds = sorted(dict.fromkeys([*implicit, *explicit]), key=lambda b: len(b.path.parts))
        plan, placeholders = self._mount_plan(hide, binds, candidates, replaced, network, unshown)
        out += plan
        # The selected profile's private tmp and the private directory go on
        # top of DIR, the binds and the blanks.
        out += ["--bind", str(self.js_tmp), str(js_tmp),
                "--bind", str(self.private), str(self.private)]
        out += _read_only_covers(out, [*_network_parents(network, masked), *placeholders])
        # A read-only bind over /tmp (`"/tmp"` in JAIL_BIND, to read files the
        # operator left there) covers the private one; temp files go to the
        # private one where it still shows, under the private directory.
        over_tmp = [b for b in explicit if _under(Path("/tmp"), real_path(b.path))]
        self.tmp_covered = bool(over_tmp) and not max(over_tmp, key=lambda b: len(real_path(b.path).parts)).rw
        if self.tmp_covered:
            out += ["--setenv", "TMPDIR", str(self.tmp)]
        if view == "system" or not _binds_whole_root(network):
            out += ["--remount-ro", "/"]
        if cwd is not None:
            out += ["--chdir", str(cwd)]
        prefix = _IGNORE_SIGINT if ignore_sigint else _TTY_SIGNALS_TO_COMMAND if tty else []
        deny, allow = self._socket_paths(setting, extra_rw)
        guard = [sys.executable, "-I", "-S", "-c", _SOCKET_GUARD, *(["--tty"] if tty else []),
                 *deny, "--allow", *allow]
        return [*prefix, *out, "--", *guard, "--", *argv]

    def _socket_paths(self, setting: object, extra_rw: tuple[Path, ...]) -> tuple[list[str], list[str]]:
        """The paths `_SOCKET_GUARD` denies and allows a jailed command to
        connect beneath. Denied: each `DAEMON_SOCKETS` path that exists, and
        each `JAIL_BIND` and /jail add bind but one that names a socket itself.
        Allowed: DIR, the private /tmp and ~/.js/tmp where the jail shows
        them, and ``extra_rw`` (the kernel's own sockets). Each is named as
        the jail sees it: a rule holds an inode, so one on the private /tmp
        would hold what is mounted under the jail's /tmp too."""
        deny = [real_path(Path(name)) for name in DAEMON_SOCKETS if os.path.lexists(name)]
        for bind in self.binds(setting):
            if os.path.exists(bind.path) and not stat.S_ISSOCK(os.stat(bind.path).st_mode):
                deny += [Path(os.path.abspath(bind.path)), real_path(bind.path)]
        allow = [self.root, self.tmp if self.tmp_covered else Path("/tmp"), paths.tmp_root(),
                 *(Path(p) for p in extra_rw)]
        return [str(p) for p in dict.fromkeys(deny)], [str(p) for p in dict.fromkeys(allow)]

    def _mount_plan(self, hide: object, binds: list[Bind], candidates: list[Bind],
                    replaced: list[Path], network: set[Path] = frozenset(),
                    unshown: list[Path] = ()) -> tuple[list[str], list[Path]]:
        """bwrap arguments for the binds and the `JAIL_HIDE` blanks, in one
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
        the jail's own directories inside a blank are bound back. A hidden
        entry of / that the view leaves out (``unshown``) needs nothing either,
        unless a bind shows it.

        Returns the arguments and the jail paths of the covered parents."""
        hides = [h for h in self.hides(hide)]
        ops: list[tuple[int, int, list[str]]] = []
        for bind in binds:
            # A bind inside a hidden path would show it again, DIR included
            # (`enter` refuses a DIR inside one).
            if any(_under(real_path(bind.path), h) for h in hides):
                continue
            src = str(bind.path)
            ops.append((len(bind.path.parts), 1, ["--bind-try" if bind.rw else "--ro-bind-try", src, src]))

        def area(path: Path) -> Bind | None:
            """The innermost bind showing host path ``path``, or None."""
            holders = [b for b in binds if _under(path, real_path(b.path))]
            return max(holders, key=lambda b: len(real_path(b.path).parts)) if holders else None

        def views(real: Path) -> list[tuple[Path, bool]]:
            """Where in the jail host path ``real`` shows, and whether it is
            writable there: at itself (through a bind or the read-only /) and
            under every bind reached through a symlink."""
            out_views: dict[Path, bool] = {}
            holder = area(real)
            if holder is not None or not any(_under(real, tree) for tree in replaced):
                out_views[real] = holder is not None and holder.rw
            for bind in binds:
                at, real_at = Path(os.path.abspath(bind.path)), real_path(bind.path)
                if at != real_at and _under(real, real_at):
                    out_views.setdefault(at / real.relative_to(real_at), bind.rw)
            return list(out_views.items())

        empty = self.private / "empty"
        placeholders: dict[Path, Path] = {}   # jail path of a covered parent -> host parent
        direct: list[Path] = []               # jail paths blanked where they are
        for hidden in hides:
            if any(_under(hidden, point) for point in network):
                # Out of the jail with its mount unless a bind shows it; a bind
                # inside it is the operator's choice to look it up.
                if area(hidden) is not None and os.path.lexists(hidden):
                    for at, _writable in views(hidden):
                        direct.append(at)
                continue
            if hidden in unshown and area(hidden) is None:
                continue
            exists = os.path.lexists(hidden)
            parent = hidden.parent
            while not os.path.lexists(parent) and parent != parent.parent:
                parent = parent.parent
            # / and a large directory are not rebuilt (bwrap takes 9000
            # arguments at most): their hidden entries are blanked in place.
            in_place = parent == Path("/") or _many_entries(parent)
            for at, writable in views(parent):
                if writable or in_place:
                    if exists:
                        direct.append(at / hidden.relative_to(parent))
                    continue
                placeholders.setdefault(at, parent)
            # A bind of the hidden path itself, through a symlink, is blanked at the link.
            for bind in binds:
                at, real_at = Path(os.path.abspath(bind.path)), real_path(bind.path)
                if at != real_at and _under(real_at, hidden) and exists:
                    direct.append(at)
        hidden_set = set(hides)

        writable_roots = [Path(os.path.abspath(b.path)) for b in binds if b.rw]

        def rebuild(parent: Path, at: Path) -> None:
            """Bind ``parent``'s entries back at ``at`` (under a tmpfs): a
            hidden entry as an empty one, a network mount as an empty
            directory, and an entry holding either rebuilt the same way,
            unless it has more than `_REBUILD_MAX` entries: then it is bound
            whole and its hidden paths are blanked in place. DIR and a
            writable bind are left to their own bind, which goes on top."""
            try:
                entries = list(os.scandir(parent))
            except OSError:
                return
            for entry in entries:
                real_entry, entry_at = parent / entry.name, at / entry.name
                depth = len(entry_at.parts)
                if any(_under(entry_at, root) for root in writable_roots):
                    continue
                try:
                    if real_entry in hidden_set:
                        if entry.is_dir(follow_symlinks=False):
                            ops.append((depth, 0, ["--dir", str(entry_at)]))
                        else:
                            if not empty.exists():
                                empty.touch(mode=0o444)
                            ops.append((depth, 0, ["--ro-bind", str(empty), str(entry_at)]))
                    elif real_entry in network:
                        ops.append((depth, 0, ["--dir", str(entry_at)]))
                    elif entry.is_symlink():
                        ops.append((depth, 0, ["--symlink", os.readlink(real_entry), str(entry_at)]))
                    elif (not any(_under(p, real_entry) for p in network)
                          and any(_under(p, real_entry) for p in hidden_set)
                          and _many_entries(real_entry)):
                        ops.append((depth, 0, ["--ro-bind-try", str(real_entry), str(entry_at)]))
                        direct.extend(entry_at / p.relative_to(real_entry) for p in hidden_set
                                      if _under(p, real_entry) and os.path.lexists(p))
                    elif any(_under(p, real_entry) for p in (*hidden_set, *network)):
                        ops.append((depth, 0, ["--dir", str(entry_at)]))
                        rebuild(real_entry, entry_at)
                    else:
                        ops.append((depth, 0, ["--ro-bind-try", str(real_entry), str(entry_at)]))
                except OSError:
                    continue

        for at, parent in placeholders.items():
            if any(_under(parent, point) for point in network) or at in network:
                continue
            ops.append((len(at.parts), 2, ["--tmpfs", str(at)]))
            rebuild(parent, at)
        out: list[str] = []
        for _depth, _order, args in sorted(ops, key=lambda op: (op[0], op[1])):
            out += args
        if direct and not empty.exists():
            empty.touch(mode=0o444)
        for target in sorted(dict.fromkeys(direct), key=lambda p: len(p.parts)):
            out += (["--tmpfs", str(target)] if real_path(target).is_dir()
                    else ["--ro-bind", str(empty), str(target)])
        blanked = [*direct, *(h for h in hides)]
        for bind in sorted(dict.fromkeys(candidates), key=lambda b: len(b.path.parts)):
            real_bind = real_path(bind.path)
            if any(real_bind != b and _under(real_bind, b) for b in blanked) or any(
                    _under(real_bind, p) for p in placeholders.values()):
                src = str(bind.path)
                out += ["--bind-try" if bind.rw else "--ro-bind-try", src, src]
        return out, list(placeholders)

    def self_test(self, *, setting: object = (), hide: object = None) -> str | None:
        """None when a command runs in the jail, else bwrap's first error line."""
        try:
            proc = subprocess.run(
                self.argv(["true"], cwd=self.root, setting=setting, hide=hide),
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return str(exc)
        if proc.returncode == 0:
            return None
        detail = next((line.strip() for line in proc.stderr.splitlines() if line.strip()), "")
        return detail or f"exit {proc.returncode}"

    def cleanup(self) -> None:
        if self.owns_private:
            shutil.rmtree(self.private, ignore_errors=True)


ACTIVE: Jail | None = None


@dataclass
class JailState:
    jail: Jail | None = None
    environ: dict[str, str] = field(default_factory=dict)


_STATE: ContextVar[JailState | None] = ContextVar("js_jail_state", default=None)


@contextlib.contextmanager
def using_state(state: JailState):
    """Use this assembly's jail and environment marker for the duration of the body."""
    token = _STATE.set(state)
    try:
        yield state
    finally:
        _STATE.reset(token)


def active() -> Jail | None:
    state = _STATE.get()
    return ACTIVE if state is None else state.jail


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
    return jail.hidden_under(root, getattr(context, "jail_hide", None))


# The tool-results directories of the chats this process works for
# (`share_results`), each shown read-only in the jail.
_RESULT_DIRS: dict[Path, None] = {}


def share_results(directory: Path) -> None:
    """Show ``directory``, a chat's `tool-results/`, read-only to every
    jailed command and file tool of this process from now on."""
    _RESULT_DIRS[Path(directory)] = None


def _results_binds() -> list[Bind]:
    """The read-only binds of spilled tool results: every shared chat's, each
    made when missing. A run that saves no chat spills into the jail's own
    scratch directory, which needs no bind."""
    found = []
    for directory in _RESULT_DIRS:
        with contextlib.suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
        found.append(Bind(real_path(directory), False))
    return list(dict.fromkeys(found))


def scratch_dir() -> Path:
    """Where js puts a scratch file a jailed command must reach: the jail's
    ~/.js/tmp (visible inside at the host path), else js's scratch directory."""
    jail = active()
    if jail is not None:
        return jail.js_tmp
    return paths.tmp_dir()


def wrap(argv: list[str], context: object, *, cwd: Path | str | None = None,
         env: dict[str, str] | None = None, extra_ro: tuple[Path, ...] = (),
         extra_rw: tuple[Path, ...] = (), ignore_sigint: bool = False,
         tty: bool = False, map_env: bool = True) -> list[str]:
    """``argv`` to run in the jail when there is one, else ``argv`` itself.
    ``env`` is the environment the command gets; its PATH decides which PATH
    directories are bound back, and under a jail it is given the context's
    `JAIL_ENV` variables. ``context`` is the ToolContext whose `JAIL_BIND`,
    `JAIL_HIDE` and `JAIL_ENV` apply, and whose `JAIL_ROOT` and model decide
    the root view (`root_view`). Callers with a resolved environment
    snapshot pass ``map_env=False``; a command on a terminal passes
    ``tty=True`` (`Jail.argv`)."""
    jail = active()
    if jail is None:
        return list(argv)
    jail.guard(getattr(context, "cwd", None))
    if env is not None and map_env:
        apply_environment_map(env, context)
    if env is not None:
        drop_hidden_preloads(env, context)
    path_value = (env if env is not None else os.environ).get("PATH", "")
    return jail.argv(list(argv), cwd=cwd, env_path=path_value,
                     setting=getattr(context, "jail_bind", ()),
                     extra_ro=extra_ro, extra_rw=extra_rw, ignore_sigint=ignore_sigint, tty=tty,
                     hide=getattr(context, "jail_hide", None), view=root_view(context))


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
        try:
            jail.confine(Path(entry), setting=getattr(context, "jail_bind", ()),
                         hide=getattr(context, "jail_hide", None))
        except JailError:
            continue
        kept.append(entry)
    if kept:
        env["LD_PRELOAD"] = " ".join(kept)
    else:
        env.pop("LD_PRELOAD")


def private_root() -> Path:
    return paths.jail_private_root()


def clear_stale_private_dirs(*, owner_pid: int | None = None) -> None:
    """Remove the private directories of js processes that are gone."""
    if not _settings.live_value("JAIL_CLEAN_PRIVATE_DIRS"):
        return
    root = private_root()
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


def enter(directory: Path | str, *, setting: object = (), hide: object = None,
          added: list[Bind] | None = None) -> Jail:
    """Put this process's tools in a jail at ``directory``. Raises JailError
    with one line when it cannot: no bwrap, a bad DIR, a failing self-test.
    The self-test builds the jail with the run's `JAIL_BIND` (``setting``) and
    `JAIL_HIDE` (``hide``; None is the stock list), and any
    ``added`` binds restored from a live workspace."""
    root = real_path(Path(directory).expanduser())
    if not root.is_dir():
        raise JailError(msgs.JAIL_SETTING_C_TARGET_IS_NOT_A_DIRECTORY.format(directory=directory))
    if root == Path("/"):
        raise JailError(msgs.JAIL_SETTING_C_IS_NOT_A_JAIL_NAME_A.format())
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise JailError(msgs.JAIL_SETTING_C_RUNS_TOOLS_UNDER_BUBBLEWRAP_AND_BWRAP.format())
    clear_stale_private_dirs()
    private_root().mkdir(parents=True, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=private_root()))
    jail = Jail(root=root, bwrap=bwrap, private=private, added=list(added or ()))
    inside = next((h for h in jail.hides(hide) if _under(root, h)), None)
    if inside is not None:
        jail.cleanup()
        raise JailError(msgs.JAIL_SETTING_C_IS_INSIDE_A_PATH_HIDDEN_IN.format(directory=directory, inside=inside))
    jail.tmp.mkdir()
    jail.js_tmp.mkdir()
    jail.guard()
    failure = jail.self_test(setting=setting, hide=hide)
    if failure is not None:
        jail.cleanup()
        raise JailError(msgs.JAIL_SETTING_C_BUBBLEWRAP_CANNOT_START_A_JAIL.format(failure=failure))
    _activate(jail)
    atexit.register(jail.cleanup)
    return jail


def child_workspace(jail: Jail, *, share_tmp: bool = False) -> dict:
    """``jail`` as JSON for a child js process: its DIR and `/jail add` binds,
    which the child enters a jail of its own with (`enter`); with
    ``share_tmp`` also its private directory and when it was made, which the
    child adopts (`adopt`) to share this process's /tmp."""
    out: dict = {"root": str(jail.root), "added": [bind.spec() for bind in jail.added]}
    if share_tmp:
        out.update(private=str(jail.private), entered=jail.entered)
    return out


def adopt(workspace: Mapping) -> Jail:
    """Put this process's tools in the jail of the js process that started
    it, from its `child_workspace(share_tmp=True)`: the same DIR, `/jail add`
    binds and private directory, so both see one /tmp and one ~/.js/tmp. The parent
    made the jail and ran its self-test, and it removes the private directory:
    adopting makes no directory, runs no self-test and cleans nothing up,
    at exit or on `leave`. Raises JailError with one line when it cannot: no
    bwrap, or the private directory is gone."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise JailError(msgs.JAIL_SETTING_C_RUNS_TOOLS_UNDER_BUBBLEWRAP_AND_BWRAP.format())
    private = Path(workspace["private"])
    if not private.is_dir():
        raise JailError(msgs.JAIL_SETTING_C_PRIVATE_DIRECTORY_IS_GONE.format(private=private))
    # The parent's time: the setup layers its agent made since stay writable here too (`guard`).
    jail = Jail(root=real_path(Path(workspace["root"])), bwrap=bwrap, private=private,
                added=parse_binds(workspace["added"]), entered=float(workspace["entered"]),
                owns_private=False)
    jail.guard()
    _activate(jail)
    return jail


def _activate(jail: Jail) -> None:
    """Make ``jail`` the one this process's tools run in, leaving any other."""
    global ACTIVE
    leave()
    state = _STATE.get()
    if state is None:
        ACTIVE = jail
        os.environ["JS_JAIL"] = str(jail.root)
    else:
        state.jail = jail
        state.environ["JS_JAIL"] = str(jail.root)


def leave() -> None:
    """Take this process's tools out of the jail."""
    global ACTIVE
    state = _STATE.get()
    jail = ACTIVE if state is None else state.jail
    if jail is not None:
        jail.cleanup()
    if state is None:
        ACTIVE = None
        os.environ.pop("JS_JAIL", None)
    else:
        state.jail = None
        state.environ.pop("JS_JAIL", None)
