"""`js rotate` and `js rotate --restore`: old sessions and logs move to the archive
tree, compressed, and stay listed, searchable and resumable."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import lzma
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from repl_driver import stub_screen, turn_stub

from js import (
    archive,
    cli,
    entry,
    journal_tail,
    memory,
    paths,
    rotate,
    runtime,
    session_index,
    session_store,
    session_text,
)
from js.config import resolve_session_file
from js.session_catalog import acquire_session, catalog_sessions

DAY = 86400
OLD = time.time() - 60 * DAY


@pytest.fixture(autouse=True)
def fresh_tool_context(monkeypatch, tmp_path):
    from js.toolkit.core import ToolContext

    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))


@pytest.fixture
def project(monkeypatch, tmp_path):
    directory = tmp_path / "proj"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


def _session(project: Path, name: str, words: str, *, mtime: float | None = OLD) -> Path:
    path = session_store.project_folder(project) / name / session_store.SESSION_FILE
    memory.append_message(path, {"role": "user", "content": words})
    memory.append_message(path, {"role": "assistant", "content": "noted"})
    session_text.refresh(path)
    if mtime is not None:
        for each in (path, session_store.text_path(path)):
            if each.exists():
                os.utime(each, (mtime, mtime))
    return path


def _log(relative: str, *, mtime: float = OLD, size: int = 20000, root: Path | None = None) -> Path:
    path = (paths.logs_root() if root is None else root) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(b"line %d\n" % n for n in range(size)))
    os.utime(path, (mtime, mtime))
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree(root: Path) -> dict[str, tuple[int, int, str]]:
    return {str(path): (path.stat().st_size, path.stat().st_mtime_ns, _digest(path))
            for path in sorted(root.rglob("*")) if path.is_file()}


def _rotate(age: str = "30d") -> rotate.Tally:
    return rotate.rotate(rotate.parse_age(age), "xz")


@pytest.mark.parametrize("restore", [False, True])
def test_journal_rotation_during_lock_wait(project, monkeypatch, restore):
    session = _session(project, "lock-retry", "archived during open")
    original = session.read_bytes()
    flock = fcntl.flock

    def rotate_before_lock(fd, operation):
        monkeypatch.setattr(fcntl, "flock", flock)
        archive.archive_file(session, "xz")
        return flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", rotate_before_lock)
    with session_store.journal(session, restore=restore):
        assert session.exists() == restore
        with archive.open_read(session, binary=True) as stream:
            assert stream.read() == original
    assert archive.is_archived(session) != restore
    if restore:
        assert session.read_bytes() == original


# --- ages ---------------------------------------------------------------------


@pytest.mark.parametrize(("text", "idle_days", "selected"), [
    ("30d", 31, True), ("30d", 29, False), (">30d", 30, True), (">30d", 10, False),
    ("<7d", 3, True), ("<7d", 8, False), ("2w", 15, True), ("2w", 13, False),
    ("12h", 0.75, True), ("12h", 0.25, False),
])
def test_age_forms_select_by_modification_time(text, idle_days, selected):
    now = 1_000_000_000.0
    assert rotate.parse_age(text).selects(now - idle_days * DAY, now, 0) is selected


def test_the_floor_keeps_files_just_written_even_in_a_newer_than_window():
    now = 1_000_000_000.0
    assert rotate.parse_age("<7d").selects(now - 60, now, 3600) is False


@pytest.mark.parametrize("text", ["", "30", "d", "30x", ">=30d", "-3d"])
def test_ages_that_are_not_ages_are_refused(text):
    with pytest.raises(ValueError):
        rotate.parse_age(text)


# --- a rotated session --------------------------------------------------------


def test_a_rotated_session_keeps_its_bytes_and_its_place_in_the_mirror(project):
    session = _session(project, "2026-09-01T1200-ab12", "the zebra crossing")
    text = session_store.text_path(session)
    before = {session: (_digest(session), session.stat().st_mtime_ns),
              text: (_digest(text), text.stat().st_mtime_ns)}

    tally = _rotate()

    relative = session.relative_to(paths.var_dir())
    archived = paths.archive_root() / relative.parent / (relative.name + ".xz")
    assert not session.exists() and not text.exists()
    assert archived.is_file()
    assert archived.stat().st_mtime_ns == before[session][1]
    assert tally.files == 2
    for live, (digest, mtime_ns) in before.items():
        assert archive.restore(live)
        assert _digest(live) == digest
        assert live.stat().st_mtime_ns == mtime_ns
    assert not archived.exists()


def test_rotation_discards_an_uncommitted_tail(project):
    session = _session(project, "interrupted", "committed question")
    before = session.read_bytes()
    journal_tail._checkpoint(session).write_text(str(len(before)))
    with session.open("ab") as stream:
        stream.write(b'{"kind":"mark","version":1,"marker":"rollback_to:0"}\n')
    os.utime(session, (OLD, OLD))

    tally = _rotate()

    assert tally.failed == 0
    assert not session.exists()
    assert not journal_tail.pending(session)
    assert archive.restore(session)
    assert session.read_bytes() == before


def test_a_rotated_session_is_listed_searched_and_read(project):
    session = _session(project, "2026-09-01T1200-ab12", "the zebra crossing")
    rows_before = [row.lines for row in session_text.rows(session)]

    _rotate()

    [listed] = [record for record in catalog_sessions(paths.sessions_root()) if record["path"] == str(session)]
    assert listed["user_turns"] == 1
    assert listed["archived"] is True
    assert str(session.resolve(strict=False)) in {entry["path"] for entry in session_index.catalog()}
    assert str(session.resolve(strict=False)) in session_index.search("zebra")
    assert [row.lines for row in session_text.rows(session)] == rows_before
    name = session.parent.name
    assert session_store.find(name, Path(name), session.parent.parent) == session
    assert not session.exists()


def test_resolving_a_rotated_session_restores_it_and_says_so(project, capsys):
    session = _session(project, "kept", "named and old")
    digest = _digest(session)
    _rotate()

    found = resolve_session_file(session_store.project_folder(project), "kept", create=True)

    assert found == session
    assert _digest(session) == digest
    assert len(memory.load_messages(session)) == 2
    assert "kept" in capsys.readouterr().err


def test_appending_to_a_rotated_session_continues_it(project):
    session = _session(project, "2026-09-01T1200-ab12", "first words")
    _rotate()

    memory.append_message(session, {"role": "user", "content": "more words"})

    assert [m["content"] for m in memory.load_messages(session)] == ["first words", "noted", "more words"]
    assert not archive.archives_of(session)


def test_last_resumes_a_rotated_session_with_its_history(project, monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(
        lambda cfg, system, messages, *a, **k: messages.append({"role": "assistant", "content": "ok"})))
    stub_screen(monkeypatch, ["first run"], wait=True)
    assert cli.main([]) == 0
    [session] = archive.files_under(paths.sessions_root(), session_store.SESSION_FILE)
    for each in (session, session_store.text_path(session)):
        os.utime(each, (OLD, OLD))
    _rotate()
    assert not session.exists()
    seen: list = []
    stub_screen(monkeypatch, ["second run"], wait=True)
    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(
        lambda cfg, system, messages, *a, **k: seen.append([m["content"] for m in messages])))

    assert cli.main(["--last"]) == 0

    assert seen == [["first run", "ok", "second run"]]
    assert session.is_file()
    assert archive.files_under(paths.sessions_root(), session_store.SESSION_FILE) == [session]


# --- what is left alone -------------------------------------------------------


def test_a_file_another_process_has_open_is_not_rotated(project):
    session = _session(project, "2026-09-01T1200-ab12", "open")
    log = _log("troop/run-1.log")
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys; a = open(sys.argv[1]); b = open(sys.argv[2]); sys.stdin.read()",
         str(session), str(log)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        while not ({rotate._identity(session), rotate._identity(log)} <= rotate._open_files()):
            assert holder.poll() is None
            time.sleep(0.01)
        _rotate()
    finally:
        holder.communicate(b"")
    assert session.is_file() and log.is_file()


def test_a_log_opened_while_it_was_compressed_stays(project, monkeypatch):
    log = _log("troop/run-1.log")
    digest = _digest(log)
    calls = []

    def opened_during_compression():
        calls.append(1)
        return set() if len(calls) == 1 else {rotate._identity(log)}

    monkeypatch.setattr(rotate, "_open_files", opened_during_compression)
    tally = rotate.rotate(rotate.parse_age("30d"), "xz")

    assert _digest(log) == digest
    assert [path for path, _ in tally.skipped] == [log]


def test_a_session_someone_is_in_is_not_rotated(project):
    session = _session(project, "2026-09-01T1200-ab12", "in use")
    with acquire_session(session):
        os.utime(session, (OLD, OLD))
        tally = _rotate()
    assert session.is_file()
    assert not archive.archives_of(session)
    assert tally.files == 0


def test_a_session_whose_write_lock_is_held_is_not_rotated(project, monkeypatch):
    session = _session(project, "2026-09-01T1200-ab12", "being written")
    # The lock alone, as a writer in another mount namespace would hold it.
    monkeypatch.setattr(rotate, "_open_files", set)
    with open(session, "rb") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        tally = _rotate()
    assert session.is_file()
    assert not archive.archives_of(session)
    assert [path for path, _ in tally.skipped] == [session]


def test_a_young_chat_and_its_logs_stay_and_an_old_chat_goes_whole(project):
    young = _session(project, "2026-11-27T1200-cd34", "fresh", mtime=None)
    old = _session(project, "2026-09-01T1200-ab12", "stale")
    young_log = _log(paths.DEBUG_LOG, root=young.parent)
    old_log = _log(paths.DEBUG_LOG, root=old.parent)
    screen_log = _log(paths.SCREEN_LOG, root=old.parent)
    orphan = _log("troop/run-1.log")
    recent_orphan = _log("troop/run-2.log", mtime=time.time())
    packed = _log("archive/earlier.tar.zst")

    _rotate()

    assert young.is_file() and young_log.is_file() and recent_orphan.is_file() and packed.is_file()
    for gone in (old, old_log, screen_log, orphan):
        assert not gone.exists()
        assert archive.is_archived(gone)
    archived = paths.archive_root() / old.parent.relative_to(paths.var_dir())
    assert (archived / (paths.SCREEN_LOG + ".xz")).is_file()


def test_a_dry_run_changes_nothing(project, capsys):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    _log(paths.DEBUG_LOG, root=session.parent)
    before = _tree(paths.home())

    assert entry.main(["rotate", "--dry-run"]) == 0

    assert _tree(paths.home()) == before
    assert not paths.archive_root().exists()
    assert "2026-09-01T1200-ab12" in capsys.readouterr().out


def test_a_dry_run_restore_changes_nothing(project, capsys):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    _log(paths.DEBUG_LOG, root=session.parent)
    _rotate()
    before = _tree(paths.home())

    assert entry.main(["rotate", "--restore", "--dry-run"]) == 0
    assert entry.main(["rotate", "--restore", session.parent.name, "--dry-run"]) == 0

    assert _tree(paths.home()) == before
    assert not session.exists()
    assert session.parent.name in capsys.readouterr().out


def test_restore_puts_one_chat_back_with_its_logs(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    other = _session(project, "2026-09-02T1200-ef56", "also stale")
    log = _log(paths.DEBUG_LOG, root=session.parent)
    digest = _digest(log)
    _rotate()

    assert entry.main(["rotate", "--restore", session.parent.name]) == 0

    assert session.is_file() and session_store.text_path(session).is_file()
    assert _digest(log) == digest
    assert archive.is_archived(other)


def test_restore_puts_everything_back_and_the_tree_matches(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    _log(paths.DEBUG_LOG, root=session.parent)
    _log("troop/run-1.log")

    def kept(tree):
        # The search index is derived, and the lock files nothing held are
        # removed with their session.
        return {path: entry for path, entry in tree.items()
                if "/cache/" not in path and not path.endswith(".lock")}

    before = kept(_tree(paths.home()))
    _rotate()

    assert entry.main(["rotate", "--restore"]) == 0

    assert kept(_tree(paths.home())) == before


# --- stopping part way --------------------------------------------------------


def test_bulk_restore_uses_only_rotation_namespaces(project):
    root = paths.archive_root()
    payload = b"earlier notes\n"
    for relative in ("home/agent/study/notes.gz", "-external/study/notes.gz"):
        packed = root / relative
        packed.parent.mkdir(parents=True)
        packed.write_bytes(gzip.compress(payload))
    old_rotation = root / "log" / "old.log.xz"
    old_rotation.parent.mkdir()
    old_rotation.write_bytes(lzma.compress(payload))

    assert entry.main(["rotate", "--restore"]) == 0

    assert (paths.logs_root() / "old.log").read_bytes() == payload
    for relative in ("home/agent/study/notes.gz", "-external/study/notes.gz"):
        assert (root / relative).is_file()
        assert not (paths.var_dir() / relative.removesuffix(".gz")).exists()


def test_rotation_cannot_remove_a_log_while_restore_is_publishing(project, monkeypatch):
    log = _log("run.log")
    original = log.read_bytes()
    archived = archive.archive_file(log, "xz").archive
    original_sync = archive._fsync_dir
    attempted = []

    def rotate_after_link(directory):
        if directory == log.parent:
            attempted.append(_rotate())
        original_sync(directory)

    monkeypatch.setattr(archive, "_fsync_dir", rotate_after_link)
    assert archive.restore(log)

    assert len(attempted) == 1
    assert (log.read_bytes() if log.is_file() else lzma.decompress(archived.read_bytes())) == original


def test_rotation_retries_sidecars_after_its_record_was_archived(project, monkeypatch):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    log = _log(paths.SCREEN_LOG, root=session.parent)
    original = log.read_bytes()
    archive_file = archive.archive_file

    def fail_sidecar(path, *args, **kwargs):
        if path == log:
            raise OSError(28, "No space left on device")
        return archive_file(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(archive, "archive_file", fail_sidecar)
        assert _rotate().failed == 1
    assert archive.is_archived(session)
    assert log.read_bytes() == original

    assert _rotate().failed == 0
    assert archive.is_archived(log)
    assert archive.restore(log)
    assert log.read_bytes() == original


@pytest.mark.parametrize("corrupt", [lzma.compress(b"truncated")[:-4], b"invalid xz"])
def test_corrupt_archive_does_not_interrupt_bulk_restore(project, corrupt):
    bad = _log("a.log")
    good = _log("z.log")
    original = good.read_bytes()
    bad_archive = archive.archive_file(bad, "xz").archive
    archive.archive_file(good, "xz")
    bad_archive.write_bytes(corrupt)

    restored, _, failed = rotate.restore_all(rotate.archived_files())

    assert restored == 1 and [path for path, _ in failed] == [bad]
    assert bad_archive.read_bytes() == corrupt and not bad.exists()
    assert good.read_bytes() == original


@pytest.mark.parametrize("with_xz", [False, True])
def test_corrupt_gzip_deflate_is_preserved_and_bulk_restore_continues(project, with_xz):
    bad = _log("a.log")
    good = _log("z.log")
    original = bad.read_bytes()
    good_bytes = good.read_bytes()
    corrupt = bytes.fromhex("1f8b08000000000000ff07")
    gzip_path = archive.archive_path(bad, "gz")
    archive.archive_file(bad, "xz" if with_xz else "gz")
    gzip_path.write_bytes(corrupt)
    archive.archive_file(good, "xz")

    restored, _, failed = rotate.restore_all(rotate.archived_files())

    assert gzip_path.read_bytes() == corrupt
    assert good.read_bytes() == good_bytes
    if with_xz:
        assert restored == 2 and not failed and bad.read_bytes() == original
    else:
        assert restored == 1 and [path for path, _ in failed] == [bad] and not bad.exists()


def test_rotation_leaves_schedule_logs_available_for_cron_append(project):
    log = _log("schedule/rotate.log")
    original = log.read_bytes()
    _rotate()
    with log.open("ab") as out:
        out.write(b"next run\n")
    _rotate()

    assert log.read_bytes() == original + b"next run\n"
    assert not archive.archives_of(log)


def test_a_rotation_that_fails_before_the_rename_leaves_the_original(project, monkeypatch):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    digest = _digest(session)

    def broken(*_args):
        raise OSError("disk went away")

    monkeypatch.setattr(archive, "_digest_archive", broken)
    tally = _rotate()

    assert _digest(session) == digest
    assert not archive.archives_of(session)
    assert tally.files == 0
    assert not [path for path in paths.archive_root().rglob("*") if path.is_file()]


def test_a_rotation_stopped_before_the_original_was_removed_reads_and_rotates_again(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    digest = _digest(session)
    # The state a stop between the rename and the unlink leaves: both, identical.
    copy = archive.archive_path(session, "xz")
    original = session.read_bytes()
    archive.archive_file(session, "xz")
    session.write_bytes(original)
    os.utime(session, (OLD, OLD))
    assert copy.is_file() and session.is_file()

    assert memory.load_messages(session)[0]["content"] == "stale"
    _rotate()

    assert not session.exists()
    assert archive.restore(session)
    assert _digest(session) == digest


def test_a_restore_beside_a_live_file_leaves_both(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    original = session.read_bytes()
    archive.archive_file(session, "xz")
    session.write_bytes(original)
    [archived] = archive.archives_of(session)

    assert archive.restore(session) is False

    assert archived.is_file()
    assert session.read_bytes() == original


def test_a_restore_that_runs_out_of_space_keeps_the_archive(project, monkeypatch):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    _rotate()
    [archived] = archive.archives_of(session)
    real_link = os.link

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "link", full)
    with pytest.raises(OSError):
        archive.restore(session)
    monkeypatch.setattr(os, "link", real_link)

    assert archived.is_file()
    assert not session.exists()
    assert not [path for path in session.parent.iterdir() if path.name.endswith(".tmp")]
    assert archive.restore(session)


def test_an_archive_that_is_not_a_prefix_of_the_live_file_is_left_alone(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    _rotate()
    [archived] = archive.archives_of(session)
    session.write_text("something else\n", encoding="utf-8")
    os.utime(session, (OLD, OLD))
    held = archived.read_bytes()

    tally = _rotate()

    assert archived.read_bytes() == held
    assert session.read_text(encoding="utf-8") == "something else\n"
    assert [path for path, _ in tally.skipped] == [session]


# --- formats, settings and writers ----------------------------------------------


def test_gz_round_trips(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    digest = _digest(session)

    rotate.rotate(rotate.parse_age("30d"), "gz")

    assert archive.archive_path(session, "gz").is_file()
    assert not session.exists()
    # Loading the conversation puts it back.
    assert memory.load_messages(session)[0]["content"] == "stale"
    assert _digest(session) == digest
    assert not archive.archives_of(session)


def test_the_command_reads_the_format_and_age_settings(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale", mtime=time.time() - 3 * DAY)
    assert entry.main(["rotate", "--extra", "ROTATE_FORMAT=gz"]) == 0
    assert session.is_file()

    assert entry.main(["rotate", "--extra", "ROTATE_FORMAT=gz", "--extra", "ROTATE_AGE=2d"]) == 0

    assert archive.archive_path(session, "gz").is_file()


def test_a_log_sink_opened_on_a_rotated_log_continues_it(project):
    from js import debug_trace, transcript

    request_log = _log("defaultagent/2026-09-01T1200-ab12.log")
    screen_log = _log("transcript/defaultagent/2026-09-01T1200-ab12.log")
    held = {path: path.read_bytes() for path in (request_log, screen_log)}
    _rotate()
    assert not request_log.exists() and not screen_log.exists()

    request_sink = debug_trace.open_debug_trace_sink([request_log])
    request_sink.write("more\n")
    request_sink.close()
    screen_sink = transcript.open_transcript_sink([screen_log])
    screen_sink.write_plain("more\n")
    screen_sink.close()

    for path, before in held.items():
        after = path.read_bytes()
        assert after.startswith(before) and len(after) > len(before)
        assert not archive.archives_of(path)


def test_a_chat_rotates_with_its_subagent_runs_and_keeps_its_images(project):
    session = _session(project, "2026-09-01T1200-ab12", "stale")
    child = session.parent / paths.AGENTS_DIR / "explore-01" / session_store.SESSION_FILE
    memory.append_message(child, {"role": "user", "content": "look"})
    os.utime(child, (OLD, OLD))
    image = session.parent / paths.IMAGES_DIR / ("0" * 64)
    image.parent.mkdir()
    image.write_bytes(b"\x89PNG")

    _rotate()

    mirror = paths.archive_root() / session.parent.relative_to(paths.var_dir())
    assert (mirror / paths.AGENTS_DIR / "explore-01" / (session_store.SESSION_FILE + ".xz")).is_file()
    assert not child.exists()
    assert image.read_bytes() == b"\x89PNG"
    assert session_store.restore_rotated(session)
    assert child.is_file()
