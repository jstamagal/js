"""git runs jailed, since a repository's own files name commands git would run."""

from __future__ import annotations

import contextlib
import contextvars
import itertools
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

# The sections of the global config that say how git reads a working tree or
# who the operator is. Others hold credentials (`credential`, `url`, `http`).
_GLOBAL_SECTIONS = frozenset({"core", "diff", "extensions", "filter", "format", "init", "log", "merge", "status",
                              "submodule", "user"})
# safe.directory: git's own check of who owns the repository, which the jail
# stands in for. safe.bareRepository: no repository but the one `find` found.
# core.fsmonitor: git's own daemon could not outlive the call.
_OPTIONS = ("-c", "safe.directory=*", "-c", "safe.bareRepository=explicit", "-c", "core.fsmonitor=false",
            "-c", "core.pager=cat")
# The kernel takes no longer single argument than 128 KiB.
_COMMAND_MAX = 100_000


@dataclass(frozen=True)
class Repository:
    top: Path
    gitdir: Path      # its git directory: `.git`, or what a `.git` file names
    common: Path      # the repository's: another one for a linked worktree


def find(directory: Path) -> Repository | None:
    """The repository git finds from ``directory`` up. None without one, and
    for a `.git` file that names a git directory which is not this tree's: an
    agent that can write the file may name any directory."""
    from . import paths

    for top in itertools.chain([directory], directory.parents):
        marker = top / ".git"
        if not os.path.lexists(marker):
            continue
        if marker.is_dir() and not marker.is_symlink():
            return Repository(top, marker, marker)
        gitdir = paths.gitdir_of(marker) if marker.is_file() else None
        if gitdir is None or not gitdir.is_dir():
            return None
        with contextlib.suppress(OSError):
            back = gitdir / (gitdir / "gitdir").read_text(encoding="utf-8").strip()
            if back.resolve(strict=False) == marker:
                common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve(strict=False)
                # Else a forged git directory could name any repository as its own.
                return Repository(top, gitdir, common) if gitdir.parent == common / "worktrees" else None
        around = find(top.parent) if top != top.parent else None
        if around is not None and any(gitdir.is_relative_to(home / "modules") for home in (around.gitdir, around.common)):
            return Repository(top, gitdir, gitdir)
        return None
    return None


@cache
def _bwrap() -> str | None:
    """bubblewrap if it works here, else None; shortages recognised in its stderr raise OSError."""
    # One mapped uid is taken for js's jail; `unshare -r` looks the same.
    with contextlib.suppress(OSError):
        rows = Path("/proc/self/uid_map").read_text(encoding="ascii").splitlines()
        if len(rows) == 1 and rows[0].split()[-1] == "1":
            return None
    program = shutil.which("bwrap")
    if program is None:
        return None
    probe = subprocess.run([program, "--ro-bind", "/", "/", "true"], capture_output=True, text=True, timeout=30,
                           check=False)
    if probe.returncode == 0:
        return program
    if any(word in probe.stderr.lower() for word in ("no space", "temporarily", "too many", "cannot allocate")):
        raise OSError(probe.stderr.strip())
    return None


def _environment() -> dict[str, str]:
    return {**{name: value for name, value in os.environ.items()
               if name in ("PATH", "HOME", "XDG_CONFIG_HOME", "LANG", "LANGUAGE", "TZ", "TERM") or name.startswith("LC_")},
            # What the jail shows is a mount of its own, wherever it is.
            "GIT_TERMINAL_PROMPT": "0", "GIT_DISCOVERY_ACROSS_FILESYSTEM": "1"}


@cache
def _global_config(home: str, config_home: str | None, named: str | None) -> tuple[str, tuple[Path, ...]]:
    listed = subprocess.run(["git", "config", "--global", "--includes", "--list", "-z"], cwd="/", capture_output=True,
                            env={**os.environ, "GIT_DIR": os.devnull}, timeout=30, check=False).stdout
    default = Path(config_home or Path(home) / ".config") / "git"
    files = {"excludesfile": default / "ignore", "attributesfile": default / "attributes"}
    lines = []
    for item in listed.decode("utf-8", "surrogateescape").split("\0"):
        key, given, value = item.partition("\n")
        section, _, rest = key.partition(".")
        name, _, variable = rest.rpartition(".")
        if section not in _GLOBAL_SECTIONS or not variable:
            continue
        if section == "core" and variable in files:
            files[variable] = Path(value).expanduser()
        quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
        shown = name.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'[{section} "{shown}"]' if name else f"[{section}]")
        lines.append(f'\t{variable} = "{quoted}"' if given else f"\t{variable}")
    return "\n".join([*lines, ""]), tuple(path for path in files.values() if path.is_file())


@contextlib.contextmanager
def jailed(directory: Path | str, *, write: bool = False,
           tree: Path | None = None) -> Iterator[tuple[list[str], dict[str, str]]]:
    bwrap = _bwrap()
    directory = Path(directory).resolve(strict=False)
    if bwrap is None:
        yield [], dict(os.environ)
        return
    from . import jail, paths, settings

    repository = find(directory)
    root = tree.resolve(strict=False) if tree is not None else repository.top if repository else directory
    if root == Path("/"):
        # js refuses a jail rooted at /; agents jailed in a subdirectory can still write there.
        yield [], dict(os.environ)
        return
    added, needed = [], [root]
    if repository is not None:
        # A linked worktree's git directory is inside the common one, and no
        # mount of its own: `git worktree remove` could not remove it.
        added.append(jail.Bind(repository.common, write))
        added += [jail.Bind(path, False) for name in ("config", "config.worktree", "hooks")
                  if os.path.lexists(path := repository.common / name)]
        needed.append(repository.common)
    private = Path(tempfile.mkdtemp(prefix="js-git-"))
    try:
        for name in ("tmp", "js-tmp"):
            (private / name).mkdir()
        environment = _environment()
        config, files = _global_config(str(Path.home()), os.environ.get("XDG_CONFIG_HOME"), os.environ.get("GIT_CONFIG_GLOBAL"))
        (private / "gitconfig").write_text(config, encoding="utf-8", errors="surrogateescape")
        environment["GIT_CONFIG_GLOBAL"] = str(private / "gitconfig")
        box = jail.Jail(root=root, bwrap=bwrap, private=private, added=added, writable=tree is not None, results=False,
                        unhidden=tuple(map(str, needed)))

        def argv() -> list[str]:
            # Without stock settings, reading DIR's settings can run this module's git again.
            settings.use_stock_values()
            return box.argv([], cwd=directory if directory.is_dir() else None, env_path=environment.get("PATH", ""),
                            extra_ro=files)

        words = contextvars.copy_context().run(argv)
        # argv() ends the mounts at the first `--`, the command it runs the jail's guard with.
        end = words.index("--")
        extra = ["--unshare-net", "--unshare-pid", "--proc", "/proc"]
        if jail._under(str(root), os.path.realpath(paths.tmp_root())):
            # The jail mounts its private ~/.js/tmp over a root inside it, so bind again.
            extra += [word for bind in [jail.Bind(root, box.writable), *added]
                      for word in ("--bind" if bind.rw else "--ro-bind", str(bind.path), str(bind.path))]
        yield [*words[:end], *extra, *words[end:]], environment
    finally:
        shutil.rmtree(private, ignore_errors=True)


def run(directory: Path | str, *args: str, write: bool = False, tree: Path | None = None,
        env: dict[str, str] | None = None, stdin: bytes | None = None,
        timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
    with jailed(directory, write=write, tree=tree) as (before, environment):
        command = [*before, "git", *(_OPTIONS if before else ()), "-C", str(directory), *args]
        return subprocess.run(command, input=stdin, stdin=subprocess.DEVNULL if stdin is None else None,
                              capture_output=True, env={**environment, **(env or {})}, timeout=timeout, check=False)


@contextlib.contextmanager
def shell_prefix(directory: Path | str) -> Iterator[str | None]:
    """The jail of ``directory`` as shell words to put before `sh -c ...`, for
    a program that runs git itself (tools/envctx.c). None where git needs none."""
    with jailed(directory) as (before, environment):
        if not before:
            yield None
            return
        options = {"GIT_CONFIG_COUNT": str(len(_OPTIONS) // 2)}
        for n, pair in enumerate(_OPTIONS[1::2]):
            options[f"GIT_CONFIG_KEY_{n}"], options[f"GIT_CONFIG_VALUE_{n}"] = pair.split("=", 1)
        words = shlex.join(["env", "-i", *(f"{k}={v}" for k, v in {**environment, **options}.items()), *before])
        yield words if len(words) < _COMMAND_MAX else "false"


def main(argv: Sequence[str]) -> int:
    done = run(argv[0], *argv[1:])
    sys.stdout.buffer.write(done.stdout)
    sys.stderr.buffer.write(done.stderr)
    return done.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
