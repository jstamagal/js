"""Git hooks for a worker's board; git_env's shell line hides a failure from git."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .swarm import Room

ZERO = "0" * 40
# Writes log in a seat's directory; OWN marks a working tree the worker added.
WRITES = "writes"
OWN = "own"
_VALUED = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"})


def git_command(pid: int) -> str:
    for _ in range(6):
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return ""
        words = [word.decode("utf-8", "replace") for word in argv if word]
        if words and Path(words[0]).name == "git":
            rest = iter(words[1:])
            for word in rest:
                if word in _VALUED:
                    next(rest, None)
                elif not word.startswith("-"):
                    return word
            return ""
        pid = int(stat.rsplit(")", 1)[1].split()[1])
        if pid <= 1:
            return ""
    return ""


def _subject(sha: str) -> str:
    try:
        return subprocess.run(["git", "log", "-1", "--format=%s", sha], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def shown(path: str, home: str) -> str:
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def _where() -> str:
    return shown(os.getcwd(), str(Path.home()))


def ref_lines(lines: list[str], command: str) -> list[str]:
    said = []
    for line in lines:
        parts = line.split()
        if len(parts) != 3:
            continue
        old, new, ref = parts
        if ref.startswith("refs/remotes/"):
            if command == "push" and new != ZERO:
                said.append(f"pushed {new[:8]} to {ref.removeprefix('refs/remotes/')} in {_where()}")
            continue
        if not ref.startswith("refs/heads/") or old == new:
            continue
        branch = ref.removeprefix("refs/heads/")
        by = f" (git {command})" if command else ""
        if new == ZERO:
            said.append(f"deleted branch {branch} in {_where()}{by}")
        elif command == "commit":
            said.append(f'committed {new[:8]} "{_subject(new)}" on {branch} in {_where()}')
        elif old == ZERO:
            said.append(f'made branch {branch} at {new[:8]} "{_subject(new)}" in {_where()}{by}')
        else:
            said.append(f'moved {branch} to {new[:8]} "{_subject(new)}" in {_where()}{by}')
    return said


def push_lines(lines: list[str], url: str) -> list[str]:
    """What a pre-push to a bare URL says for the board."""
    return [f"pushing {parts[1][:8]} to {url} {parts[2]} from {_where()}"
            for line in lines if len(parts := line.split()) == 4 and parts[1] != ZERO]


def main(argv: list[str]) -> int:
    try:
        root, seat, to = os.environ["JS_BOARD"], os.environ["JS_BOARD_SEAT"], os.environ["JS_BOARD_TO"]
        if argv[:1] == [OWN]:
            log = Path(root) / seat / WRITES
            if log.is_file():
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"{OWN}\t{os.getcwd()}\n")
            return 0
        lines = sys.stdin.read().splitlines()
        if argv[:1] == ["ref"]:
            said = ref_lines(lines, git_command(os.getppid()))
        elif argv[:1] == ["push"] and len(argv) > 1:
            said = push_lines(lines, argv[1])
        else:
            return 0
        if said and Path(root).is_dir():
            pushes = [line for line in said if line.startswith(("pushed ", "pushing "))]
            rest = [line for line in said if line not in pushes]
            if pushes:
                # Only a board-style worker's pushes are handed over (SUBAGENT_BOARD_LIVE).
                live = os.environ.get("JS_BOARD_LIVE") == "1"
                Room(root).send(seat, to, "\n".join(pushes), "git", deliver=live)
            if rest:
                Room(root).send(seat, to, "\n".join(rest), "git", deliver=False)
    except Exception:  # noqa: BLE001 - a hook that fails would fail the git command
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
