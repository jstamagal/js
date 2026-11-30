"""The rules of `js cleanup` (`js.cleanup`): what each stage of the clock does
to a piece of work, that an interrupted stage change is finished or undone,
that a run with nothing due changes nothing, and that nothing outside the
workspace and its archive area is touched."""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from js import archive, cleanup, oslock, paths, session_catalog, session_store

DAY = 86400
AGES = cleanup.Ages(archive=30 * DAY, gzip=60 * DAY, tar=90 * DAY)
NOW = time.time()


def elf(e_type: int, machine: int = 62) -> bytes:
    """A little-endian ELF header of the given type and machine (x86-64 by
    default), padded with NULs."""
    return (b"\x7fELF\x02\x01\x01" + b"\0" * 9 + e_type.to_bytes(2, "little")
            + machine.to_bytes(2, "little") + b"\0" * 44)


def age(path: Path, days: float) -> None:
    """Set every file and directory under ``path`` to ``days`` old by their
    modification times. Their change times stay now, so the live stage, which
    counts those too, is reached by a run ``days`` later (`run`)."""
    stamp = NOW - days * DAY
    for root, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            os.utime(Path(root) / name, (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def snapshot(*roots: Path) -> dict:
    out = {}
    for root in roots:
        for current, dirs, files in os.walk(root):
            for name in [*dirs, *files]:
                path = Path(current) / name
                stat = path.lstat()
                out[str(path)] = (stat.st_mtime, path.read_bytes() if path.is_file() and not path.is_symlink() else None)
    return out


@pytest.fixture
def spaces(tmp_path):
    workspace, area = tmp_path / "work", tmp_path / "archive" / "work"
    workspace.mkdir()
    return workspace, area


def run(workspace: Path, area: Path, days: float = 0, **kwargs) -> cleanup.Report:
    """A run ``days`` from now."""
    return cleanup.Cleanup(workspace, AGES, archive=area, log=area.parent / "cleanup.log",
                           now=NOW + days * DAY, **kwargs).run()


def build_piece(workspace: Path) -> Path:
    piece = workspace / "sdcpp-bench"
    build = piece / "sd" / "build"
    (build / "CMakeFiles" / "3.31.0").mkdir(parents=True)
    (build / "CMakeFiles" / "ggml.dir").mkdir()
    (build / "bin").mkdir()
    (build / "Testing" / "Temporary").mkdir(parents=True)
    (piece / "sd" / "CMakeLists.txt").write_text("project(sd)\n")
    (build / "CMakeCache.txt").write_text("CMAKE_BUILD_TYPE:STRING=Release\n")
    (build / "CMakeFiles" / "3.31.0" / "CMakeCXXCompiler.cmake").write_text('set(CMAKE_CXX_COMPILER_VERSION "19.1")\n')
    (build / "CMakeFiles" / "ggml.dir" / "ggml.c.o").write_bytes(elf(1))
    (build / "bin" / "sd").write_bytes(elf(2))
    (build / "libggml.so.1").write_bytes(elf(3))
    (build / "ggml.hip-amdgcn-amd-amdhsa--gfx1030").write_bytes(elf(3, machine=224))
    (build / "libggml.so").symlink_to("libggml.so.1")
    (build / "libggml.a").write_bytes(b"!<arch>\n" + b"\0" * 8)
    (build / "build.ninja").write_text("rule cc\n")
    (build / "compile_commands.json").write_text("[]\n")
    (build / "Testing" / "Temporary" / "LastTest.log").write_text("100% tests passed\n")
    (build / "bench-tp16.csv").write_text("threads,it/s\n16,3.2\n")
    (piece / "NOTES.md").write_text("tensor parallel sd.cpp, it/s per thread count\n")
    (piece / "render.mp4").write_bytes(b"\0\0\0\x18ftypisom" + b"\0" * 32)
    (piece / "node_modules" / "left-pad").mkdir(parents=True)
    (piece / "node_modules" / "left-pad" / "index.js").write_text("module.exports = 1\n")
    return piece


def test_a_piece_past_thirty_days_is_archived_with_its_junk_gone(spaces):
    workspace, area = spaces
    build_piece(workspace)

    report = run(workspace, area, days=40)

    archived = area / "sdcpp-bench"
    assert not (workspace / "sdcpp-bench").exists()
    assert (archived / "NOTES.md").is_file() and (archived / "sd" / "CMakeLists.txt").is_file()
    kept = archived / cleanup.BUILD_KEPT / "sd" / "build"
    for name in ("CMakeCache.txt", "CMakeFiles/3.31.0/CMakeCXXCompiler.cmake", "bin/sd", "libggml.so.1",
                 "compile_commands.json", "Testing/Temporary/LastTest.log", "bench-tp16.csv"):
        assert (kept / name).is_file(), name
    assert (kept / "libggml.so").is_symlink()
    assert not (kept / "libggml.a").exists() and not (kept / "build.ninja").exists()
    assert not (kept / "ggml.hip-amdgcn-amd-amdhsa--gfx1030").exists()
    assert not (kept / "CMakeFiles" / "ggml.dir").exists()
    assert not (archived / "sd" / "build").exists()
    assert not (archived / "render.mp4").exists() and not (archived / "node_modules").exists()
    assert report.archived == ["sdcpp-bench"] and report.freed > 0
    log = (area.parent / "cleanup.log").read_text().splitlines()
    assert any("  deleted  " in line and line.split("  ")[2].endswith("render.mp4") for line in log)
    assert any("  moved  " in line and f"->  {area / 'sdcpp-bench'}" in line for line in log)
    index = (area / cleanup.INDEX).read_text()
    assert "## sdcpp-bench" in index and "render.mp4" in index and "bench-tp16.csv" in index
    assert str(area / cleanup.INDEX) in (workspace / cleanup.INDEX).read_text()


def test_a_young_piece_is_left_untouched(spaces):
    workspace, area = spaces
    piece = build_piece(workspace)
    before = snapshot(piece)

    report = run(workspace, area, days=10)

    assert snapshot(piece) == before
    assert report.removed == report.moved == 0


def test_a_second_run_with_nothing_due_changes_nothing(spaces):
    workspace, area = spaces
    build_piece(workspace)
    run(workspace, area, days=40)
    before = snapshot(workspace, area)

    report = run(workspace, area, days=40)

    assert snapshot(workspace, area) == before
    assert report.removed == report.moved == 0 and not report.lines


def test_a_dry_run_changes_nothing_and_says_what_it_would_do(spaces):
    workspace, area = spaces
    build_piece(workspace)
    before = snapshot(workspace)

    report = run(workspace, area, days=40, dry=True)

    assert snapshot(workspace) == before and not area.exists()
    assert report.archived == ["sdcpp-bench"] and report.removed


def test_loose_files_go_by_day_text_kept_binaries_removed(spaces):
    workspace, area = spaces
    (workspace / "argsort-gpu1.log").write_text("1.9 ms\n")
    (workspace / "ik-argsort.o").write_bytes(elf(1))

    assert run(workspace, area, days=10).moved == 0
    run(workspace, area, days=45)

    day = cleanup._date(NOW)
    assert (area / f"loose-{day}" / "argsort-gpu1.log").read_text() == "1.9 ms\n"
    assert not (workspace / "ik-argsort.o").exists() and not (area / f"loose-{day}" / "ik-argsort.o").exists()


def test_a_tree_copied_in_with_old_times_is_as_new_as_the_copy(spaces):
    workspace, area = spaces
    piece = workspace / "backup-copy"
    piece.mkdir()
    (piece / "notes.md").write_text("copied\n")
    age(piece, 400)

    report = run(workspace, area)

    assert (piece / "notes.md").is_file() and report.moved == 0


def test_files_the_workspace_repository_tracks_stay(spaces):
    workspace, area = spaces
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (workspace / "run.sh").write_text("echo\n")
    subprocess.run(["git", "-C", str(workspace), "add", "run.sh"], check=True)

    run(workspace, area, days=45)

    assert (workspace / "run.sh").is_file()


def test_nested_workspace_discovers_enclosing_git_despite_inherited_ceiling(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    _git("init", "-q", str(tmp_path))
    (workspace / "tracked.bin").write_bytes(b"\0tracked")
    (workspace / "untracked.bin").write_bytes(b"\0untracked")
    _git("-C", str(tmp_path), "add", str(workspace / "tracked.bin"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GIT_DISCOVERY_ACROSS_FILESYSTEM", "0")

    report = run(workspace, area, days=40)

    assert not report.failed
    assert (workspace / "tracked.bin").read_bytes() == b"\0tracked"
    assert not (workspace / "untracked.bin").exists()


@pytest.mark.parametrize("broken", ["gitdir", "index"])
def test_a_git_discovery_or_index_error_leaves_live_files_in_place(spaces, broken):
    workspace, area = spaces
    binary = workspace / "data.bin"
    binary.write_bytes(b"\0keep")
    if broken == "gitdir":
        (workspace / ".git").write_text("gitdir: missing-worktree-metadata\n")
    else:
        _git("init", "-q", str(workspace))
        _git("-C", str(workspace), "add", "data.bin")
        (workspace / ".git" / "index").write_bytes(b"invalid index")

    report = run(workspace, area, days=40)

    assert [path for path, _ in report.failed] == [workspace]
    assert report.freed == 0 and binary.read_bytes() == b"\0keep"


def test_gzip_at_sixty_days_then_tar_at_ninety(spaces):
    workspace, area = spaces
    build_piece(workspace)
    run(workspace, area, days=40)
    piece = area / "sdcpp-bench"
    original = (piece / "NOTES.md").read_bytes()
    stamp = (piece / "NOTES.md").stat().st_mtime

    report = run(workspace, area, days=70)

    assert report.gzipped == ["sdcpp-bench"]
    assert not (piece / "NOTES.md").exists()
    assert gzip.decompress((piece / "NOTES.md.gz").read_bytes()) == original
    assert (piece / "NOTES.md.gz").stat().st_mtime == stamp
    assert "gzipped" in (area / cleanup.INDEX).read_text()

    report = run(workspace, area, days=100)

    tar = area / "sdcpp-bench.tar"
    assert report.tarred == ["sdcpp-bench"] and tar.is_file() and not piece.exists()
    with tarfile.open(tar) as archive:
        assert "sdcpp-bench/NOTES.md.gz" in archive.getnames()
    index = (area / cleanup.INDEX).read_text()
    assert "tarred" in index and "sdcpp-bench/NOTES.md.gz" in index
    [pending] = (area / cleanup.PENDING).iterdir()
    packed_size = cleanup.size(pending / "original")
    assert run(workspace, area, days=101).freed == packed_size
    assert not list((area / cleanup.PENDING).iterdir())
    assert not (area / cleanup.RECOVERY).exists()


def test_a_piece_past_ninety_days_reaches_the_last_stage_in_one_run(spaces):
    workspace, area = spaces
    build_piece(workspace)

    run(workspace, area, days=120)

    assert (area / "sdcpp-bench.tar").is_file() and not (area / "sdcpp-bench").exists()


@pytest.mark.parametrize("already_swapped", [False, True])
def test_an_interrupted_gzip_swap_is_finished(spaces, already_swapped):
    workspace, area = spaces
    old = area / ".piece.cleanup-old"
    new = area / ("piece" if already_swapped else ".piece.cleanup-new")
    old.mkdir(parents=True)
    (old / "a.txt").write_text("a\n")
    new.mkdir()
    (new / "a.txt.gz").write_bytes(gzip.compress(b"a\n"))

    age(new, 80)
    run(workspace, area, days=20)

    with tarfile.open(area / "piece.tar") as packed:
        member = packed.extractfile("piece/a.txt.gz")
        assert gzip.decompress(member.read()) == b"a\n"
        assert "piece/a.txt.gz.gz" not in packed.getnames()
    assert not old.exists() and not new.exists()
    originals = [slot / "original" for slot in (area / cleanup.PENDING).iterdir()]
    assert {child.name for original in originals for child in original.iterdir()} == {"a.txt", "a.txt.gz"}
    assert run(workspace, area, days=21).freed == 2 + len(gzip.compress(b"a\n"))
    assert not list((area / cleanup.PENDING).iterdir())


@pytest.mark.parametrize("published", [False, True])
def test_gzip_recovery_preserves_a_newer_original(spaces, published):
    workspace, area = spaces
    area.mkdir(parents=True)
    old = area / ".piece.cleanup-old"
    old.mkdir()
    (old / "notes").write_bytes(b"later original bytes")
    packed = area / ("piece" if published else ".piece.cleanup-new")
    packed.mkdir()
    (packed / "notes.gz").write_bytes(gzip.compress(b"earlier draft"))
    cleanup_run = cleanup.Cleanup(workspace, AGES, archive=area, now=NOW)
    if published:
        cleanup_run._save_record("piece", {"gzipped": "2026-11-29"})

    report = run(workspace, area)

    assert report.failed and not old.exists()
    assert (area / "piece" / "notes").read_bytes() == b"later original bytes"
    assert not cleanup_run._record("piece").get("gzipped")
    if published:
        assert gzip.decompress((area / "piece-gzip-recovery" / "notes.gz").read_bytes()) == b"earlier draft"
    else:
        assert not packed.exists()


def test_an_interruption_between_gzip_renames_keeps_a_late_save(spaces, monkeypatch):
    workspace, area = spaces
    piece = area / "piece"
    piece.mkdir(parents=True)
    (piece / "notes").write_bytes(b"earlier draft")
    age(piece, 70)
    old = area / ".piece.cleanup-old"
    new = area / ".piece.cleanup-new"
    rename = os.rename

    def interrupt(source, destination, *args, **kwargs):
        if source == piece and destination == old:
            (piece / "notes").write_bytes(b"saved after compression")
        if source == new and destination == piece:
            raise OSError("interrupted before publication")
        return rename(source, destination, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "rename", interrupt)
        assert run(workspace, area).failed
    assert (old / "notes").read_bytes() == b"saved after compression"

    assert run(workspace, area).failed
    assert not old.exists() and not new.exists()
    assert (piece / "notes").read_bytes() == b"saved after compression"


@pytest.mark.parametrize("published", [False, True])
def test_gzip_restart_preserves_an_edit_to_a_file_already_compared(spaces, monkeypatch, published):
    workspace, area = spaces
    old = area / ".piece.cleanup-old"
    old.mkdir(parents=True)
    packed = area / ("piece" if published else ".piece.cleanup-new")
    packed.mkdir()
    for name in ("first", "second"):
        (old / name).write_bytes(b"original")
        (packed / f"{name}.gz").write_bytes(gzip.compress(b"original"))
    opened = []
    gzip_open = gzip.open
    edit = b"late save while another file is checked"

    def open_with_save(path, *args, **kwargs):
        if path.parent == packed:
            if opened:
                (old / opened[0]).write_bytes(edit)
            opened.append(path.stem)
        return gzip_open(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(gzip, "open", open_with_save)
        report = run(workspace, area)

    assert len(opened) == 2
    assert (area / "piece" / opened[0]).read_bytes() == edit
    assert (area / "piece" / opened[1]).read_bytes() == b"original"
    assert report.failed and not old.exists()
    if published:
        recovery = area / "piece-gzip-recovery"
        for name in opened:
            assert gzip.decompress((recovery / f"{name}.gz").read_bytes()) == b"original"
    else:
        assert not packed.exists()


def test_gzip_keeps_a_late_save_during_the_final_stamp_scan(spaces, monkeypatch):
    workspace, area = spaces
    old, packed = area / ".piece.cleanup-old", area / "piece"
    old.mkdir(parents=True)
    packed.mkdir()
    for name in ("first", "second"):
        (old / name).write_bytes(b"original")
        (packed / f"{name}.gz").write_bytes(gzip.compress(b"original"))
    stamp = cleanup.Cleanup._file_stamp
    matches = cleanup.Cleanup._gzip_matches
    compared = []
    scanned = []

    def remember_match(run_, source, destination):
        result = matches(run_, source, destination)
        assert result
        compared.append(True)
        return result

    def stamp_with_save(path):
        if compared and path.parent == old:
            if scanned:
                scanned[0].write_bytes(b"saved during the final scan")
            scanned.append(path)
        return stamp(path)

    monkeypatch.setattr(cleanup.Cleanup, "_gzip_matches", remember_match)
    monkeypatch.setattr(cleanup.Cleanup, "_file_stamp", staticmethod(stamp_with_save))
    report = run(workspace, area)

    assert len(scanned) == 2 and not report.failed and not old.exists()
    [pending] = (area / cleanup.PENDING).iterdir()
    assert (pending / "original" / scanned[0].name).read_bytes() == b"saved during the final scan"
    assert gzip.decompress((packed / f"{scanned[0].name}.gz").read_bytes()) == b"original"
    run(workspace, area, days=120)
    original = area / cleanup.RECOVERY / "piece-gzip-original"
    assert (original / scanned[0].name).read_bytes() == b"saved during the final scan"


def test_unchanged_gzip_reclaims_the_original_after_open_handles_close(spaces):
    workspace, area = spaces
    piece = area / "piece"
    piece.mkdir(parents=True)
    payload = b"ordinary gzip input" * 100
    notes = piece / "notes"
    notes.write_bytes(payload)
    age(piece, 70)
    with notes.open("r+b"):
        staged = run(workspace, area)
        [pending] = (area / cleanup.PENDING).iterdir()
        assert staged.gzipped == ["piece"] and staged.freed == 0
        assert run(workspace, area).freed == 0 and pending.exists()

    report = run(workspace, area)

    assert report.freed == len(payload) and not pending.exists()
    assert gzip.decompress((piece / "notes.gz").read_bytes()) == payload
    assert not (area / cleanup.RECOVERY).exists()


def _legacy_reclaim_record(slot: Path) -> None:
    # The exact whole-tree digest written by ae66423f.
    root = slot / "original"
    digest = hashlib.sha256()
    for path in [root, *sorted(root.rglob("*"))]:
        relative = path.relative_to(root)
        info = path.lstat()
        stamp = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_nlink, info.st_ctime_ns)
        digest.update(repr((os.fsencode(relative), stamp if relative.parts else stamp[:3])).encode("ascii"))
    state = slot / "state.json"
    details = {"name": json.loads(state.read_text())["name"], "stamp": digest.hexdigest()}
    state.write_text(json.dumps(details))


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("edit_shared_file", [False, True])
def test_gzip_reconciles_pending_siblings_that_share_an_inode(spaces, edit_shared_file, legacy):
    workspace, area = spaces
    first, second = area / "first", area / "second"
    first.mkdir(parents=True)
    second.mkdir()
    data = b"shared data" * 20
    (first / "notes").write_bytes(data)
    os.link(first / "notes", second / "notes")
    age(area, 70)

    assert run(workspace, area).gzipped == ["first", "second"]
    if legacy:
        for slot in (area / cleanup.PENDING).iterdir():
            _legacy_reclaim_record(slot)
    replacement = data.upper()
    if edit_shared_file:
        original = next((area / cleanup.PENDING).iterdir()) / "original" / "notes"
        info = original.stat()
        original.write_bytes(replacement)
        os.utime(original, ns=(info.st_atime_ns, info.st_mtime_ns))

    report = run(workspace, area)

    assert not report.failed and not list((area / cleanup.PENDING).iterdir())
    if edit_shared_file:
        assert report.freed == 0
        for name in ("first", "second"):
            assert (area / cleanup.RECOVERY / f"{name}-gzip-original" / "notes").read_bytes() == replacement
    else:
        assert report.freed == len(data)
        assert not (area / cleanup.RECOVERY).exists()
    for piece in (first, second):
        assert gzip.decompress((piece / "notes.gz").read_bytes()) == data


@pytest.mark.parametrize("edit_before_retry", [False, True])
def test_partial_reclaim_retries_only_unchanged_remaining_files(spaces, monkeypatch, edit_before_retry):
    workspace, area = spaces
    piece = area / "piece"
    piece.mkdir(parents=True)
    (piece / "first").write_bytes(b"first file")
    (piece / "second").write_bytes(b"second file")
    age(piece, 70)
    assert run(workspace, area).gzipped == ["piece"]
    [slot] = (area / cleanup.PENDING).iterdir()
    remaining = slot / "original" / "second"
    unlink = Path.unlink

    def fail_second(path, *args, **kwargs):
        if path == remaining:
            raise OSError("interrupted after first unlink")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "unlink", fail_second)
        report = run(workspace, area)
    assert report.failed and report.freed == len(b"first file")
    assert not (remaining.parent / "first").exists()
    if edit_before_retry:
        remaining.write_bytes(b"newer surviving bytes")

    report = run(workspace, area)

    assert not report.failed and not slot.exists()
    if edit_before_retry:
        recovery = area / cleanup.RECOVERY / "piece-gzip-original" / "second"
        assert report.freed == 0 and recovery.read_bytes() == b"newer surviving bytes"
    else:
        assert report.freed == len(b"second file")
        assert not (area / cleanup.RECOVERY).exists()


def test_a_linked_loose_file_frees_only_its_last_link(spaces, tmp_path):
    workspace, area = spaces
    payload = b"\0external"
    outside = tmp_path / "external.bin"
    outside.write_bytes(payload)
    os.link(outside, workspace / "linked.bin")
    (workspace / "single.bin").write_bytes(b"\0single")

    report = run(workspace, area, days=40)

    assert report.freed == len(b"\0single")
    assert not (workspace / "linked.bin").exists()
    assert outside.read_bytes() == payload


@pytest.mark.parametrize("external_link", [False, True])
def test_dry_run_matches_loose_hardlink_reclamation(spaces, tmp_path, external_link):
    workspace, area = spaces
    data = b"\0linked file"
    (workspace / "first.bin").write_bytes(data)
    os.link(workspace / "first.bin", workspace / "second.bin")
    if external_link:
        os.link(workspace / "second.bin", tmp_path / "external.bin")

    preview = run(workspace, area, days=40, dry=True)
    assert (workspace / "first.bin").read_bytes() == (workspace / "second.bin").read_bytes() == data

    result = run(workspace, area, days=40)
    assert preview.freed == result.freed == (0 if external_link else len(data))


@pytest.mark.parametrize("restart", [False, True])
def test_gzip_symlinks_to_the_public_piece_keep_their_targets(spaces, restart):
    workspace, area = spaces
    piece = area / "piece"
    piece.mkdir(parents=True)
    (piece / "notes").write_bytes(b"original")
    (piece / "simple").symlink_to("notes")
    (piece / "alias").symlink_to("../piece/notes")
    (piece / "chain").symlink_to("alias")
    age(piece, 70)
    if restart:
        old = area / ".piece.cleanup-old"
        piece.rename(old)
        piece.mkdir()
        (piece / "notes.gz").write_bytes(gzip.compress(b"original"))
        for name in ("simple", "alias", "chain"):
            (piece / f"{name}.gz").symlink_to(os.readlink(old / name) + ".gz")

    report = run(workspace, area)

    assert not report.failed
    for name in ("simple", "alias", "chain"):
        link = piece / f"{name}.gz"
        assert link.is_symlink()
        assert gzip.decompress(link.read_bytes()) == b"original"


@pytest.mark.parametrize("external_link", [False, True])
@pytest.mark.parametrize("directory_first", [False, True])
def test_preview_and_actual_account_for_hardlinks_across_junk_and_loose_files(
    spaces, tmp_path, external_link, directory_first,
):
    workspace, area = spaces
    piece_name, loose_name = ("a-piece", "z-loose.bin") if directory_first else ("z-piece", "a-loose.bin")
    junk = workspace / piece_name / "cache"
    junk.mkdir(parents=True)
    data = b"\0" * 128
    (junk / "generated.bin").write_bytes(data)
    loose = workspace / loose_name
    os.link(junk / "generated.bin", loose)
    if external_link:
        os.link(loose, tmp_path / "outside.bin")

    preview = run(workspace, area, days=40, dry=True)
    result = run(workspace, area, days=40)

    assert preview.freed == result.freed == (0 if external_link else len(data))
    assert not loose.exists() and not junk.exists()


@pytest.mark.parametrize("restart", [False, True])
def test_gzip_resolves_directory_symlink_before_dot_dot(spaces, restart):
    workspace, area = spaces
    piece = area / "piece"
    nested = piece / "sub" / "piece"
    nested.mkdir(parents=True)
    (piece / "sub" / "deep").mkdir()
    (nested / "notes").write_bytes(b"actual target")
    (area / "bridge").symlink_to("piece/sub/deep", target_is_directory=True)
    target = "../bridge/../piece/notes"
    (piece / "link").symlink_to(target)
    assert (piece / "link").read_bytes() == b"actual target"
    age(piece, 70)
    if restart:
        piece.rename(area / ".piece.cleanup-old")
        nested.mkdir(parents=True)
        (piece / "sub" / "deep").mkdir()
        (nested / "notes.gz").write_bytes(gzip.compress(b"actual target"))
        (piece / "link.gz").symlink_to(target + ".gz")

    report = run(workspace, area)

    assert not report.failed
    assert os.readlink(piece / "link.gz") == target + ".gz"
    assert gzip.decompress((piece / "link.gz").read_bytes()) == b"actual target"


@pytest.mark.parametrize("position", ["external_bridge", "internal_bridge", "internal_alias"])
def test_gzip_links_still_reach_their_targets_after_the_swap(spaces, position):
    workspace, area = spaces
    piece = area / "piece"
    piece.mkdir(parents=True)
    outside = area.parent / "outside"
    (outside / "deep").mkdir(parents=True)
    outside_notes = outside / "notes"
    outside_notes.write_bytes(b"external target")
    if position == "external_bridge":
        (area / "bridge").symlink_to(outside / "deep", target_is_directory=True)
        raw_link = "../bridge/../notes"
    elif position == "internal_bridge":
        (piece / "sub" / "deep").mkdir(parents=True)
        (piece / "sub" / "notes").write_bytes(b"internal target")
        (piece / "bridge").symlink_to("sub/deep", target_is_directory=True)
        raw_link = "bridge/../notes"
    else:
        (piece / "alias").symlink_to("../../outside/notes")
        raw_link = "alias"
    link = piece / "link"
    link.symlink_to(raw_link)
    original = link.read_bytes()
    age(piece, 70)

    report = run(workspace, area)

    assert not report.failed
    compressed = piece / "link.gz"
    assert compressed.is_symlink()
    if position == "internal_bridge":
        assert gzip.decompress(compressed.read_bytes()) == original
    else:
        assert os.readlink(compressed) == ("alias.gz" if position == "internal_alias" else raw_link)
        assert compressed.read_bytes() == outside_notes.read_bytes() == original
        assert not outside_notes.with_suffix(".gz").exists()


@pytest.mark.parametrize("external", [False, True])
def test_gzip_link_through_renamed_directory_and_file_links(spaces, external):
    workspace, area = spaces
    piece = area / "piece"
    (piece / "sub" / "deep").mkdir(parents=True)
    notes = area.parent / "outside" if external else piece / "notes"
    notes.write_bytes(b"linked data")
    alias = piece / "sub" / "alias"
    alias.symlink_to(os.path.relpath(notes, alias.parent))
    (piece / "bridge").symlink_to("sub/deep")
    (piece / "link").symlink_to("bridge/../alias")
    age(piece, 70)

    assert not run(workspace, area).failed
    data = (piece / "link.gz").read_bytes()
    assert (data if external else gzip.decompress(data)) == b"linked data"


@pytest.mark.parametrize("restart", [False, True])
def test_tar_coverage_late_save_survives_reconciliation(spaces, monkeypatch, restart):
    workspace, area = spaces
    piece = area / "piece"
    piece.mkdir(parents=True)
    for name in ("first", "second"):
        (piece / name).write_bytes(b"original")
    archive_path = area / "piece.tar"
    if restart:
        with tarfile.open(archive_path, "w") as packed:
            packed.add(piece, arcname="piece")
    else:
        staged = cleanup.Cleanup(workspace, AGES, archive=area, now=NOW)
        staged._save_record("piece", {"gzipped": "2026-11-29"})
        age(piece, 100)
    read = tarfile.TarFile.extractfile
    compared = []

    def read_with_save(archive, member):
        if len(compared) == 1:
            (piece / compared[0]).write_bytes(b"late save during tar coverage")
        compared.append(Path(member.name).name)
        return read(archive, member)

    with monkeypatch.context() as fault:
        fault.setattr(tarfile.TarFile, "extractfile", read_with_save)
        report = run(workspace, area)

    assert len(compared) == 2 and not report.failed and not piece.exists()
    assert run(workspace, area).freed == 0
    recovery = area / cleanup.RECOVERY / "piece-tar-original"
    assert (recovery / compared[0]).read_bytes() == b"late save during tar coverage"
    with tarfile.open(archive_path) as packed:
        assert packed.extractfile(f"piece/{compared[0]}").read() == b"original"


def test_an_interrupted_gzip_build_is_undone(spaces):
    workspace, area = spaces
    (area / "piece").mkdir(parents=True)
    (area / "piece" / "a.txt").write_text("a\n")
    (area / ".piece.cleanup-new").mkdir()

    run(workspace, area)

    assert (area / "piece" / "a.txt").read_text() == "a\n"
    assert not (area / ".piece.cleanup-new").exists()


def test_an_interrupted_tar_is_finished_or_undone(spaces):
    workspace, area = spaces
    (area / "done").mkdir(parents=True)
    (area / "done" / "a.txt.gz").write_bytes(b"x")
    with tarfile.open(area / "done.tar", "w") as archive:
        archive.add(area / "done", arcname="done")
    (area / "half").mkdir()
    (area / ".half.tar.tmp").write_bytes(b"partial")

    run(workspace, area)

    assert (area / "done.tar").is_file() and not (area / "done").exists()
    assert (area / "half").is_dir() and not (area / ".half.tar.tmp").exists()


def test_directories_named_like_tarballs_are_preserved(spaces):
    workspace, area = spaces
    for name in ("study", "study.tar"):
        piece = workspace / name
        piece.mkdir()
        (piece / "notes").write_text(name)

    run(workspace, area, days=40)
    run(workspace, area, days=45)

    assert {path.name for path in cleanup.Cleanup(workspace, AGES, archive=area).undescribed()} == {
        "study", "study.tar",
    }
    for name in ("study", "study.tar"):
        assert (area / name / "notes").read_text() == name
    run(workspace, area, days=100)
    run(workspace, area, days=100)
    for name in ("study", "study.tar"):
        with tarfile.open(area / f"{name}.tar") as packed:
            assert gzip.decompress(packed.extractfile(f"{name}/notes.gz").read()) == name.encode()


@pytest.mark.parametrize("valid_tar", [False, True])
def test_a_tar_without_the_current_bytes_does_not_remove_the_directory(spaces, valid_tar):
    workspace, area = spaces
    piece = area / "study"
    piece.mkdir(parents=True)
    notes = piece / "notes"
    notes.write_text("old")
    path = area / "study.tar"
    if valid_tar:
        with tarfile.open(path, "w") as packed:
            packed.add(piece, arcname="study")
    else:
        path.write_bytes(b"interrupted")
    notes.write_text("new")

    run(workspace, area)

    assert notes.read_text() == "new"
    assert path.is_file()


def test_recovery_keeps_a_directory_beside_a_cyclic_tar(spaces):
    workspace, area = spaces
    piece = area / "study"
    piece.mkdir(parents=True)
    notes = piece / "notes"
    notes.write_text("original")
    with tarfile.open(area / "study.tar", "w") as packed:
        packed.add(piece, arcname="study", recursive=False)
        other = tarfile.TarInfo("study/alias")
        other.type, other.linkname = tarfile.SYMTYPE, "notes"
        packed.addfile(other)
        link = packed.gettarinfo(notes, arcname="study/notes")
        link.type, link.linkname, link.size = tarfile.LNKTYPE, "study/alias", 0
        packed.addfile(link)

    report = run(workspace, area)

    assert not report.failed
    assert notes.read_text() == "original"


def test_archive_index_reports_unreadable_subdirectories(spaces, monkeypatch):
    workspace, area = spaces
    unreadable = area / "unreadable"
    readable = area / "readable"
    unreadable.mkdir(parents=True)
    readable.mkdir()
    (readable / "notes").write_text("visible")
    walk = os.walk

    def fail_one_directory(path, *args, onerror=None, **kwargs):
        if path == unreadable:
            if onerror:
                onerror(PermissionError("denied"))
            return
        yield from walk(path, *args, onerror=onerror, **kwargs)

    monkeypatch.setattr(os, "walk", fail_one_directory)
    report = run(workspace, area)

    assert [path for path, _ in report.failed] == [unreadable]
    assert "readable/notes" in (area / cleanup.INDEX).read_text()


def test_nothing_outside_the_workspace_and_archive_is_touched(spaces, tmp_path):
    workspace, area = spaces
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "weights.bin").write_bytes(b"\0" * 64)
    piece = workspace / "linked"
    piece.mkdir()
    (piece / "weights.bin").symlink_to(outside / "weights.bin")
    (piece / "notes.md").write_text("n\n")

    run(workspace, area, days=40)

    assert (outside / "weights.bin").read_bytes() == b"\0" * 64
    with pytest.raises(PermissionError):
        cleanup.Cleanup(workspace, AGES, archive=area)._inside(outside / "weights.bin")


def _git(*args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@x", *args],
                          check=True, capture_output=True, text=True).stdout


def _worktree_piece(tmp_path: Path, workspace: Path, *, work: bool) -> tuple[Path, Path]:
    owner = tmp_path / "owner"
    _git("init", "-q", str(owner))
    (owner / "main.c").write_text("int main(void) { return 0; }\n")
    _git("-C", str(owner), "add", "main.c")
    _git("-C", str(owner), "commit", "-q", "-m", "base")
    piece = workspace / "sd-bench"
    piece.mkdir(exist_ok=True)
    checkout = piece / "sd"
    _git("-C", str(owner), "worktree", "add", "-q", str(checkout), "-b", "agent")
    (checkout / "build").mkdir()
    (checkout / "build" / "CMakeCache.txt").write_text("CMAKE_BUILD_TYPE:STRING=Release\n")
    (checkout / "build" / "main.o").write_bytes(elf(1))
    if work:
        (checkout / "main.c").write_text("int main(void) { return 1; }\n")
        _git("-C", str(checkout), "commit", "-q", "-am", "agent change")
        (checkout / "tune.h").write_text("#define TILE 64\n")
    (piece / "results.csv").write_text("it/s\n3.2\n")
    return owner, checkout


def test_worktree_retirement_holds_the_chat_closed_until_the_piece_moves(tmp_path, monkeypatch):
    session = session_store.named(session_store.project_folder(tmp_path / "project"), "sd-bench")
    piece = session_store.work_dir("agent", session)
    workspace = piece.parent
    area = cleanup.archive_area(workspace)
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)

    with session_catalog.acquire_session(session):
        report = run(workspace, area, days=40)
        assert not report.retired and not report.patches
        assert checkout.is_dir() and (checkout / "build" / "main.o").is_file()
        assert (checkout / "tune.h").read_text() == "#define TILE 64\n"
        assert not (area / piece.name).exists()

    # A released chat's pointer can already have been rotated.
    archive.archive_file(session.parent / paths.WORKSPACE_FILE, "gz")
    move = cleanup.Cleanup._move
    retirement = cleanup.Cleanup._retire_worktree
    checked = []

    def assert_held():
        with pytest.raises(oslock.Busy):
            with oslock.held(session.parent, oslock.SHARED, wait=False):
                pass

    def retire_while_held(cleaner, original_piece, original_checkout, stamp):
        assert_held()
        checked.append("retire")
        return retirement(cleaner, original_piece, original_checkout, stamp)

    def move_while_held(cleaner, source, destination, reason):
        if source == piece:
            assert_held()
            checked.append("archive")
        return move(cleaner, source, destination, reason)

    monkeypatch.setattr(cleanup.Cleanup, "_retire_worktree", retire_while_held)
    monkeypatch.setattr(cleanup.Cleanup, "_move", move_while_held)
    report = run(workspace, area, days=40)

    assert not report.failed and report.retired == [str(checkout)]
    assert checked == ["retire", "archive"]
    assert str(checkout) not in _git("-C", str(owner), "worktree", "list")
    assert (area / piece.name / "sd-worktree.patch").is_file()
    with oslock.held(session.parent, oslock.SHARED, wait=False):
        pass


def test_a_worktree_with_work_its_repository_lacks_is_patched_then_retired(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)

    report = run(workspace, area, days=40)

    patch = area / "sd-bench" / "sd-worktree.patch"
    text = patch.read_text()
    assert "agent change" in text and "return 1" in text and "TILE 64" in text
    assert (area / "sd-bench" / cleanup.BUILD_KEPT / "sd" / "build" / "CMakeCache.txt").is_file()
    assert (area / "sd-bench" / "results.csv").is_file()
    assert str(checkout) not in _git("-C", str(owner), "worktree", "list")
    assert not (owner / ".git" / "worktrees" / "sd").exists()
    assert "agent" in _git("-C", str(owner), "branch", "--list", "agent")
    assert report.retired == [str(checkout)]


def test_a_recovery_patch_reconstructs_the_worktree_and_staged_bytes(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)
    binary = checkout / "tracked.bin"
    binary.write_bytes(b"committed\0bytes")
    _git("-C", str(checkout), "add", binary.name)
    _git("-C", str(checkout), "commit", "-qm", "add a binary")
    binary.write_bytes(b"staged\0bytes")
    _git("-C", str(checkout), "add", binary.name)
    binary.write_bytes(b"worktree\0bytes")
    (checkout / "main.c").write_bytes(b"int main(void) { return 2; }\r\n")
    (checkout / ".gitignore").write_text("*.bin\n")
    (checkout / "new binary.bin").write_bytes(bytes(range(256)))
    (checkout / "empty").touch()
    (checkout / "link").symlink_to("new binary.bin")
    (checkout / "script").write_text("#!/bin/sh\necho hello  \n")
    (checkout / "script").chmod(0o755)
    expected = {name: (checkout / name).read_bytes()
                for name in ("tracked.bin", "main.c", "tune.h", "new binary.bin", "empty", ".gitignore", "script")}

    report = run(workspace, area, days=40)

    assert not report.failed
    assert not checkout.exists()
    recovery = tmp_path / "recovery"
    _git("clone", "-q", str(owner), str(recovery))
    _git("-C", str(recovery), "config", "apply.whitespace", "fix")
    patch = area / "sd-bench" / "sd-worktree.patch"
    _git("-C", str(recovery), "apply", "--allow-empty", "--whitespace=nowarn", str(patch))
    assert {name: (recovery / name).read_bytes() for name in expected} == expected
    assert os.readlink(recovery / "link") == "new binary.bin"
    assert (recovery / "script").stat().st_mode & 0o111

    _git("-C", str(recovery), "checkout", "-q", "--force", "origin/agent")
    _git("-C", str(recovery), "apply", "--cached", "--whitespace=nowarn", str(patch.with_name("sd-worktree-staged.patch")))
    assert subprocess.check_output(["git", "-C", str(recovery), "show", ":tracked.bin"]) == b"staged\0bytes"


def test_recovery_patch_restores_utf16_with_git_apply(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    (checkout / ".gitattributes").write_text("*.utf16 working-tree-encoding=UTF-16LE\n")
    encoded = checkout / "tracked.utf16"
    encoded.write_bytes("old € text\n".encode("utf-16le"))
    (checkout / "no-nul.utf16").write_bytes("世界".encode("utf-16le"))
    _git("-C", str(checkout), "add", ".gitattributes", encoded.name, "no-nul.utf16")
    _git("-C", str(checkout), "commit", "-qm", "Add encoded file")
    _git("-C", str(owner), "merge", "--ff-only", "agent")
    expected = {
        encoded.name: "new € text\n".encode("utf-16le"),
        "new.utf16": "untracked Æ text\n".encode("utf-16le"),
        "no-nul.utf16": "地球".encode("utf-16le"),
    }
    for name, data in expected.items():
        (checkout / name).write_bytes(data)

    report = run(workspace, area, days=40)

    assert not report.failed
    assert not checkout.exists()
    recovery = tmp_path / "recovery"
    _git("clone", "-q", str(owner), str(recovery))
    patch = area / "sd-bench" / "sd-worktree.patch"
    _git("-C", str(recovery), "apply", "--allow-empty", "--whitespace=nowarn", str(patch))
    assert {name: (recovery / name).read_bytes() for name in expected} == expected


def test_worktree_recovery_ignores_inherited_git_repository_locations(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)
    decoy = tmp_path / "decoy"
    _git("clone", "-q", str(owner), str(decoy))
    (checkout / "main.c").write_text("staged in linked checkout\n")
    _git("-C", str(checkout), "add", "main.c")
    (checkout / "main.c").write_text("working version\n")

    with monkeypatch.context() as inherited:
        inherited.setenv("GIT_DIR", str(decoy / ".git"))
        inherited.setenv("GIT_WORK_TREE", str(decoy))
        inherited.setenv("GIT_INDEX_FILE", str(decoy / ".git" / "index"))
        inherited.setenv("GIT_OBJECT_DIRECTORY", str(decoy / ".git" / "objects"))
        inherited.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(decoy / ".git" / "objects"))
        inherited.setenv("GIT_PREFIX", "decoy/")
        report = run(workspace, area, days=40)

    assert not report.failed and not checkout.exists()
    patch = area / "sd-bench" / "sd-worktree-staged.patch"
    base = patch.read_text().splitlines()[0].split()[1]
    _git("-C", str(decoy), "checkout", "-q", "--detach", base)
    _git("-C", str(decoy), "apply", "--cached", "--whitespace=nowarn", str(patch))
    assert _git("-C", str(decoy), "show", ":main.c") == "staged in linked checkout\n"


def test_a_tracked_save_during_the_build_copy_is_recoverable(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    edit = b"int main(void) { return 42; }\n"
    copy = shutil.copy2

    def copy_with_save(source, target, *args, **kwargs):
        result = copy(source, target, *args, **kwargs)
        if source == checkout / "build" / "CMakeCache.txt":
            (checkout / "main.c").write_bytes(edit)
        return result

    monkeypatch.setattr(shutil, "copy2", copy_with_save)
    report = run(workspace, area, days=40)

    assert not report.failed and not checkout.exists()
    recovery = tmp_path / "recovery"
    _git("clone", "-q", str(owner), str(recovery))
    patch = area / "sd-bench" / "sd-worktree.patch"
    _git("-C", str(recovery), "apply", "--allow-empty", "--whitespace=nowarn", str(patch))
    assert (recovery / "main.c").read_bytes() == edit


def test_retry_after_a_locked_worktree_keeps_both_recovery_versions(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)
    _git("-C", str(owner), "worktree", "lock", str(checkout))
    report = run(workspace, area, days=40)
    assert report.failed and checkout.is_dir()
    assert (checkout / "build" / "CMakeCache.txt").is_file()
    first = Path(report.patches[0])
    original_patch = first.read_bytes()
    (checkout / "tune.h").write_text("#define TILE 128\n")
    _git("-C", str(owner), "worktree", "unlock", str(checkout))

    retry = run(workspace, area, days=41)

    assert not retry.failed and not checkout.exists()
    archive = area / "sd-bench"
    assert (archive / first.name).read_bytes() == original_patch
    second = Path(retry.patches[0])
    assert second.name != first.name
    for name, expected in ((first.name, 64), (second.name, 128)):
        recovery = tmp_path / name
        _git("clone", "-q", str(owner), str(recovery))
        _git("-C", str(recovery), "apply", "--allow-empty", "--whitespace=nowarn", str(archive / name))
        assert (recovery / "tune.h").read_text() == f"#define TILE {expected}\n"


def test_a_directory_that_replaces_a_tracked_junk_name_is_recoverable(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    cache = checkout / "cache"
    cache.write_text("tracked")
    _git("-C", str(checkout), "add", "cache")
    _git("-C", str(checkout), "commit", "-qm", "Track cache file")
    _git("-C", str(owner), "merge", "--ff-only", "agent")
    cache.unlink()
    cache.mkdir()
    (cache / "notes").write_text("replacement directory")

    report = run(workspace, area, days=40)

    assert not report.failed and not checkout.exists()
    recovery = tmp_path / "recovery"
    _git("clone", "-q", str(owner), str(recovery))
    patch = area / "sd-bench" / "sd-worktree.patch"
    _git("-C", str(recovery), "apply", "--allow-empty", "--whitespace=nowarn", str(patch))
    assert (recovery / "cache" / "notes").read_text() == "replacement directory"


@pytest.mark.parametrize("split_index", [False, True])
def test_a_staged_patch_keeps_an_empty_file_and_excludes_intent_to_add(spaces, tmp_path, split_index):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    (checkout / "intent").write_text("unstaged")
    (checkout / "empty").touch()
    _git("-C", str(checkout), "add", "-N", "intent")
    _git("-C", str(checkout), "add", "empty")
    if split_index:
        _git("-C", str(checkout), "update-index", "--split-index")

    report = run(workspace, area, days=40)

    assert not report.failed and not checkout.exists()
    patch, staged = sorted((area / "sd-bench").glob("*.patch"), key=lambda path: len(path.name))
    recovery = tmp_path / "recovery"
    _git("clone", "-q", str(owner), str(recovery))
    _git("-C", str(recovery), "apply", "--cached", "--whitespace=nowarn", str(staged))
    assert _git("-C", str(recovery), "diff", "--cached", "--name-only").splitlines() == ["empty"]
    _git("-C", str(recovery), "apply", "--allow-empty", "--whitespace=nowarn", str(patch))
    assert (recovery / "intent").read_text() == "unstaged"


def test_sparse_checkout_with_omitted_tracked_files_stays_live(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    for directory in ("visible", "omitted"):
        (checkout / directory).mkdir()
        (checkout / directory / "notes").write_text(directory)
    _git("-C", str(checkout), "add", "visible", "omitted")
    _git("-C", str(checkout), "commit", "-qm", "Add directories")
    _git("-C", str(owner), "merge", "--ff-only", "agent")
    _git("-C", str(checkout), "sparse-checkout", "set", "visible")
    assert not (checkout / "omitted" / "notes").exists()
    edit = checkout / "visible" / "notes"
    edit.write_text("new")
    report = run(workspace, area, days=40)
    assert not report.retired and not report.patches
    assert edit.read_text() == "new"
    _git("-C", str(checkout), "sparse-checkout", "disable")
    assert (checkout / "omitted" / "notes").read_text() == "omitted"


def test_a_save_after_patch_publication_prevents_retirement(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    _, checkout = _worktree_piece(tmp_path, workspace, work=True)
    save = cleanup.Cleanup._save_record
    applied = []

    def save_and_edit(run_, piece, record):
        save(run_, piece, record)
        if record["patches"] and not applied:
            applied.append(True)
            (checkout / "main.c").write_text("edited during verification")

    monkeypatch.setattr(cleanup.Cleanup, "_save_record", save_and_edit)
    report = run(workspace, area, days=40)
    assert applied and report.failed and not report.retired
    assert (checkout / "main.c").read_text() == "edited during verification"
    assert len(report.patches) == 1 and Path(report.patches[0]).is_file()


def test_a_save_at_git_retirement_preserves_the_original_worktree(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    (checkout / "main.c").write_text("before\n")
    git = cleanup.Cleanup._git_checked
    claims = []

    def git_with_save(run_, cwd, *args, **kwargs):
        if args[:3] == ("worktree", "remove", "--force"):
            claims.append(not checkout.exists() and not Path(args[3]).exists())
            (cwd / "main.c").write_text("late edit\n")
            (cwd / "added-at-retirement").write_bytes(b"\0binary")
        return git(run_, cwd, *args, **kwargs)

    monkeypatch.setattr(cleanup.Cleanup, "_git_checked", git_with_save)
    report = run(workspace, area, days=40)

    assert not report.failed
    assert not checkout.exists() and str(checkout) not in _git("-C", str(owner), "worktree", "list")
    assert run(workspace, area, days=41).freed == 0
    saved = area / cleanup.RECOVERY / "sd-bench-sd-worktree-recovery"
    assert (saved / "main.c").read_text() == "late edit\n"
    assert (saved / "added-at-retirement").read_bytes() == b"\0binary"
    assert claims == [True]
    patch = area / "sd-bench" / "sd-worktree.patch"
    recovery = tmp_path / "recovery"
    _git("clone", "-q", str(owner), str(recovery))
    _git("-C", str(recovery), "apply", "--whitespace=nowarn", str(patch))
    assert (recovery / "main.c").read_text() == "before\n"


def test_a_kept_build_save_at_git_retirement_is_recoverable(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)
    source = checkout / "build" / "notes.txt"
    source.write_text("old note\n")
    tracked = checkout / "main.c"
    tracked.write_text("staged version\n")
    _git("-C", str(checkout), "add", "main.c")
    tracked.write_text("working version\n")
    git = cleanup.Cleanup._git_checked

    def git_with_save(run_, cwd, *args, **kwargs):
        if args[:3] == ("worktree", "remove", "--force"):
            (cwd / "build" / "notes.txt").write_text("late build note\n")
            (cwd / "build" / "new.txt").write_text("new build note\n")
        return git(run_, cwd, *args, **kwargs)

    monkeypatch.setattr(cleanup.Cleanup, "_git_checked", git_with_save)
    report = run(workspace, area, days=40)

    assert not report.failed and report.retired == [str(checkout)]
    piece = area / "sd-bench"
    assert (piece / "build-kept" / "sd" / "build" / "notes.txt").read_text() == "old note\n"
    assert run(workspace, area, days=41).freed == 0
    recovery = area / cleanup.RECOVERY / "sd-bench-sd-worktree-recovery"
    assert (recovery / "build" / "notes.txt").read_text() == "late build note\n"
    assert (recovery / "build" / "new.txt").read_text() == "new build note\n"
    for patch_name, cached, expected in (("sd-worktree.patch", False, "working version\n"),
                                          ("sd-worktree-staged.patch", True, "staged version\n")):
        patch = piece / patch_name
        base = patch.read_text().splitlines()[0].split()[1]
        restored = tmp_path / patch_name
        _git("clone", "-q", str(owner), str(restored))
        _git("-C", str(restored), "checkout", "-q", "--detach", base)
        _git("-C", str(restored), "apply", "--whitespace=nowarn", "--cached" if cached else "--allow-empty", str(patch))
        contents = _git("-C", str(restored), "show", ":main.c") if cached else (restored / "main.c").read_text()
        assert contents == expected


@pytest.mark.parametrize("across_devices", [False, True])
def test_worktree_recovery_keeps_a_build_save_after_the_handoff(spaces, tmp_path, monkeypatch, across_devices):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    (checkout / "build" / "notes.txt").write_bytes(b"old note")
    rename = os.rename
    captured = checkout.parent / f".{checkout.name}.cleanup-worktree" / "contents"
    held_files = []

    def rename_with_save(source, destination, *args, **kwargs):
        if source == captured and destination.parent.parent.name == cleanup.PENDING:
            if destination.is_relative_to(area) and across_devices:
                raise OSError(errno.EXDEV, "archive is on another device")
            with (source / "build" / "notes.txt").open("r+b") as notes:
                moved = rename(source, destination, *args, **kwargs)
                notes.write(b"saved after the original directory moved")
                held_files.append(destination)
                return moved
        return rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "rename", rename_with_save)
    report = run(workspace, area, days=40)

    assert not report.failed and report.retired == [str(checkout)]
    assert str(checkout) not in _git("-C", str(owner), "worktree", "list")
    [staged] = held_files
    root = workspace if across_devices else area
    assert staged.is_relative_to(root / cleanup.PENDING)
    assert (staged / "build" / "notes.txt").read_bytes() == b"saved after the original directory moved"
    assert (area / "sd-bench" / "build-kept" / "sd" / "build" / "notes.txt").read_bytes() == b"old note"
    assert str(root / cleanup.PENDING) in (area / cleanup.INDEX).read_text()
    run(workspace, area, days=120)
    original = root / cleanup.RECOVERY / "sd-bench-sd-worktree-recovery"
    assert not staged.exists()
    assert (original / "build" / "notes.txt").read_bytes() == b"saved after the original directory moved"


def test_unchanged_worktree_reclaims_the_original_and_build_data(spaces, tmp_path):
    workspace, area = spaces
    _, checkout = _worktree_piece(tmp_path, workspace, work=True)
    generated = checkout / "build" / "generated.bin"
    generated.write_bytes(b"\0" * 1024)
    os.link(generated, generated.with_name("duplicate.bin"))
    external = tmp_path / "external.bin"
    external.write_bytes(b"\0" * 256)
    os.link(external, generated.with_name("shared.bin"))
    amount = cleanup.size(checkout) - generated.stat().st_size - external.stat().st_size

    staged = run(workspace, area, days=40)

    assert staged.retired == [str(checkout)] and staged.freed == 0
    [pending] = (area / cleanup.PENDING).iterdir()
    assert (pending / "original" / "build" / "generated.bin").is_file()

    assert run(workspace, area, days=41).freed == amount
    assert not pending.exists()
    assert not (area / cleanup.RECOVERY).exists()
    assert external.read_bytes() == b"\0" * 256
    assert (area / "sd-bench" / "sd-worktree.patch").is_file()
    assert (area / "sd-bench" / "build-kept" / "sd" / "build" / "CMakeCache.txt").is_file()


def test_retry_archives_piece_after_worktree_handoff_left_an_empty_stage(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)
    piece = checkout.parent
    stage = piece / f".{checkout.name}.cleanup-worktree"
    ages = cleanup.Ages(archive=1, gzip=60 * DAY, tar=90 * DAY)
    time.sleep(1.05)

    def cleanup_now():
        return cleanup.Cleanup(workspace, ages, archive=area, log=area.parent / "cleanup.log").run()
    rmdir = Path.rmdir

    def interrupted(path, *args, **kwargs):
        if path == stage:
            raise OSError("interrupted after handing off the original")
        return rmdir(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "rmdir", interrupted)
        report = cleanup_now()
    assert report.failed and stage.is_dir() and not list(stage.iterdir())
    assert str(checkout) not in _git("-C", str(owner), "worktree", "list")
    assert list((area / cleanup.PENDING).iterdir())

    unrelated = workspace / "recent"
    unrelated.mkdir()
    (unrelated / "notes").write_text("still live")
    assert cleanup.newest(piece, arrived=True) > time.time() - ages.archive

    report = cleanup_now()

    assert not report.failed and report.archived == ["sd-bench"] and not stage.exists()
    assert not list((area / cleanup.PENDING).iterdir())
    assert (area / "sd-bench" / "sd-worktree.patch").is_file()
    assert (unrelated / "notes").read_text() == "still live"


def test_retry_after_partial_patch_publication_keeps_the_earlier_patch(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)
    source = checkout / "main.c"
    source.write_text("staged version\n")
    _git("-C", str(checkout), "add", "main.c")
    source.write_text("first version\n")
    link = os.link

    def fail_staged(source, destination, *args, **kwargs):
        if destination.name.endswith("-staged.patch"):
            raise OSError("out of space")
        return link(source, destination, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "link", fail_staged)
        report = run(workspace, area, days=40)
    assert report.failed and checkout.exists()
    earlier = (checkout.parent / "sd-worktree.patch").read_bytes()
    source.write_text("second version\n")
    report = run(workspace, area, days=41)
    assert not report.failed and not checkout.exists()
    archived = area / "sd-bench"
    assert (archived / "sd-worktree.patch").read_bytes() == earlier
    recovery = tmp_path / "recovery"
    _git("clone", "-q", str(owner), str(recovery))
    _git("-C", str(recovery), "apply", "--cached", "--whitespace=nowarn", str(archived / "sd-worktree-2-staged.patch"))
    assert _git("-C", str(recovery), "show", ":main.c") == "staged version\n"
    _git("-C", str(recovery), "apply", "--allow-empty", "--whitespace=nowarn", str(archived / "sd-worktree-2.patch"))
    assert (recovery / "main.c").read_text() == "second version\n"


def test_failed_patch_generation_leaves_the_worktree_in_place(spaces, tmp_path, monkeypatch):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)
    original_git = cleanup.Cleanup._git

    def failing_git(directory, *args, **kwargs):
        if args[0] == "diff":
            return subprocess.CompletedProcess(args, 128, b"", b"cannot read object")
        return original_git(directory, *args, **kwargs)

    monkeypatch.setattr(cleanup.Cleanup, "_git", staticmethod(failing_git))
    before = snapshot(checkout)
    report = run(workspace, area, days=40)

    assert report.failed and not report.retired
    assert snapshot(checkout) == before
    assert str(checkout) in _git("-C", str(owner), "worktree", "list")
    assert not list(checkout.parent.rglob("*.patch"))


def test_a_detached_worktree_with_unreferenced_commits_stays_live(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=True)
    _git("-C", str(checkout), "checkout", "-q", "--detach")
    _git("-C", str(owner), "branch", "-D", "agent")
    head = _git("-C", str(checkout), "rev-parse", "HEAD")

    report = run(workspace, area, days=40)

    assert not report.retired
    assert _git("-C", str(checkout), "rev-parse", "HEAD") == head


def test_a_worktree_its_repository_already_has_is_retired_without_a_patch(spaces, tmp_path):
    workspace, area = spaces
    owner, checkout = _worktree_piece(tmp_path, workspace, work=False)

    report = run(workspace, area, days=40)

    assert not report.patches and not (area / "sd-bench" / "sd-worktree.patch").exists()
    assert str(checkout) not in _git("-C", str(owner), "worktree", "list")


def test_a_clone_the_rules_cannot_compare_keeps_its_piece_live(spaces, tmp_path):
    workspace, area = spaces
    piece = workspace / "research"
    _git("init", "-q", str(piece / "llama.cpp"))
    (piece / "findings.md").write_text("q8 wins\n")

    report = run(workspace, area, days=40)

    assert (piece / "findings.md").is_file() and (piece / "llama.cpp" / ".git").is_dir()
    assert report.checkouts == [piece]


def test_text_or_binary_is_decided_by_content(tmp_path):
    text, wide, binary = tmp_path / "results", tmp_path / "bench.txt", tmp_path / "data.log"
    text.write_text("tok/s 41.2\n")
    wide.write_text("tok/s 41.2\n", encoding="utf-16")
    binary.write_bytes(b"abc\0def")

    assert cleanup.is_text(text) and cleanup.is_text(wide) and not cleanup.is_text(binary)


def test_an_in_tree_build_keeps_its_source(spaces):
    workspace, area = spaces
    tree = workspace / "proj" / "argsort"
    (tree / "CMakeFiles").mkdir(parents=True)
    (tree / "CMakeLists.txt").write_text("project(argsort)\n")
    (tree / "CMakeCache.txt").write_text("X:STRING=1\n")
    (tree / "argsort.cpp").write_text("int main() {}\n")
    (tree / "argsort.o").write_bytes(elf(1))

    run(workspace, area, days=40)

    archived = area / "proj" / "argsort"
    assert (archived / "argsort.cpp").is_file() and (archived / "CMakeLists.txt").is_file()
    assert not (archived / "argsort.o").exists()


def test_workspaces_expand_a_directory_of_harnesses(tmp_path):
    (tmp_path / "agents" / "claude").mkdir(parents=True)
    (tmp_path / "agents" / "codex").mkdir()

    found = cleanup.workspaces([str(tmp_path / "agents" / "*"), str(tmp_path / "work")])

    assert found == [tmp_path / "agents" / "claude", tmp_path / "agents" / "codex", tmp_path / "work"]


def test_an_agents_work_directory_archives_under_the_archives_home():
    from js import paths

    assert cleanup.archive_area(paths.work_dir() / "defaultagent") == paths.archive_root() / "home" / "defaultagent"
    assert cleanup.archive_area(Path("/srv/agents")).parent == paths.archive_root()
