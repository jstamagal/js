from __future__ import annotations

import subprocess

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
                "maxout": None,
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
    assert "Initial deterministic commit_helper survey" in prompt
    assert "?? work.txt" in prompt
    assert "python -m js.commit_helper -C" in prompt
    assert "stage <file> <hunks|all>" in prompt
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
    assert "?? new.txt" in prompt
    assert msgs.SURVEY_CLEAN.text() not in prompt


def _init_repo(repo):
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("\n".join(f"line{i}" for i in range(1, 31)) + "\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "baseline")


def test_commit_snapshot_retention_is_per_repository(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    backups = paths.commit_backups_dir()
    legacy = backups / "20200101T000000000000Z"
    legacy.mkdir(parents=True)
    (legacy / "tracked.patch").write_text("legacy recovery data")
    repo_a = tmp_path / "one" / "same-name"
    repo_b = tmp_path / "two" / "same-name"
    for repo in (repo_a, repo_b):
        repo.parent.mkdir()
        _init_repo(repo)
        (repo / "new.txt").write_text("uncommitted\n")

    def buckets() -> set:
        return {path for path in backups.iterdir() if path != legacy}

    assert commit_cli.run_commit(str(repo_a), save=False) == 0
    [bucket_a] = buckets()
    [first_a] = bucket_a.iterdir()
    assert commit_cli.run_commit(str(repo_b), save=False) == 0
    [bucket_b] = buckets() - {bucket_a}
    [first_b] = bucket_b.iterdir()
    for _ in range(10):
        assert commit_cli.run_commit(str(repo_b), save=False) == 0
    assert first_a.exists()
    assert (legacy / "tracked.patch").read_text() == "legacy recovery data"
    assert bucket_a != bucket_b
    assert not first_b.exists()
    assert len(list(bucket_b.iterdir())) == 10
    # Resolving an equivalent path must not create another retention bucket.
    assert commit_cli.run_commit(str(repo_a / ".." / "same-name"), save=False) == 0
    assert buckets() == {bucket_a, bucket_b}


def test_run_commit_snapshots_tracked_patch_and_untracked_file(tmp_path, monkeypatch):
    data_home = tmp_path / "data"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    repo = tmp_path / "messy"
    _init_repo(repo)
    (repo / "f.txt").write_text("changed-line1\n" + "\n".join(f"line{i}" for i in range(2, 31)) + "\n")
    (repo / "new.txt").write_text("brand new untracked\n")

    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    assert commit_cli.run_commit(str(repo), save=False) == 0

    backups = paths.commit_backups_dir()
    owners = list(backups.iterdir())
    assert len(owners) == 1
    snaps = sorted(owners[0].iterdir())
    assert len(snaps) == 1
    snap = snaps[0]
    patch = (snap / "tracked.patch").read_text()
    assert "changed-line1" in patch
    assert (snap / "untracked" / "new.txt").read_text() == "brand new untracked\n"


def test_run_commit_makes_no_snapshot_on_clean_tree(tmp_path, monkeypatch):
    data_home = tmp_path / "data"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    repo = tmp_path / "clean"
    _init_repo(repo)

    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    assert commit_cli.run_commit(str(repo), save=False) == 0

    backups = paths.commit_backups_dir()
    assert not backups.exists() or not any(backups.iterdir())


def test_run_commit_snapshot_prune_keeps_ten(tmp_path, monkeypatch):
    data_home = tmp_path / "data"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    repo = tmp_path / "messy"
    _init_repo(repo)
    (repo / "new.txt").write_text("fresh\n")
    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: 0)
    assert commit_cli.run_commit(str(repo), save=False) == 0
    [backups] = paths.commit_backups_dir().iterdir()
    # Twelve old snapshots belong to this repository's retention bucket.
    for i in range(12):
        (backups / f"20200101T0000{i:02d}000000Z").mkdir()

    assert commit_cli.run_commit(str(repo), save=False) == 0

    remaining = sorted(p.name for p in backups.iterdir())
    assert len(remaining) == 10
    # The oldest were pruned; the just-written snapshot is the newest kept.
    assert "20200101T000000000000Z" not in remaining
    assert "20200101T000002000000Z" not in remaining
    assert remaining[-1] not in {f"20200101T0000{i:02d}000000Z" for i in range(12)}
