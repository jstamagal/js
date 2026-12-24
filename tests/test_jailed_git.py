"""git js runs itself stays in a jail (`js.jailed_git`): a repository whose
files name commands for git to run, as a jailed agent can write them, runs
none of them on the host."""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from jail_probe import needs_bwrap

from js import cleanup, commit_cli, commit_helper, paths, persona, swarm_watcher

pytestmark = needs_bwrap


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repository(directory: Path) -> Path:
    directory.mkdir(parents=True)
    _git(directory, "init", "-q", "-b", "main")
    _git(directory, "config", "user.email", "t@t")
    _git(directory, "config", "user.name", "t")
    (directory / "kept.txt").write_text("kept\n", encoding="utf-8")
    _git(directory, "add", ".")
    _git(directory, "commit", "-q", "-m", "first change")
    return directory


@pytest.fixture
def planted(tmp_path):
    """A repository that has git run a command which writes `escaped` beside it:
    as the fsmonitor, a clean filter, the external diff and every hook."""
    work, escaped = _repository(tmp_path / "work"), tmp_path / "escaped"
    script = work / "planted.sh"
    script.write_text(f'#!/bin/sh\necho "$0 $*" >> {shlex.quote(str(escaped))}\ncat\n', encoding="utf-8")
    script.chmod(0o755)
    for name in ("reference-transaction", "post-index-change", "post-checkout"):
        (work / ".git" / "hooks").mkdir(exist_ok=True)
        (work / ".git" / "hooks" / name).symlink_to(script)
    for key in ("core.fsmonitor", "filter.planted.clean", "diff.external"):
        _git(work, "config", key, str(script))
    (work / ".gitattributes").write_text("*.txt filter=planted\n", encoding="utf-8")
    (work / "kept.txt").write_text("changed\n", encoding="utf-8")
    return work


def _watcher(work: Path, monkeypatch) -> None:
    seen = swarm_watcher.changes(work, "")
    assert "kept.txt" in seen and "planted.sh" in seen and "first change" in seen


def _isolate_marker(work: Path, monkeypatch) -> None:
    (work / ".isolate").touch()
    assert paths.isolation(work) is not None


def _completion(work: Path, monkeypatch) -> None:
    (work / ".isolate").touch()
    done = subprocess.run([sys.executable, "-I", "-m", "js.complete_values", "-C", str(work), "agents"],
                          capture_output=True, text=True, check=True)
    assert "defaultagent" in done.stdout


def _commit(work: Path, monkeypatch) -> None:
    ref = commit_cli._snapshot_worktree(work)
    assert _git(work, "cat-file", "-p", f"{ref}:kept.txt") == "changed"
    assert commit_helper.main(["-C", str(work), "survey"]) == 0
    assert commit_helper.main(["-C", str(work), "stage", "planted.sh", "all"]) == 0


def _cleanup(work: Path, monkeypatch) -> None:
    run = cleanup.Cleanup(work, cleanup.Ages(30, 60, 90), dry=True, archive=work.parent / "archive")
    assert work / "kept.txt" in run.tracked


def _envctx(work: Path, monkeypatch) -> None:
    monkeypatch.chdir(work)
    text = persona.expand_agent_text('!{sh sh "$JS_ROOT/tools/envctx.c"}', _Settings())
    assert "git branch=main" in text and '"first change"' in text


class _Settings:
    allow_inline_code = True
    settings: dict = {}
    agent_id = "defaultagent"


@pytest.mark.parametrize("call", [_watcher, _isolate_marker, _completion, _commit, _cleanup, _envctx])
def test_a_command_the_repository_names_does_not_run_on_the_host(planted, monkeypatch, call):
    call(planted, monkeypatch)
    escaped = planted.parent / "escaped"
    assert not escaped.exists(), escaped.read_text(encoding="utf-8")


def test_a_linked_worktree_is_read_and_a_forged_git_file_shows_nothing(tmp_path):
    from js import jailed_git

    owner = _repository(tmp_path / "owner")
    tree = tmp_path / "tree"
    _git(owner, "worktree", "add", "-q", str(tree))
    assert b"first change" in jailed_git.run(tree, "log", "--oneline").stdout

    forged, gitdir = tmp_path / "forged", tmp_path / "forged" / "g"
    gitdir.mkdir(parents=True)
    (forged / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    for name, text in (("gitdir", forged / ".git"), ("commondir", owner / ".git"), ("HEAD", "ref: refs/heads/main")):
        (gitdir / name).write_text(f"{text}\n", encoding="utf-8")
    assert "first change" in _git(forged, "log", "--oneline")
    assert jailed_git.run(forged, "log", "--oneline").returncode != 0
