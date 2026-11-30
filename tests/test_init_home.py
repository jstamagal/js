"""`js init` in a js home: the layout's directories and an empty jsrc, no
stock files; `-b` moves the home aside first, `-a` also turns the moved home
into one checked tarball."""

from __future__ import annotations

import datetime
import errno
import io
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from js import entry, init_home, oslock, paths


@pytest.fixture
def where(tmp_path, monkeypatch):
    """A working directory outside any repository, and a home path below
    its own parent that does not exist yet."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return work, tmp_path / "user" / "home-js"


_FAKE_B3SUM = """#!{python}
import hashlib, os, sys
with open(os.environ["FAKE_B3SUM_LOG"], "a") as log:
    log.write("run\\n")
digest = hashlib.blake2b(digest_size=32)
for chunk in iter(lambda: sys.stdin.buffer.read(65536), b""):
    digest.update(chunk)
mode = os.environ.get("FAKE_B3SUM_MODE", "ok")
if mode == "fail":
    sys.exit(3)
print("not a digest" if mode == "garbage" else digest.hexdigest() + "  -")
"""


def _path_with(tmp_path: Path, monkeypatch, *, fake: bool) -> Path:
    """PATH holding only a fake `b3sum`, or nothing; the log of the fake's
    runs, one line each."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "b3sum.log"
    monkeypatch.setenv("FAKE_B3SUM_LOG", str(log))
    monkeypatch.setenv("PATH", str(bin_dir))
    if fake:
        program = bin_dir / "b3sum"
        program.write_text(_FAKE_B3SUM.format(python=sys.executable))
        program.chmod(0o755)
    return log


@pytest.fixture(params=["b3sum", "none"])
def hasher(request, tmp_path, monkeypatch):
    return request.param, _path_with(tmp_path, monkeypatch, fake=request.param == "b3sum")


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _answer(monkeypatch, text: str | None) -> None:
    """A terminal on stdin that answers ``text`` (end of input when it is
    empty), or with None, Ctrl-C."""
    monkeypatch.setattr(sys, "stdin", _Terminal(text or ""))
    if text is None:
        def interrupted(prompt=""):
            sys.stdout.write(prompt)
            raise KeyboardInterrupt
        monkeypatch.setattr("builtins.input", interrupted)


def _moved(home: Path, suffix: str = "") -> Path:
    return home.with_name(f"{home.name}-{datetime.date.today().isoformat()}{suffix}")


def _init(home: Path, *flags: str) -> int:
    return entry.main(["--home", str(home), "init", *flags])


def _files(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and not path.is_symlink()}


def test_a_missing_home_gets_the_layout_and_an_empty_jsrc_and_no_stock_files(where):
    _work, home = where
    assert _init(home) == 0
    assert _files(home) == {"jsrc": b""}
    for directory in paths.layout_dirs():
        assert directory.is_dir()
    assert os.readlink(home / "agents") == "etc/agents" and os.readlink(home / "skills") == "lib/skills"
    assert not (home / ".git").exists() and not (home.parent / ".git").exists()


def test_an_existing_home_is_left_as_it_is(where):
    _work, home = where
    (home / "etc" / "agents" / "slim").mkdir(parents=True)
    (home / "jsrc").write_text("set BANNER mine\n")
    (home / "etc" / "agents" / "slim" / "01-prompt.md").write_text("my slim\n")
    (home / "var").mkdir()
    (home / "var" / "sessions").write_text("not a directory\n")
    before = _files(home)

    assert _init(home) == 0

    assert _files(home) == before
    assert (home / "var" / "sessions").is_file()


def test_force_is_gone(where):
    _work, home = where
    with pytest.raises(SystemExit) as refused:
        _init(home, "-f")
    assert refused.value.code == 2
    assert not home.exists() or _files(home) == {}


def test_backup_moves_the_whole_home_aside_and_starts_over(where):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_text("set BANNER mine\n")
    (home / "var" / "sessions" / "s.jsonl").write_text("{}\n")
    (home / "etc" / "auth").mkdir()
    (home / "etc" / "auth" / "token").write_text("secret\n")
    before = _files(home)

    assert _init(home, "--backup") == 0

    moved = home.with_name(f"{home.name}-{datetime.date.today().isoformat()}")
    assert _files(moved) == before
    assert _files(home) == {"jsrc": b""}


def test_two_backups_in_one_day_do_not_collide(where):
    _work, home = where
    assert _init(home) == 0
    assert _init(home, "-b") == 0
    (home / "jsrc").write_text("second\n")
    assert _init(home, "-b") == 0
    stamp = datetime.date.today().isoformat()
    first, second = home.with_name(f"{home.name}-{stamp}"), home.with_name(f"{home.name}-{stamp}-2")
    assert first.is_dir() and second.is_dir()
    assert (second / "jsrc").read_text() == "second\n"
    assert (first / "jsrc").read_bytes() == b""


def _members(tarball: Path) -> dict[str, bytes]:
    with tarfile.open(tarball, "r:gz") as tar:
        return {member.name: tar.extractfile(member).read() for member in tar
                if member.isfile() or member.islnk()}


def test_archive_leaves_only_a_tarball_holding_every_file(where, hasher, monkeypatch, capsys):
    _work, home = where
    kind, log = hasher
    assert _init(home) == 0
    (home / "var" / "sessions" / "s.jsonl").write_text("{}\n")
    (home / "etc" / "agents" / "slim").mkdir()
    (home / "etc" / "agents" / "link").symlink_to("slim")
    os.link(home / "jsrc", home / "home" / "jsrc-again")
    before = _files(home)
    _answer(monkeypatch, "y\n")

    assert _init(home, "-a") == 0

    moved = home.with_name(f"{home.name}-{datetime.date.today().isoformat()}")
    tarball = init_home.tarball_name(moved, home.parent)
    assert not moved.exists()
    assert list(home.glob(".js-recovery-*")) == []
    held = _members(tarball)
    assert {name.removeprefix(moved.name + "/"): body for name, body in held.items()} == before
    with tarfile.open(tarball, "r:gz") as tar:
        assert tar.getmember(f"{moved.name}/etc/agents/link").linkname == "slim"
    assert _files(home) == {"jsrc": b""}
    assert [path.name for path in home.parent.iterdir() if path.name.startswith(".")] == []
    out = capsys.readouterr().out
    assert ("BLAKE3" if kind == "b3sum" else "sha256") in out
    # One process for the tarball's bytes, one for the moved home's.
    assert (log.read_text().count("run") if log.exists() else 0) == (2 if kind == "b3sum" else 0)


def test_archive_is_private_before_tar_writes_and_after_publication(where, monkeypatch):
    work, home = where
    assert _init(home) == 0
    target = init_home.tarball_name(_moved(home), work)
    staged = work / f".{target.name}.partial"
    add = tarfile.TarFile.add
    staged_modes = []

    def check_mode(tar, *args, **kwargs):
        staged_modes.append(stat.S_IMODE(staged.stat().st_mode))
        return add(tar, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "add", check_mode)
    umask = os.umask(0o022)
    try:
        assert _init(home, "-a", str(work)) == 0
    finally:
        os.umask(umask)

    assert staged_modes and set(staged_modes) == {0o600}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.parametrize("replace", [False, True])
def test_confirmation_preserves_changed_bytes_with_the_same_mode_size_and_mtime(where, monkeypatch, replace):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"old")
    (home / "etc" / "unchanged").write_bytes(b"kept in archive")
    moved = _moved(home)

    class Confirm(_Terminal):
        def readline(self, *args, **kwargs):
            path = moved / "jsrc"
            before = path.stat()
            destination = moved / "replacement" if replace else path
            destination.write_bytes(b"new")
            destination.chmod(stat.S_IMODE(before.st_mode))
            os.utime(destination, ns=(before.st_atime_ns, before.st_mtime_ns))
            if replace:
                destination.replace(path)
            after = path.stat()
            assert (after.st_mode, after.st_size, after.st_mtime_ns) == (
                before.st_mode, before.st_size, before.st_mtime_ns
            )
            return "yes\n"

    monkeypatch.setattr(sys, "stdin", Confirm())
    assert _init(home, "-a") == 1
    assert (moved / "jsrc").read_bytes() == b"new"
    assert not (moved / "etc" / "unchanged").exists()
    tarball = init_home.tarball_name(moved, home.parent)
    assert _members(tarball)[f"{moved.name}/jsrc"] == b"old"


@pytest.mark.parametrize("mode", ["fail", "garbage"])
def test_a_failing_b3sum_falls_back_to_sha256_and_says_so(where, tmp_path, monkeypatch, capsys, mode):
    _path_with(tmp_path, monkeypatch, fake=True)
    _work, home = where
    assert _init(home) == 0
    monkeypatch.setenv("FAKE_B3SUM_MODE", mode)
    _answer(monkeypatch, "yes\n")
    capsys.readouterr()

    assert _init(home, "-a") == 0

    captured = capsys.readouterr()
    assert "b3sum" in captured.err
    assert "sha256" in captured.out
    moved = home.with_name(f"{home.name}-{datetime.date.today().isoformat()}")
    assert init_home.tarball_name(moved, home.parent).is_file() and not moved.exists()


@pytest.mark.parametrize("answer", ["\n", "n\n", "", None])
def test_anything_but_yes_keeps_the_moved_home(where, monkeypatch, capsys, answer):
    _work, home = where
    assert _init(home) == 0
    before = _files(home)
    _answer(monkeypatch, answer)

    assert _init(home, "-a") == 0

    moved = _moved(home)
    assert _files(moved) == before
    assert init_home.tarball_name(moved, home.parent).is_file()
    out = capsys.readouterr().out
    assert str(init_home.tarball_name(moved, home.parent)) in out and f"Delete {moved}?" in out


def test_without_a_terminal_nobody_is_asked_and_the_moved_home_stays(where, capsys):
    _work, home = where
    assert _init(home) == 0
    before = _files(home)

    assert _init(home, "-a") == 0

    moved = _moved(home)
    assert _files(moved) == before
    assert init_home.tarball_name(moved, home.parent).is_file()
    assert "Delete" not in capsys.readouterr().out


def test_archive_into_a_directory_puts_the_tarball_there_only(where, tmp_path, monkeypatch):
    _work, home = where
    drive = tmp_path / "drive"
    drive.mkdir()
    assert _init(home) == 0
    _answer(monkeypatch, "y\n")

    assert _init(home, "-a", str(drive)) == 0

    moved = _moved(home)
    assert init_home.tarball_name(moved, drive).is_file()
    assert sorted(path.name for path in home.parent.iterdir()) == [home.name]
    assert [path.name for path in drive.iterdir()] == [f"{moved.name}.tar.gz"]


@pytest.mark.parametrize("bad", ["missing", "file", "inside"])
def test_a_bad_archive_directory_refuses_before_moving_anything(where, tmp_path, bad):
    _work, home = where
    assert _init(home) == 0
    target = {"missing": tmp_path / "no-such-drive", "file": tmp_path / "a-file",
              "inside": home / "work"}[bad]
    if bad == "file":
        target.write_text("x")
    before = _files(home)

    assert _init(home, "-a", str(target)) == 2

    assert _files(home) == before
    assert sorted(path.name for path in home.parent.iterdir()) == [home.name]


def test_a_second_archive_in_one_day_takes_the_next_name(where, tmp_path, monkeypatch):
    _work, home = where
    drive = tmp_path / "drive"
    drive.mkdir()
    assert _init(home) == 0
    # A tarball of that day already in the drive, its directory long gone.
    (drive / f"{_moved(home).name}.tar.gz").write_bytes(b"older")
    _answer(monkeypatch, "y\n")

    assert _init(home, "-a", str(drive)) == 0

    assert (drive / f"{_moved(home).name}.tar.gz").read_bytes() == b"older"
    assert init_home.tarball_name(_moved(home, "-2"), drive).is_file()


@pytest.mark.parametrize("argv", [["-a", "--full"], ["-a", "-b"]])
def test_archive_followed_by_another_flag_is_that_flag(where, argv):
    _work, home = where
    with pytest.raises(SystemExit) as refused:
        _init(home, *argv)
    assert refused.value.code == 2
    assert sorted(path.name for path in home.parent.iterdir()) == [home.name]


def test_a_running_session_stops_a_backup(where, monkeypatch):
    from js import memory
    from js.session_catalog import acquire_session

    work, home = where
    assert _init(home) == 0
    session = paths.sessions_root() / "-proj" / "repl-2026-11-27-12-00" / "session.jsonl"
    session.parent.mkdir(parents=True)
    memory.append_message(session, {"role": "user", "content": "here"})
    with acquire_session(session):
        before = _files(home)
        assert _init(home, "-b") == 1
        assert _files(home) == before
    assert not _moved(home).exists()


def _swap_a_body(staged: Path) -> None:
    """Rewrite the tarball whole and valid, one file's bytes changed and
    its size kept: only the bytes tell it apart."""
    with tarfile.open(staged, "r:gz") as tar:
        members = [(member, tar.extractfile(member).read() if member.isfile() else None) for member in tar]
    with tarfile.open(staged, "w:gz") as tar:
        for member, body in members:
            if member.name.endswith("/jsrc"):
                body = bytes(reversed(body))
            tar.addfile(member, io.BytesIO(body) if body is not None else None)


def _flip(staged: Path) -> None:
    data = bytearray(staged.read_bytes())
    data[len(data) // 2] ^= 0xFF
    staged.write_bytes(bytes(data))


def _truncate(staged: Path) -> None:
    os.truncate(staged, staged.stat().st_size // 2)


def _fail_write(*_args, **_kwargs):
    raise OSError(28, "No space left on device")


@pytest.mark.parametrize("break_it", ["flip", "truncate", "swap", "write"])
def test_a_tarball_that_fails_leaves_the_moved_home_whole(where, hasher, monkeypatch, capsys, break_it):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_text("set BANNER mine\n")
    (home / "var" / "sessions" / "s.jsonl").write_text("{}\n")
    before = _files(home)
    if break_it == "write":
        monkeypatch.setattr(tarfile.TarFile, "add", _fail_write)
    else:
        monkeypatch.setattr(init_home, "_written", {"flip": _flip, "truncate": _truncate, "swap": _swap_a_body}[break_it])

    assert _init(home, "--archive") != 0

    moved = home.with_name(f"{home.name}-{datetime.date.today().isoformat()}")
    assert _files(moved) == before
    assert not init_home.tarball_name(moved, home.parent).exists()
    assert [path.name for path in home.parent.iterdir() if path.name.startswith(".")] == []
    assert _files(home) == {"jsrc": b""}
    if break_it == "swap":
        assert "jsrc" in capsys.readouterr().err


def test_a_file_changed_after_the_tarball_was_written_is_not_removed(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    moved = home.with_name(f"{home.name}-{datetime.date.today().isoformat()}")

    def change(_staged):
        (moved / "jsrc").write_text("written after\n")

    monkeypatch.setattr(init_home, "_written", change)
    assert _init(home, "-a") != 0
    assert (moved / "jsrc").read_text() == "written after\n"
    assert not init_home.tarball_name(moved, home.parent).exists()


def test_the_home_holding_directory_and_the_home_itself_are_the_home_case(where, monkeypatch):
    _work, _home = where
    user = where[1].parent
    home = user / ".js"
    monkeypatch.setenv("JS_HOME", str(home))
    monkeypatch.chdir(user.parent)
    user.mkdir(exist_ok=True)
    monkeypatch.chdir(user)
    assert entry.main(["init"]) == 0
    assert (home / "jsrc").is_file() and not (user / ".git").exists()
    monkeypatch.chdir(home)
    assert entry.main(["init"]) == 0
    assert not (home / ".git").exists() and not (home / ".js").exists()


def test_a_project_init_never_runs_in_the_users_home_directory(where, monkeypatch):
    work, _home = where
    monkeypatch.setenv("HOME", str(work))
    monkeypatch.setenv("JS_HOME", str(work.parent / "elsewhere"))
    assert entry.main(["init"]) == 2
    assert list(work.iterdir()) == []


@pytest.mark.parametrize("flag", ["-b", "--backup", "-a", "--archive"])
def test_the_home_forms_are_refused_for_a_project(where, monkeypatch, flag):
    work, _home = where
    monkeypatch.setenv("JS_HOME", str(work.parent / "elsewhere"))
    with pytest.raises(SystemExit) as refused:
        entry.main(["init", flag])
    assert refused.value.code == 2
    assert list(work.iterdir()) == []


def test_full_is_refused_in_the_home(where):
    _work, home = where
    with pytest.raises(SystemExit) as refused:
        _init(home, "--full")
    assert refused.value.code == 2
    assert not (home / "jsrc").exists()


def test_after_a_start_init_makes_only_the_jsrc(where):
    _work, home = where
    paths.configure_home(home)
    paths.ensure_home()
    laid = init_home.lay(home)
    assert laid.made_files == ["jsrc"] and laid.made_dirs == []
    assert init_home._made(laid) == "jsrc"


@pytest.mark.parametrize("change", ["unlink", "truncate", "replace", "overwrite"])
def test_confirmation_keeps_entire_home_if_published_archive_changes(where, monkeypatch, change):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"old")
    (home / "etc" / "other").write_bytes(b"also archived")
    before = _files(home)
    moved = _moved(home)
    archive = init_home.tarball_name(moved, home.parent)

    def confirm(_moved):
        if change == "unlink":
            archive.unlink()
        elif change == "truncate":
            archive.write_bytes(b"")
        elif change == "replace":
            info = archive.stat()
            replacement = archive.with_suffix(".new")
            replacement.write_bytes(archive.read_bytes())
            replacement.chmod(stat.S_IMODE(info.st_mode))
            os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
            replacement.replace(archive)
        else:
            info = archive.stat()
            with archive.open("r+b") as stream:
                stream.write(b"bad!")
            os.utime(archive, ns=(info.st_atime_ns, info.st_mtime_ns))
        return True

    monkeypatch.setattr(init_home, "_delete_agreed", confirm)
    assert _init(home, "-a") == 1
    assert _files(moved) == before
    assert not list(home.glob(".js-recovery-*"))


def test_archive_header_permissions_must_match_the_moved_file(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").chmod(0o600)
    moved = _moved(home)
    monkeypatch.setattr(init_home, "_written", lambda _staged: (moved / "jsrc").chmod(0o640))
    _answer(monkeypatch, "yes\n")

    assert _init(home, "-a") == 1
    assert stat.S_IMODE((moved / "jsrc").stat().st_mode) == 0o640
    assert not init_home.tarball_name(moved, home.parent).exists()


def test_archive_can_remove_both_names_of_a_hardlinked_symlink(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    first = home / "first-link"
    first.symlink_to("missing-target")
    os.link(first, home / "second-link", follow_symlinks=False)
    _answer(monkeypatch, "yes\n")

    assert _init(home, "-a") == 0

    moved = _moved(home)
    assert not moved.exists()
    with tarfile.open(init_home.tarball_name(moved, home.parent), "r:gz") as tar:
        for name in ("first-link", "second-link"):
            assert tar.getmember(f"{moved.name}/{name}").linkname == "missing-target"


def test_startup_accepts_a_file_at_the_optional_schedule_log_path(where):
    _work, home = where
    assert _init(home) == 0
    log_dir = paths.schedule_logs_dir(home)
    log_dir.write_text("operator data")

    assert _init(home) == 0
    assert log_dir.read_text() == "operator data"


@pytest.mark.parametrize("change", ["unlink", "overwrite", "replace"])
@pytest.mark.parametrize("when", ["during cleanup", "after final read"])
def test_archive_remains_recoverable_if_public_path_changes(where, monkeypatch, change, when):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"first file")
    (home / "etc" / "other").write_bytes(b"other file")
    before = _files(home)
    moved = _moved(home)
    archive = init_home.tarball_name(moved, home.parent)
    unlink = Path.unlink
    signature = init_home._archive_signature
    _answer(monkeypatch, "yes\n")

    def change_archive():
        if change == "unlink":
            unlink(archive)
        elif change == "overwrite":
            info = archive.stat()
            with archive.open("r+b") as stream:
                stream.write(b"bad!")
            os.utime(archive, ns=(info.st_atime_ns, info.st_mtime_ns))
        else:
            replacement = archive.with_suffix(".new")
            replacement.write_bytes(b"replacement")
            replacement.replace(archive)

    def change_archive_after_first_removal(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.name == "other" and path.parent.parent == moved / "etc":
            change_archive()

    def change_archive_after_final_read(path, **kwargs):
        result = signature(path, **kwargs)
        if path == archive and not moved.exists() and result.digest == published.digest and not changed:
            changed.append(True)
            change_archive()
        return result

    changed = []
    def confirm(_moved):
        nonlocal published
        published = signature(archive)
        return True

    published = None
    if when == "during cleanup":
        monkeypatch.setattr(Path, "unlink", change_archive_after_first_removal)
    else:
        monkeypatch.setattr(init_home, "_delete_agreed", confirm)
        monkeypatch.setattr(init_home, "_archive_signature", change_archive_after_final_read)
    assert _init(home, "-a") == (0 if change == "unlink" else 1)
    assert not moved.exists()
    recovery = list(home.glob(".js-recovery-*/verified.tar.gz"))
    if change == "unlink":
        independent, = recovery
        assert independent.stat().st_ino != archive.stat().st_ino
        assert independent.read_bytes() == archive.read_bytes()
        verified = archive
    else:
        verified, = recovery
        assert archive.read_bytes().startswith(b"bad!" if change == "overwrite" else b"replacement")
    assert stat.S_IMODE(verified.stat().st_mode) == 0o600
    assert {name.removeprefix(moved.name + "/"): body
            for name, body in _members(verified).items()} == before


@pytest.mark.parametrize("change_mtime", [False, True])
def test_verify_compares_tar_mtime_at_pax_precision(where, monkeypatch, change_mtime):
    _work, home = where
    assert _init(home) == 0
    path = home / "jsrc"
    timestamp = 1_701_234_567_123_456_789
    os.utime(path, ns=(timestamp, timestamp))
    moved = _moved(home)
    if change_mtime:
        def change(_staged):
            later = timestamp + 1_000_000_000
            os.utime(moved / path.name, ns=(timestamp, later))

        monkeypatch.setattr(init_home, "_written", change)
    _answer(monkeypatch, "yes\n")

    assert _init(home, "-a") == int(change_mtime)
    assert moved.exists() == change_mtime
    assert init_home.tarball_name(moved, home.parent).exists() != change_mtime


def test_overwriting_restored_archive_cannot_change_recovery_copy(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"recover me")
    moved = _moved(home)
    public = init_home.tarball_name(moved, home.parent)
    remove = init_home.remove_archived
    sync = init_home._sync_dir
    _answer(monkeypatch, "yes\n")

    def remove_and_unlink(*args):
        result = remove(*args)
        public.unlink()
        return result

    def sync_and_overwrite(directory):
        if not moved.exists() and public.exists():
            recovery, = home.glob(".js-recovery-*/verified.tar.gz")
            assert public.stat().st_ino != recovery.stat().st_ino
            public.write_bytes(b"overwritten")
        sync(directory)

    monkeypatch.setattr(init_home, "remove_archived", remove_and_unlink)
    monkeypatch.setattr(init_home, "_sync_dir", sync_and_overwrite)
    assert _init(home, "-a") == 1
    assert not moved.exists()
    assert public.read_bytes() == b"overwritten"
    recovery, = home.glob(".js-recovery-*/verified.tar.gz")
    assert _members(recovery)[f"{moved.name}/jsrc"] == b"recover me"


def test_directory_mtime_changed_before_cleanup_is_preserved(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    directory = home / "empty"
    directory.mkdir()
    timestamp = 1_701_234_567_123_456_789
    os.utime(directory, ns=(timestamp, timestamp))
    moved = _moved(home)

    def confirm(_moved):
        os.utime(moved / directory.name, ns=(timestamp, timestamp + 1))
        return True

    monkeypatch.setattr(init_home, "_delete_agreed", confirm)
    assert _init(home, "-a") == 1
    assert (moved / directory.name).stat().st_mtime_ns == timestamp + 1
    assert not (moved / "jsrc").exists()


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_replacement_after_archive_check_survives_cleanup(where, monkeypatch, kind):
    work, home = where
    assert _init(home) == 0
    (home / "victim").write_bytes(b"archived")
    victim = _moved(home) / "victim"
    replacement = work / "replacement"
    if kind == "symlink":
        replacement.symlink_to("new target")
    else:
        replacement.write_bytes(b"unarchived")
    check = init_home._still_archived
    _answer(monkeypatch, "yes\n")

    def replace_after_check(path, archived):
        result = check(path, archived)
        if path.name == victim.name:
            assert result
            replacement.replace(victim)
        return result

    monkeypatch.setattr(init_home, "_still_archived", replace_after_check)

    result = _init(home, "-a")

    if kind == "symlink":
        assert os.readlink(victim) == "new target"
    else:
        assert victim.read_bytes() == b"unarchived"
    assert result == 1


@pytest.mark.parametrize("outcome", ["restore", "conflict", "check error", "restore error"])
def test_entry_replaced_before_claim_is_restored_or_retained(where, monkeypatch, outcome):
    work, home = where
    assert _init(home) == 0
    (home / "victim").write_bytes(b"archived")
    moved = _moved(home)
    victim = moved / "victim"
    replacement = work / "replacement"
    replacement.write_bytes(b"unarchived")
    rename = Path.rename
    check = init_home._still_archived
    link = os.link
    _answer(monkeypatch, "yes\n")

    def replace_at_claim(path, destination):
        if path == victim:
            replacement.replace(victim)
        return rename(path, destination)

    def check_claimed(path, archived):
        if path.name == victim.name:
            if outcome == "conflict":
                victim.symlink_to("new occupant")
            if outcome == "check error":
                raise OSError("claim read failed")
        return check(path, archived)

    def restore_claimed(src, dst, *args, **kwargs):
        if dst == victim and outcome == "restore error":
            raise PermissionError("claim restore failed")
        return link(src, dst, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", replace_at_claim)
    monkeypatch.setattr(init_home, "_still_archived", check_claimed)
    monkeypatch.setattr(os, "link", restore_claimed)

    assert _init(home, "-a") == 1

    claims = list(moved.glob(".js-archive-*/victim"))
    if outcome == "restore":
        assert claims == []
        assert victim.read_bytes() == b"unarchived"
    else:
        claimed, = claims
        assert claimed.read_bytes() == b"unarchived"
        if outcome == "conflict":
            assert os.readlink(victim) == "new occupant"
        else:
            assert not victim.exists()


def test_archive_removes_unchanged_fifo_after_claim(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    os.mkfifo(home / "pipe")
    moved = _moved(home)
    _answer(monkeypatch, "yes\n")

    assert _init(home, "-a") == 0
    assert not moved.exists()
    with tarfile.open(init_home.tarball_name(moved, home.parent), "r:gz") as tar:
        assert tar.getmember(f"{moved.name}/pipe").isfifo()


@pytest.mark.skipif(not Path("/proc/self/fdinfo").is_dir(), reason="requires Linux procfs descriptors")
@pytest.mark.parametrize("owner", ["same process", "child"])
@pytest.mark.parametrize("append", [False, True])
def test_cleanup_preserves_file_with_open_writer(where, monkeypatch, owner, append):
    _work, home = where
    assert _init(home) == 0
    (home / "victim").write_bytes(b"old")
    moved = _moved(home)
    victim = moved / "victim"
    check = init_home._still_archived
    child = None
    fd = None

    def confirm(_moved):
        nonlocal child, fd
        if owner == "same process":
            fd = os.open(victim, os.O_WRONLY | os.O_APPEND)
        else:
            child = subprocess.Popen(
                [sys.executable, "-c", """
import sys
with open(sys.argv[1], "ab", buffering=0) as stream:
    print("ready", flush=True)
    if sys.stdin.buffer.read(1):
        stream.write(b" new")
        print("appended", flush=True)
        sys.stdin.buffer.read(1)
""", str(victim)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            assert child.stdout.readline() == b"ready\n"
        return True

    def append_after_check(path, archived):
        matches = check(path, archived)
        if path.name == victim.name:
            assert matches
            if append and child is not None:
                child.stdin.write(b"w")
                child.stdin.flush()
                assert child.stdout.readline() == b"appended\n"
            elif append:
                os.write(fd, b" new")
        return matches

    monkeypatch.setattr(init_home, "_delete_agreed", confirm)
    monkeypatch.setattr(init_home, "_still_archived", append_after_check)
    try:
        assert _init(home, "-a") == 1
    finally:
        if child is not None:
            child.communicate(timeout=5)
        if fd is not None:
            os.close(fd)

    assert victim.read_bytes() == (b"old new" if append else b"old")
    archive = init_home.tarball_name(moved, home.parent)
    assert _members(archive)[f"{moved.name}/victim"] == b"old"


@pytest.mark.parametrize("change", ["unlink", "replace"])
def test_public_archive_checked_after_recovery_name_is_retired(where, monkeypatch, change):
    _work, home = where
    assert _init(home) == 0
    (home / "victim").write_bytes(b"recover me")
    moved = _moved(home)
    public = init_home.tarball_name(moved, home.parent)
    rename = os.rename
    _answer(monkeypatch, "yes\n")

    def retire_recovery_then_change_public(path, destination, **kwargs):
        result = rename(path, destination, **kwargs)
        if destination == Path("verified.tar.gz"):
            assert not moved.exists()
            if change == "unlink":
                public.unlink()
            else:
                replacement = public.with_suffix(".new")
                replacement.write_bytes(b"replacement")
                replacement.replace(public)
        return result

    monkeypatch.setattr(os, "rename", retire_recovery_then_change_public)
    assert _init(home, "-a") == (0 if change == "unlink" else 1)

    recovery, = home.glob(".js-recovery-*/verified.tar.gz")
    assert recovery.stat().st_ino != public.stat().st_ino
    assert _members(recovery)[f"{moved.name}/victim"] == b"recover me"
    if change == "unlink":
        assert public.read_bytes() == recovery.read_bytes()
    else:
        assert public.read_bytes() == b"replacement"


def test_archive_preserves_a_staging_file_from_an_earlier_attempt(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"home data")
    moved = _moved(home)
    public = init_home.tarball_name(moved, home.parent)
    partial = public.with_name(f".{public.name}.partial")
    partial.write_bytes(b"earlier staging data")
    _answer(monkeypatch, "yes\n")

    assert _init(home, "-a") == 1
    assert partial.read_bytes() == b"earlier staging data"
    assert (moved / "jsrc").read_bytes() == b"home data"


def test_archive_with_a_long_multibyte_home_name(where, monkeypatch):
    _work, base = where
    home = base.with_name("é" * 111)
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"archive data")
    _answer(monkeypatch, "yes\n")

    assert _init(home, "-a") == 0
    moved = _moved(home)
    assert not moved.exists()
    assert not list(home.glob(".js-recovery-*"))
    assert _members(init_home.tarball_name(moved, home.parent))[f"{moved.name}/jsrc"] == b"archive data"


def test_private_recovery_is_ready_in_the_new_home_before_cleanup(where, monkeypatch):
    work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"archive data")
    destination = work / "archives"
    destination.mkdir()
    moved = _moved(home)
    public = init_home.tarball_name(moved, destination)
    remove = init_home.remove_archived
    _answer(monkeypatch, "yes\n")

    def check_location(*args):
        pending, = home.glob(".js-recovery-*/pending.tar.gz")
        assert stat.S_IMODE(pending.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(pending.stat().st_mode) == 0o600
        assert pending.stat().st_ino != public.stat().st_ino or pending.stat().st_dev != public.stat().st_dev
        assert list(destination.iterdir()) == [public]
        assert _members(pending)[f"{moved.name}/jsrc"] == b"archive data"
        return remove(*args)

    monkeypatch.setattr(init_home, "remove_archived", check_location)
    assert _init(home, "-a", str(destination)) == 0
    assert not list(home.glob(".js-recovery-*"))


def test_failed_public_restoration_keeps_named_private_archive(where, monkeypatch, capsys):
    work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"archived")
    public = work / "existing.tar.gz"
    with tarfile.open(public, "w:gz") as tar:
        tar.add(home / "jsrc", arcname="jsrc")
    signature = init_home._archive_signature(public)
    recovery = init_home._prepare_recovery(home, public, signature)
    public.unlink()
    copy = init_home._copy_verified

    def public_directory_is_full(source, signature, directory, prefix, **kwargs):
        if directory == work:
            raise OSError(errno.ENOSPC, "archive destination is full")
        return copy(source, signature, directory, prefix, **kwargs)

    monkeypatch.setattr(init_home, "_copy_verified", public_directory_is_full)
    try:
        assert not init_home._finish_recovery(public, signature, recovery)
    finally:
        recovery.close()

    retained, = home.glob(".js-recovery-*/verified.tar.gz")
    assert _members(retained)["jsrc"] == b"archived"
    assert str(retained) in capsys.readouterr().err
    assert not public.exists()


def test_empty_directory_is_rechecked_after_cleanup_preflight(where, monkeypatch):
    _work, home = where
    assert _init(home) == 0
    empty = home / "empty"
    empty.mkdir()
    moved = _moved(home)
    new_mtime = empty.stat().st_mtime_ns + 1
    walk = os.walk
    _answer(monkeypatch, "yes\n")

    def walk_with_changed_mtime(top, *args, **kwargs):
        if top == moved and kwargs.get("topdown") is False:
            os.utime(moved / "empty", ns=(new_mtime, new_mtime))
        return walk(top, *args, **kwargs)

    monkeypatch.setattr(os, "walk", walk_with_changed_mtime)
    assert _init(home, "-a") == 1
    assert (moved / "empty").stat().st_mtime_ns == new_mtime


@pytest.mark.skipif(not Path("/proc/self/status").is_file(), reason="requires Linux procfs")
@pytest.mark.parametrize("readable", [True, False])
def test_cleanup_requires_a_conclusive_descriptor_scan_without_a_lease(where, monkeypatch, readable):
    _work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"archive data")
    _answer(monkeypatch, "yes\n")

    def cannot_read(_pid):
        raise PermissionError(errno.EACCES, "cannot inspect descriptors")

    monkeypatch.setattr(oslock, "try_read_lease", lambda _fd: None)
    monkeypatch.setattr(oslock, "_process_ids", lambda: [os.getpid()])
    if not readable:
        monkeypatch.setattr(oslock, "_descriptors", cannot_read)
    assert _init(home, "-a") == int(not readable)
    moved = _moved(home)
    if readable:
        assert not moved.exists()
    else:
        assert (moved / "jsrc").read_bytes() == b"archive data"


@pytest.mark.parametrize("restore_public", [False, True])
def test_archive_recovery_follows_renamed_replacement_home(where, monkeypatch, capsys, restore_public):
    work, home = where
    assert _init(home) == 0
    (home / "jsrc").write_bytes(b"archived profile")
    renamed_home = home.with_name("renamed-new-home")
    moved = _moved(home)
    public = init_home.tarball_name(moved, home.parent)
    relocated_public = work / "relocated.tar.gz"
    remove = init_home.remove_archived
    readlink = os.readlink
    _answer(monkeypatch, "yes\n")

    def without_procfs(path, *args, **kwargs):
        if os.fspath(path).startswith("/proc/self/fd/"):
            raise FileNotFoundError(path)
        return readlink(path, *args, **kwargs)

    def move_new_home(*args):
        pending, = home.glob(".js-recovery-*/pending.tar.gz")
        home.rename(renamed_home)
        substitute = home / pending.parent.name
        substitute.mkdir(parents=True)
        (substitute / pending.name).write_bytes(b"substitute pending")
        (substitute / "verified.tar.gz").write_bytes(b"substitute verified")
        if restore_public:
            public.rename(relocated_public)
        return remove(*args)

    monkeypatch.setattr(init_home, "remove_archived", move_new_home)
    monkeypatch.setattr(os, "readlink", without_procfs)

    assert _init(home, "-a") == 0
    assert not moved.exists()
    assert _members(public)[f"{moved.name}/jsrc"] == b"archived profile"
    substitute, = home.glob(".js-recovery-*")
    assert (substitute / "pending.tar.gz").read_bytes() == b"substitute pending"
    assert (substitute / "verified.tar.gz").read_bytes() == b"substitute verified"
    if restore_public:
        saved, = renamed_home.glob(".js-recovery-*/verified.tar.gz")
        assert saved.read_bytes() == public.read_bytes() == relocated_public.read_bytes()
        assert str(saved) in capsys.readouterr().out
    else:
        assert not list(renamed_home.glob(".js-recovery-*"))
