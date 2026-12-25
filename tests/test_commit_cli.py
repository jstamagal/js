from __future__ import annotations

import subprocess
import sys

from js import cli, commit_cli, messages as msgs, paths, prompt_run
from js.config import InvocationSources


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


class TtyStdin:
    def isatty(self):
        return True

    def read(self):
        raise AssertionError("stdin should not be read when isatty is true")


def test_cli_commit_arg_dispatches_target_and_operator_context(tmp_path, monkeypatch):
    calls: list[dict] = []

    def run_commit_stub(target, **kwargs):
        calls.append({"target": target, "kwargs": kwargs})
        return 0

    monkeypatch.setattr(commit_cli, "run_commit", run_commit_stub)
    monkeypatch.setattr(cli.sys, "stdin", TtyStdin())

    actual = cli.main(["--commit", str(tmp_path), "--no-save", "-p", "operator note"])

    assert actual == 0
    assert calls == [
        {
            "target": str(tmp_path),
            "kwargs": {
                "model": None,
                "debug": False,
                "debug_file": None,
                "session": None,
                "save": False,
                "reasoning": None,
                "extra_context": "operator note",
                "sources": InvocationSources(),
            },
        }
    ]


def test_run_commit_auto_inits_non_repo_and_injects_survey(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    target = tmp_path / "work"
    target.mkdir()
    (target / "work.txt").write_text("hello\n")
    calls: list[dict] = []

    def run_prompt_stub(prompt, **kwargs):
        calls.append({"prompt": prompt, "kwargs": kwargs})
        return 0

    monkeypatch.setattr(prompt_run, "run", run_prompt_stub)

    actual = commit_cli.run_commit(str(target), save=False)

    assert actual == 0
    assert (target / ".git").is_dir()
    assert len(calls) == 1
    prompt = calls[0]["prompt"]
    assert msgs.SURVEY_UNTRACKED_ROW.text(path="work.txt") in prompt
    assert f"{sys.executable} -P -m js.commit_helper -C {target.resolve(strict=False)} stage " in prompt
    assert calls[0]["kwargs"]["agent"] == "util/commit"
    assert calls[0]["kwargs"]["tool_context"].cwd == target.resolve(strict=False)


def test_run_commit_injects_messy_repo_snapshot_without_crashing(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    repo = tmp_path / "messy"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("\n".join(f"line{i}" for i in range(1, 31)) + "\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "baseline")
    (repo / "f.txt").write_text(
        "\n".join(("line2_STAGED" if i == 2 else f"line{i}") for i in range(1, 31)) + "\n"
    )
    _git(repo, "add", "f.txt")
    (repo / "f.txt").write_text(
        "\n".join(
            (
                "line2_STAGED" if i == 2
                else "line28_UNSTAGED" if i == 28
                else f"line{i}"
            )
            for i in range(1, 31)
        ) + "\n"
    )
    (repo / "new.txt").write_text("new\n")
    calls: list[dict] = []

    def run_prompt_stub(prompt, **kwargs):
        calls.append({"prompt": prompt, "kwargs": kwargs})
        return 0

    monkeypatch.setattr(prompt_run, "run", run_prompt_stub)

    actual = commit_cli.run_commit(str(repo), save=False)

    assert actual == 0
    prompt = calls[0]["prompt"]
    assert msgs.SURVEY_STAGED.text() in prompt
    assert msgs.SURVEY_UNSTAGED.text() in prompt
    assert "line2_STAGED" in prompt
    assert "line28_UNSTAGED" in prompt
    assert msgs.SURVEY_UNTRACKED_ROW.text(path="new.txt") in prompt
    assert msgs.SURVEY_CLEAN.text() not in prompt


def _init_repo(repo):
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("\n".join(f"line{i}" for i in range(1, 31)) + "\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "baseline")


def _snapshots(repo) -> list[str]:
    return _git(repo, "for-each-ref", "--format=%(refname)", "refs/js/snapshots").stdout.split()


def _stored(repo, ref, name) -> bytes:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{ref}:{name}"],
                          capture_output=True, check=True).stdout


def test_a_commit_run_snapshots_all_uncommitted_work_and_changes_nothing(tmp_path, monkeypatch):
    repo = tmp_path / "messy"
    _init_repo(repo)
    (repo / "gone.txt").write_text("tracked\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "second")
    contents = {"f.txt": b"changed-line1\n", "staged.txt": b"staged\n", "sub/new.bin": bytes(range(256)),
                "latin.txt": b"caf\xe9\r\n"}
    (repo / "sub").mkdir()
    for name, data in contents.items():
        (repo / name).write_bytes(data)
    _git(repo, "add", "staged.txt")
    (repo / "gone.txt").unlink()
    (repo / "dangling").symlink_to("nowhere")
    (repo / "secret").write_text("unreadable")
    (repo / "secret").chmod(0)
    before = _git(repo, "status", "--porcelain").stdout, _git(repo, "rev-parse", "HEAD").stdout
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    # A run from a directory below the root snapshots the whole worktree.
    assert commit_cli.run_commit(str(repo / "sub"), save=False) == 0

    [ref] = _snapshots(repo)
    assert {name: _stored(repo, ref, name) for name in contents} == contents
    assert _stored(repo, ref, "dangling") == b"nowhere"
    assert "gone.txt" not in _git(repo, "ls-tree", "--name-only", ref).stdout.split()
    assert (_git(repo, "status", "--porcelain").stdout, _git(repo, "rev-parse", "HEAD").stdout) == before


def test_a_commit_run_snapshots_a_repository_with_no_commits_and_no_identity(tmp_path, monkeypatch):
    repo = tmp_path / "new"
    repo.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    assert commit_cli.run_commit(str(repo), save=False) == 0
    assert _snapshots(repo) == []

    (repo / "staged.txt").write_text("staged\n")
    _git(repo, "add", ".")
    (repo / "new.txt").write_text("new\n")
    assert commit_cli.run_commit(str(repo), save=False) == 0
    [ref] = _snapshots(repo)
    assert (_stored(repo, ref, "staged.txt"), _stored(repo, ref, "new.txt")) == (b"staged\n", b"new\n")


def test_run_commit_makes_no_snapshot_on_clean_tree(tmp_path, monkeypatch):
    repo = tmp_path / "clean"
    _init_repo(repo)
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    assert commit_cli.run_commit(str(repo), save=False) == 0
    assert _snapshots(repo) == []


def test_run_commit_snapshot_prune_keeps_the_newest(tmp_path, monkeypatch):
    repo = tmp_path / "messy"
    _init_repo(repo)
    old = [f"refs/js/snapshots/20200101T0000{i:02d}000000Z" for i in range(commit_cli.SNAPSHOTS_KEPT + 2)]
    for ref in old:
        _git(repo, "update-ref", ref, "HEAD")
    (repo / "new.txt").write_text("fresh\n")
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    assert commit_cli.run_commit(str(repo), save=False) == 0
    *kept, newest = _snapshots(repo)
    assert kept == old[3:]
    assert _stored(repo, newest, "new.txt") == b"fresh\n"


def test_commit_snapshot_retention_is_per_repository(tmp_path, monkeypatch):
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    # What an earlier js saved outside the repository stays.
    legacy = paths.home() / "var" / "lib" / "commit-backups" / "20200101T000000000000Z" / "tracked.patch"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy recovery data")
    repo_a, repo_b = tmp_path / "one" / "same-name", tmp_path / "two" / "same-name"
    for repo in (repo_a, repo_b):
        repo.parent.mkdir()
        _init_repo(repo)
        (repo / "new.txt").write_text("uncommitted\n")
    assert commit_cli.run_commit(str(repo_a), save=False) == 0
    [first_a] = _snapshots(repo_a)
    assert commit_cli.run_commit(str(repo_b), save=False) == 0
    [first_b] = _snapshots(repo_b)
    for _ in range(commit_cli.SNAPSHOTS_KEPT):
        assert commit_cli.run_commit(str(repo_b), save=False) == 0
    assert _snapshots(repo_a) == [first_a]
    assert len(_snapshots(repo_b)) == commit_cli.SNAPSHOTS_KEPT and first_b not in _snapshots(repo_b)
    # An equivalent path is the same repository.
    assert commit_cli.run_commit(str(repo_a / ".." / "same-name"), save=False) == 0
    assert len(_snapshots(repo_a)) == 2
    assert legacy.read_text() == "legacy recovery data"


def test_a_failed_snapshot_does_not_stop_the_commit_run(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "messy"
    _init_repo(repo)
    (repo / "new.txt").write_text("fresh\n")
    # A file where the snapshots' directory would be.
    (repo / ".git" / "refs" / "js").write_text("")
    calls = []
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append(prompt) or 0)
    assert commit_cli.run_commit(str(repo), save=False) == 0
    assert len(calls) == 1
    assert capsys.readouterr().err
