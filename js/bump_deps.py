"""`js bump-deps`: bump the dependencies of the js checkout js runs from, as
AGENTS.md says a bump is done, and land it only when everything passes.
`js schedule bump-deps` runs it on the 1st of every month at night.

    js bump-deps [--repo DIR] [--dry-run] [--extra KEY=VALUE]

One run works in a fresh worktree of the checkout's main, under ~/.js/home:

1. `uv lock --upgrade`. When the lock does not change, it says so and stops.
2. Each declared `>=` floor of a package the lock moved follows the lock,
   js's patch version goes up by one, and `uv lock` relocks.
3. `just lint` and `just test-all --force`, the offline suite.
4. All green: commit, fast-forward main, push it, `just install` in the
   checkout (only when the js launcher runs that checkout), then the worktree
   and its branch go.

Anything that fails lands nothing: the worktree and branch go, and one dated
line naming what failed is appended to BUMP_DEPS_THREADS_FILE. A failing test
or lint finding is traced to the package whose upgrade alone brings it back.
When main moves while a run tests, the run starts over, at most three times.
A second run while one is going says so and does nothing (a lock in the
checkout's .git). `--dry-run` stops before main: nothing is merged, pushed or
installed.

No model runs. Every step is a command that passes or fails, and a failure is
left for the owner to look at, not fixed unreviewed at night.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import tomllib
from collections.abc import Callable
from pathlib import Path

from . import config, messages as msgs, paths, settings
from .text_bytes import elide

PROJECT = "js"
BRANCH_PREFIX = "bump-deps-"
_BRANCH = re.compile(re.escape(BRANCH_PREFIX) + r"\d{8}-\d{6}")
ATTEMPTS_MAX = 3
# failing tests rerun per package when tracing a failure to its package
TRACED_TESTS_MAX = 20
# failing tests or lint findings the threads line names
LISTED_MAX = 3
LOCK_FILE = "js-bump-deps.lock"
LAUNCHER_MARKER = "# js launcher written by just install in "
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_VERSION = re.compile(r'^(version\s*=\s*")(\d+)\.(\d+)\.(\d+)(")\s*$', re.M)
_FLOOR = re.compile(r"\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*>=\s*(?P<floor>[^,;\s]+)")
_TEST = re.compile(r"(?:FAILED|ERROR) (\S+)")
_FINDING = re.compile(r"(\S+?):(\d+):\d+: (\S+) ")


class BumpFailed(Exception):
    """A step failed; the text says what, for the threads line."""


class InstallFailed(BumpFailed):
    """`just install` failed after the bump landed on main and was pushed."""


class MainMoved(Exception):
    """main moved while the bump was being tested."""


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js bump-deps", allow_abbrev=False,
                            description=msgs.BUMP_DESCRIPTION.words())
    p.add_argument("--repo", type=Path, metavar="DIR", help=msgs.BUMP_OPT_REPO.words())
    p.add_argument("--dry-run", action="store_true", help=msgs.BUMP_OPT_DRY_RUN.words())
    p.add_argument("--extra", dest="extras", action="append", default=[], metavar="KEY=VALUE",
                   help=msgs.OPT_EXTRA.words())
    return p


# --- commands -------------------------------------------------------------

def _env() -> dict[str, str]:
    """The environment of every command: never a venv other than the tree's."""
    env = {key: value for key, value in os.environ.items()
           if key not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    env.setdefault("UV_HTTP_RETRIES", "5")
    return env


def run(argv: list[str], cwd: Path, *, show: bool = True) -> tuple[int, str]:
    """`argv` in `cwd`: its exit code and its output, stdout and stderr
    together, shown as it comes when `show`."""
    if show:
        msgs.say(msgs.BUMP_RUNNING, command=shlex.join(argv), directory=cwd, flush=True)
    process = subprocess.Popen(argv, cwd=cwd, env=_env(), stdin=subprocess.DEVNULL, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, errors="replace")
    kept = []
    assert process.stdout is not None
    for line in process.stdout:
        kept.append(line)
        if show:
            sys.stdout.write(line)
            sys.stdout.flush()
    return process.wait(), _ANSI.sub("", "".join(kept))


def git(repo: Path, *args: str) -> str:
    """`git -C repo ARGS`, its stdout stripped; a failure is a BumpFailed."""
    code, output = run(["git", "-C", str(repo), *args], repo, show=False)
    if code != 0:
        raise BumpFailed(msgs.BUMP_STEP_FAILED.text(step="git " + " ".join(args), error=error_of(output)))
    return output.strip()


def error_of(output: str) -> str:
    """What a failed command said, on one line: from its first error line on,
    else its last line."""
    lines = [line.strip() for line in output.splitlines() if line.strip(" │╰─▶×")]
    if not lines:
        return msgs.BUMP_NO_OUTPUT.text()
    start = next((i for i, line in enumerate(lines) if re.match(r"(error|fatal)\b|×", line, re.I)),
                 len(lines) - 1)
    text = " ".join(line.strip(" │╰─▶×") for line in lines[start:start + 6])
    return elide(text, 400)


# --- the lock file and pyproject.toml -------------------------------------

def _name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked(lock_text: str) -> dict[str, str]:
    """Each package in uv.lock and its version; a name locked at more than
    one version has them joined by ` | `."""
    found: dict[str, list[str]] = {}
    for package in tomllib.loads(lock_text).get("package", []):
        found.setdefault(_name(package["name"]), []).append(str(package.get("version", "?")))
    found.pop(PROJECT, None)
    return {name: " | ".join(sorted(versions)) for name, versions in found.items()}


def changes(old: dict[str, str], new: dict[str, str]) -> list[tuple[str, str | None, str | None]]:
    """(name, old version, new version) for each package the lock moved,
    added (old None) or dropped (new None), by name."""
    return [(name, old.get(name), new.get(name)) for name in sorted(old.keys() | new.keys())
            if old.get(name) != new.get(name)]


def _requirements(project: dict) -> list[str]:
    """Every requirement string pyproject.toml declares."""
    found = list(project.get("project", {}).get("dependencies", []))
    for group in project.get("project", {}).get("optional-dependencies", {}).values():
        found.extend(group)
    for group in project.get("dependency-groups", {}).values():
        found.extend(entry for entry in group if isinstance(entry, str))
    return list(dict.fromkeys(found))


def raise_floors(text: str, moved: dict[str, str]) -> tuple[str, list[str]]:
    """pyproject.toml `text` with each `>=` floor of a package in `moved`
    raised to its new version there, and the requirements now declared."""
    raised = []
    for requirement in _requirements(tomllib.loads(text)):
        match = _FLOOR.match(requirement)
        if match is None or (version := moved.get(_name(match["name"]))) is None:
            continue
        if version == match["floor"] or " | " in version:
            continue
        updated = requirement[:match.start("floor")] + version + requirement[match.end("floor"):]
        for quote in ('"', "'"):
            text = text.replace(quote + requirement + quote, quote + updated + quote)
        raised.append(f"{match['name']}>={version}")
    return text, raised


def bump_version(text: str) -> tuple[str, str]:
    """pyproject.toml `text` with the project's patch version one up, and
    the new version."""
    found = list(_VERSION.finditer(text))
    if len(found) != 1:
        raise BumpFailed(msgs.BUMP_NO_VERSION.text(count=len(found)))
    match = found[0]
    version = f"{match[2]}.{match[3]}.{int(match[4]) + 1}"
    return text[:match.start()] + match[1] + version + match[5] + text[match.end():], version


def change_text(change: tuple[str, str | None, str | None]) -> str:
    name, old, new = change
    if old is None:
        return msgs.BUMP_CHANGE_ADDED.text(name=name, new=new)
    if new is None:
        return msgs.BUMP_CHANGE_DROPPED.text(name=name, old=old)
    return msgs.BUMP_CHANGE.text(name=name, old=old, new=new)


# --- what failed ----------------------------------------------------------

def failing_tests(output: str) -> list[str]:
    """The tests a pytest run's summary names as failed or in error."""
    return list(dict.fromkeys(match[1] for line in output.splitlines() if (match := _TEST.match(line))))


def lint_findings(output: str) -> list[str]:
    """`CODE path:line` for each finding of `ruff check --output-format concise`."""
    return list(dict.fromkeys(f"{match[3]} {match[1]}:{match[2]}" for line in output.splitlines()
                              if (match := _FINDING.match(line))))


def listed(items: list[str]) -> str:
    shown = ", ".join(items[:LISTED_MAX])
    return shown + (msgs.BUMP_MORE.text(count=len(items) - LISTED_MAX) if len(items) > LISTED_MAX else "")


def trace(tree: Path, moved: list[tuple[str, str | None, str | None]],
          fails: Callable[[], bool]) -> tuple[bool, list[tuple[str, str | None, str | None]]]:
    """Whether `fails()` holds on main's own lock, and each package whose
    upgrade alone makes it hold. Leaves the tree at main's lock."""
    def back() -> None:
        git(tree, "checkout", "HEAD", "--", "pyproject.toml", "uv.lock")

    back()
    msgs.say(msgs.BUMP_TRACING_MAIN, flush=True)
    if fails():
        return True, []
    found = []
    for change in moved:
        if change[2] is None:
            continue
        back()
        msgs.say(msgs.BUMP_TRACING, change=change_text(change), flush=True)
        code, _ = run(["uv", "lock", "--upgrade-package", change[0]], tree, show=False)
        if code == 0 and fails():
            found.append(change)
    back()
    return False, found


def _culprits(on_main: bool, found: list, moved: list) -> str:
    if on_main:
        return msgs.BUMP_ON_MAIN.text()
    if found:
        return msgs.BUMP_WITH.text(packages=", ".join(change_text(change) for change in found))
    return msgs.BUMP_TOGETHER.text(packages=listed([change_text(change) for change in moved]))


def diagnose(tree: Path, moved: list, lint: tuple[int, str], tests: tuple[int, str]) -> str:
    """What failed, for the threads line: the lint findings and failing tests
    and the package each comes with."""
    said = []
    if lint[0] != 0:
        code, output = run(["uv", "run", "ruff", "check", "--output-format", "concise", "."], tree, show=False)
        findings = lint_findings(output)
        if not findings:
            said.append(msgs.BUMP_STEP_FAILED.text(step="just lint", error=error_of(lint[1])))
        else:
            def lint_fails() -> bool:
                return run(["uv", "run", "ruff", "check", "--quiet", "."], tree, show=False)[0] != 0
            on_main, found = trace(tree, moved, lint_fails)
            said.append(msgs.BUMP_LINT_FAILS.text(culprits=_culprits(on_main, found, moved),
                                                  findings=listed(findings)))
    if tests[0] != 0:
        failed = failing_tests(tests[1])
        if not failed:
            said.append(msgs.BUMP_STEP_FAILED.text(step="just test-all", error=error_of(tests[1])))
        else:
            def tests_fail() -> bool:
                argv = ["uv", "run", "--extra", "test", "pytest", "-q", "-p", "no:cacheprovider", "-n0",
                        *failed[:TRACED_TESTS_MAX]]
                return run(argv, tree, show=False)[0] != 0
            on_main, found = trace(tree, moved, tests_fail)
            said.append(msgs.BUMP_TESTS_FAIL.text(culprits=_culprits(on_main, found, moved),
                                                  tests=listed(failed)))
    return "; ".join(said)


# --- the threads file -----------------------------------------------------

def threads_file() -> Path:
    return Path(str(settings.live_value("BUMP_DEPS_THREADS_FILE") or "")).expanduser()


def _log_hint() -> str:
    """Where this run's output is, when systemd started it."""
    if not os.environ.get("INVOCATION_ID"):
        return ""
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return ""
    units = re.findall(r"/([^/\s]+\.service)", cgroup)
    return msgs.BUMP_LOG_HINT.text(unit=units[-1]) if units else ""


def note(path: Path, line: str) -> None:
    """Append `line` to the threads file, on a line of its own."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell():
            handle.seek(handle.tell() - 1)
            if handle.read(1) != "\n":
                handle.write("\n")
        handle.write(line + "\n")


# --- the checkout ---------------------------------------------------------

def checkout(repo: Path | None = None) -> Path:
    """The checkout to bump: `repo`, else the one this js runs from. It is a
    git repository's main working tree, the one `just install` runs from."""
    repo = (repo or Path(__file__).resolve().parent.parent).expanduser().resolve()
    code, top = run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], repo if repo.is_dir() else Path.cwd(),
                    show=False)
    if code != 0 or Path(top.strip()).resolve() != repo:
        raise BumpFailed(msgs.BUMP_NOT_A_CHECKOUT.text(path=repo))
    if git(repo, "rev-parse", "--git-dir") != git(repo, "rev-parse", "--git-common-dir"):
        raise BumpFailed(msgs.BUMP_LINKED_WORKTREE.text(path=repo))
    return repo


def _common_dir(repo: Path) -> Path:
    found = Path(git(repo, "rev-parse", "--git-common-dir"))
    return found if found.is_absolute() else repo / found


def hold(repo: Path):
    """The open lock file when this run holds the checkout's bump lock, else
    None: a run is going, and its pid is on stderr."""
    handle = (_common_dir(repo) / LOCK_FILE).open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        msgs.say(msgs.BUMP_ALREADY_RUNNING, pid=handle.read().strip() or "?", repo=repo)
        handle.close()
        return None
    handle.truncate(0)
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def drop_leftovers(repo: Path) -> None:
    """Remove the worktrees and branches of earlier runs that were killed
    before they cleaned up. Only names this module makes are touched."""
    listing = git(repo, "worktree", "list", "--porcelain")
    for block in listing.split("\n\n"):
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        branch = fields.get("branch", "").removeprefix("refs/heads/")
        if _BRANCH.fullmatch(branch):
            msgs.say(msgs.BUMP_LEFTOVER, path=fields["worktree"])
            run(["git", "-C", str(repo), "worktree", "remove", "--force", fields["worktree"]], repo, show=False)
    run(["git", "-C", str(repo), "worktree", "prune"], repo, show=False)
    for branch in git(repo, "branch", "--format=%(refname:short)").splitlines():
        if _BRANCH.fullmatch(branch.strip()):
            run(["git", "-C", str(repo), "branch", "-D", branch.strip()], repo, show=False)


def launcher_runs(repo: Path) -> bool:
    """Whether the js launcher `just install` wrote runs `repo`."""
    try:
        head = (paths.user_home() / ".local" / "bin" / "js").read_text(encoding="utf-8", errors="replace")[:512]
    except OSError:
        return False
    for line in head.splitlines():
        if LAUNCHER_MARKER in line:
            return Path(line.split(LAUNCHER_MARKER, 1)[1].rstrip().removesuffix(".")).resolve() == repo
    return False


# --- one run --------------------------------------------------------------

def _upstream(repo: Path) -> str:
    code, remote = run(["git", "-C", str(repo), "config", "branch.main.remote"], repo, show=False)
    if code != 0 or not remote.strip():
        raise BumpFailed(msgs.BUMP_NO_UPSTREAM.text(repo=repo))
    return remote.strip()


def land(repo: Path, base: str, commit: str) -> None:
    """Fast-forward the checkout's main to `commit` and push it; on a failed
    push main goes back to `base`."""
    if git(repo, "rev-parse", "main") != base:
        raise MainMoved
    if git(repo, "symbolic-ref", "--short", "HEAD") != "main":
        raise BumpFailed(msgs.BUMP_NOT_ON_MAIN.text(repo=repo))
    dirty = git(repo, "status", "--porcelain", "--", "pyproject.toml", "uv.lock")
    if dirty:
        files = [line.split(maxsplit=1)[-1] for line in dirty.splitlines()]
        raise BumpFailed(msgs.BUMP_DIRTY.text(repo=repo, files=", ".join(files)))
    remote = _upstream(repo)
    code, output = run(["git", "-C", str(repo), "merge", "--ff-only", commit], repo)
    if code != 0:
        raise BumpFailed(msgs.BUMP_STEP_FAILED.text(step="git merge --ff-only", error=error_of(output)))
    code, output = run(["git", "-C", str(repo), "push", remote, "main"], repo)
    if code != 0:
        if git(repo, "rev-parse", "HEAD") == commit:
            run(["git", "-C", str(repo), "reset", "--keep", base], repo)
        raise BumpFailed(msgs.BUMP_PUSH_FAILED.text(remote=remote, error=error_of(output), base=base[:8]))


def attempt(repo: Path, *, dry_run: bool) -> int:
    """One bump from main as it is now: 0 when it landed (or, dry, passed) or
    there was nothing to bump."""
    base = git(repo, "rev-parse", "main")
    branch = BRANCH_PREFIX + dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    tree = paths.work_dir() / branch
    tree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-q", "-b", branch, str(tree), base)
    msgs.say(msgs.BUMP_WORKTREE, tree=tree, base=base[:8], flush=True)
    try:
        old = locked((tree / "uv.lock").read_text(encoding="utf-8"))
        code, output = run(["uv", "lock", "--upgrade"], tree)
        if code != 0:
            raise BumpFailed(msgs.BUMP_STEP_FAILED.text(step="uv lock --upgrade", error=error_of(output)))
        moved = changes(old, locked((tree / "uv.lock").read_text(encoding="utf-8")))
        if not moved:
            msgs.say(msgs.BUMP_NOTHING)
            return 0
        for change in moved:
            msgs.say(msgs.BUMP_MOVED, change=change_text(change))
        pyproject = tree / "pyproject.toml"
        text, floors = raise_floors(pyproject.read_text(encoding="utf-8"),
                                    {name: new for name, _old, new in moved if new is not None})
        text, version = bump_version(text)
        pyproject.write_text(text, encoding="utf-8")
        code, output = run(["uv", "lock"], tree)
        if code != 0:
            raise BumpFailed(msgs.BUMP_STEP_FAILED.text(step="uv lock", error=error_of(output)))
        lint = run(["just", "lint"], tree)
        tests = run(["just", "test-all", "--force"], tree)
        if lint[0] != 0 or tests[0] != 0:
            raise BumpFailed(diagnose(tree, moved, lint, tests))
        # a change, `rich 1.0 → 2.0`, is never split across lines
        body = msgs.BUMP_COMMIT_BODY.text(
            changes=", ".join(change_text(change).replace(" ", "\0") for change in moved),
            floors=msgs.BUMP_COMMIT_FLOORS.text(floors=", ".join(floors)) if floors else msgs.BUMP_COMMIT_NO_FLOORS.text(),
            version=version)
        wrapped = textwrap.fill(body, 72, break_on_hyphens=False).replace("\0", " ")
        message = msgs.BUMP_COMMIT_SUBJECT.text() + "\n\n" + wrapped + "\n"
        git(tree, "add", "pyproject.toml", "uv.lock")
        git(tree, "commit", "-q", "-m", message)
        commit = git(tree, "rev-parse", "HEAD")
        if dry_run:
            msgs.say(msgs.BUMP_DRY_PASSED, commit=commit[:8], version=version)
            return 0
        land(repo, base, commit)
        msgs.say(msgs.BUMP_LANDED, commit=commit[:8], version=version, flush=True)
        if not launcher_runs(repo):
            msgs.say(msgs.BUMP_INSTALL_SKIPPED, repo=repo)
            return 0
        code, output = run(["just", "install"], repo)
        if code != 0:
            raise InstallFailed(msgs.BUMP_INSTALL_FAILED.text(commit=commit[:8], error=error_of(output)))
        return 0
    finally:
        run(["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)], repo, show=False)
        run(["git", "-C", str(repo), "branch", "-D", branch], repo, show=False)
        msgs.say(msgs.BUMP_REMOVED, tree=tree, branch=branch)


def bump(repo: Path | None, *, dry_run: bool) -> int:
    threads = threads_file()
    held = None
    try:
        for program in ("git", "uv", "just"):
            if shutil.which(program) is None:
                raise BumpFailed(msgs.BUMP_MISSING_PROGRAM.text(program=program))
        repo = checkout(repo)
        held = hold(repo)
        if held is None:
            return 0
        if not dry_run:
            _upstream(repo)
        drop_leftovers(repo)
        for _ in range(ATTEMPTS_MAX):
            try:
                return attempt(repo, dry_run=dry_run)
            except MainMoved:
                msgs.say(msgs.BUMP_MAIN_MOVED, flush=True)
        raise BumpFailed(msgs.BUMP_MAIN_KEPT_MOVING.text(count=ATTEMPTS_MAX))
    except BumpFailed as exc:
        when = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        entry = msgs.BUMP_THREAD_LANDED if isinstance(exc, InstallFailed) else msgs.BUMP_THREAD_FAILED
        line = entry.text(date=when, what=str(exc).rstrip("."), log=_log_hint())
        msgs.say(msgs.BUMP_LANDED_BUT if isinstance(exc, InstallFailed) else msgs.BUMP_FAILED, what=exc)
        try:
            note(threads, line)
        except OSError as error:
            msgs.warn(msgs.BUMP_THREAD_UNWRITTEN, path=threads, error=error)
            return 1
        msgs.say(msgs.BUMP_THREAD_WRITTEN, path=threads)
        return 1
    finally:
        if held is not None:
            held.close()


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    config.set_invocation(config.InvocationSources(extras=tuple(args.extras)))
    return bump(args.repo, dry_run=args.dry_run)
