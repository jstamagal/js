"""What keeps the owner's data from being lost or orphaned: the kernel locks
that guard a chat, the undo copies, the images and results a chat names,
`/wipe`, workspaces, names, old-layout homes, ACP resumes and `js cleanup`."""

from __future__ import annotations

import gzip
import json
import os
import select
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import (
    acp_agent,
    archive,
    cleanup,
    cleanup_cli,
    cli,
    command_line,
    config,
    init_home,
    media,
    memory,
    oslock,
    paths,
    repl,
    repl_session_commands,
    rotate,
    rotate_cli,
    session_catalog,
    session_index,
    session_picker,
    session_store,
)
from js.toolkit import ToolContext, fs, undo


def _chat(name: str = "-p", kind: str = "repl") -> Path:
    return session_store.claim(paths.sessions_root() / name, kind)


def _child(code: str) -> subprocess.Popen:
    """A python process running ``code`` with this test's home; it prints
    `ready` once it holds what it takes."""
    child = subprocess.Popen([sys.executable, "-c", textwrap.dedent(code)], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "JS_HOME": str(paths.home())})
    assert child.stdout.readline().strip() == "ready"
    return child


def _files(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file() and not path.is_symlink()}


# --- locks and liveness ---------------------------------------------------------


def test_deleting_the_cache_does_not_make_a_live_chat_look_idle(tmp_path):
    chat = _chat()
    lease = session_catalog.acquire_session(chat)
    try:
        shutil.rmtree(paths.cache_root(), ignore_errors=True)
        assert session_catalog.session_in_flight(chat) is True
    finally:
        lease.release()
    assert session_catalog.session_in_flight(chat) is False
    assert not [path for path in paths.home().rglob("*") if path.name.endswith(".lock")]


def test_a_second_process_waits_for_the_journal_even_with_the_cache_gone(tmp_path):
    chat = _chat()
    child = _child(f"""
        import time
        from pathlib import Path
        from js import session_store
        with session_store.journal(Path({str(chat)!r})):
            print("ready", flush=True)
            time.sleep(1.0)
    """)
    shutil.rmtree(paths.cache_root(), ignore_errors=True)
    started = time.monotonic()
    session_store.append(chat, {"kind": "mark", "marker": "after"})
    assert time.monotonic() - started > 0.5
    child.wait()


def test_a_rotation_skips_a_chat_another_process_is_in(tmp_path):
    chat = _chat()
    session_store.append(chat, {"kind": "mark", "marker": "x"})
    child = _child(f"""
        import time
        from pathlib import Path
        from js import session_catalog
        lease = session_catalog.acquire_session(Path({str(chat)!r}))
        print("ready", flush=True)
        time.sleep(1.5)
    """)
    tally = rotate.Tally()
    assert not rotate._rotate_session(chat, "xz", tally, set())
    assert chat.is_file() and not archive.is_archived(chat)
    child.wait()


def test_a_chat_opened_during_a_rotation_waits_for_it(tmp_path):
    chat = _chat()
    session_store.append(chat, {"kind": "mark", "marker": "x"})
    with oslock.hold_chat(chat.parent, oslock.EXCLUSIVE):
        archive.archive_file(chat, "xz")
        child = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
            from pathlib import Path
            from js import session_store
            print(session_store.restore_rotated(Path({str(chat)!r})), flush=True)
        """)], stdout=subprocess.PIPE, text=True, env={**os.environ, "JS_HOME": str(paths.home())})
        time.sleep(0.5)
        assert child.poll() is None
    assert child.communicate()[0].strip() == "True"
    assert chat.is_file()


def test_a_log_a_writer_holds_is_not_rotated(tmp_path):
    log = paths.logs_root() / "agent" / "agent-1.log"
    with archive.open_log(log) as stream:
        stream.write("line\n")
        stream.flush()
        tally = rotate.Tally()
        rotate._rotate_log(log, "xz", tally)
        assert log.is_file() and not archive.archives_of(log)
        assert tally.skipped


def test_two_stores_on_one_chat_never_share_an_id_or_a_copy(tmp_path):
    chat = _chat()
    target = paths.user_home() / "f.py"
    first, second = undo.UndoStore(), undo.UndoStore()
    first.attach(chat.parent)
    second.attach(chat.parent)
    first.record(target, b"one")
    second.record(target, b"two")
    lines = [json.loads(line) for line in (chat.parent / paths.UNDO_INDEX).read_text().splitlines()]
    assert len({line["id"] for line in lines}) == 2
    assert sorted((chat.parent / line["copy"]).read_bytes() for line in lines) == [b"one", b"two"]


def test_init_backup_refuses_while_a_chat_is_held(tmp_path):
    chat = _chat()
    child = _child(f"""
        import time
        from pathlib import Path
        from js import oslock
        with oslock.hold_chat(Path({str(chat.parent)!r})):
            print("ready", flush=True)
            time.sleep(1.5)
    """)
    home = paths.home()
    assert init_home.run(home, backup=True) == 1
    assert chat.is_file()
    child.wait()


def test_init_backup_refuses_while_a_process_holds_the_home(tmp_path):
    paths.ensure_home()
    child = _child(f"""
        import time
        from pathlib import Path
        from js import oslock
        oslock.hold_home(Path({str(paths.home())!r}))
        print("ready", flush=True)
        time.sleep(1.5)
    """)
    assert init_home.run(paths.home(), backup=True) == 1
    assert paths.sessions_root().is_dir()
    child.wait()


# --- undo -----------------------------------------------------------------------


def test_undo_keeps_every_snapshot(tmp_path):
    chat = _chat()
    target = paths.user_home() / "many.txt"
    store = undo.UndoStore()
    store.attach(chat.parent)
    for number in range(150):
        store.record(target, f"v{number}".encode())
    again = undo.UndoStore()
    again.attach(chat.parent)
    assert again.count(target) == 150


@pytest.mark.parametrize("operation", ["pread", "write", "fsync"])
@pytest.mark.parametrize("rollback_fails", [False, True])
def test_failed_undo_index_update_keeps_the_snapshot_without_an_orphan(tmp_path, monkeypatch,
                                                                     operation, rollback_fails):
    chat = _chat()
    target = tmp_path / "file"
    store = undo.UndoStore()
    store.attach(chat.parent)
    index = chat.parent / paths.UNDO_INDEX
    store.record(target, b"older")
    before = index.read_bytes()
    original = getattr(os, operation)
    partial_written = False

    def fail_index_operation(fd, *args):
        nonlocal partial_written
        if not os.path.samestat(os.fstat(fd), index.stat()):
            return original(fd, *args)
        if operation == "write" and not partial_written:
            partial_written = True
            return original(fd, args[0][:5])
        raise OSError("injected index failure")

    def fail_truncate(fd, size):
        raise OSError("injected truncate failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, fail_index_operation)
        if rollback_fails:
            patch.setattr(os, "ftruncate", fail_truncate)
        store.record(target, {"kind": "file", "data": b"original", "mode": 0o600,
                              "read_coverage": {"hash": "abc", "ranges": [(1, 2)], "whole": False}})

    assert any("injected index failure" in notice for notice in store.consume_notices())
    copies = [p.read_bytes() for p in (chat.parent / paths.UNDO_DIR).rglob("*") if p.is_file()]
    if operation == "fsync" and rollback_fails:
        # The complete record survived. Its bytes can be recovered after reopening.
        assert sorted(copies) == [b"older", b"original"]
        assert store.count(target) == 2
        store.attach(chat.parent)
    else:
        assert copies == [b"older"]
        if operation != "write" or not rollback_fails:
            assert index.read_bytes() == before

    with store.restoring(target) as entry:
        found, snapshot = entry
        assert found and snapshot["data"] == b"original"
        assert [tuple(span) for span in snapshot["read_coverage"]["ranges"]] == [(1, 2)]
    assert store.record(target, b"latest") == ("3" if len(copies) == 2 else "2")
    with store.restoring(target) as entry:
        assert entry == (True, b"latest")
    with store.restoring(target) as entry:
        assert entry == (True, b"older")
    assert store.count(target) == 0


def test_an_append_after_a_torn_undo_index_line_survives_reopen(tmp_path):
    chat = _chat()
    target = tmp_path / "file"
    store = undo.UndoStore()
    store.attach(chat.parent)
    store.record(target, b"original")
    with (chat.parent / paths.UNDO_INDEX).open("ab") as index:
        index.write(b'{"op":"copy","id":')
    store.attach(chat.parent)
    store.record(target, b"changed")
    store.attach(chat.parent)

    with store.restoring(target) as entry:
        assert entry == (True, b"changed")
    with store.restoring(target) as entry:
        assert entry == (True, b"original")


def test_two_open_contexts_restore_latest_shared_entry_once(tmp_path):
    chat = _chat()
    target = tmp_path / "file"
    target.write_bytes(b"original")
    first, second = ToolContext(cwd=tmp_path), ToolContext(cwd=tmp_path)
    first.configure_snapshot_store(chat)
    second.configure_snapshot_store(chat)
    first.snapshot(target)
    target.write_bytes(b"first edit")
    second.snapshot(target)
    target.write_bytes(b"second edit")

    fs.undo(str(target), context=first)
    assert target.read_bytes() == b"first edit"
    fs.undo(str(target), context=second)
    assert target.read_bytes() == b"original"
    assert first.undo.count(target) == second.undo.count(target) == 0


def test_undo_waits_for_another_context_to_finish_its_edit(tmp_path, monkeypatch):
    chat = _chat()
    target = tmp_path / "file"
    writer, undoer = ToolContext(cwd=tmp_path), ToolContext(cwd=tmp_path)
    writer.configure_snapshot_store(chat)
    undoer.configure_snapshot_store(chat)
    captured, proceed, undo_started = threading.Event(), threading.Event(), threading.Event()
    snapshot = writer.snapshot

    def pause_after_capture(path):
        entry = snapshot(path)
        captured.set()
        assert proceed.wait(5)
        return entry

    def restore():
        undo_started.set()
        return fs.undo(str(target), context=undoer)

    monkeypatch.setattr(writer, "snapshot", pause_after_capture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(fs.write, str(target), "created", context=writer)
        try:
            assert captured.wait(5)
            undoing = pool.submit(restore)
            assert undo_started.wait(5)
            with pytest.raises(TimeoutError):
                undoing.result(timeout=0.1)
        finally:
            proceed.set()
        writing.result(timeout=5)
        undoing.result(timeout=5)
    assert not target.exists()
    assert writer.undo.count(target) == 0


@pytest.mark.parametrize("storage", ["shared", "separate", "read-only"])
@pytest.mark.parametrize("append", [False, True])
def test_guarded_write_checks_hash_after_waiting_for_undo(tmp_path, monkeypatch, storage, append):
    chat = _chat()
    target = tmp_path / "file"
    writer, undoer = ToolContext(cwd=tmp_path), ToolContext(cwd=tmp_path)
    writer.configure_snapshot_store(chat)
    undoer.configure_snapshot_store(_chat("-other") if storage == "separate" else chat)
    if storage == "read-only":
        real_open = os.open
        index = chat.parent / paths.UNDO_INDEX

        def read_only(path, flags, *args, **kwargs):
            if path == index and flags & os.O_RDWR:
                raise PermissionError("undo index is read-only")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", read_only)
    target.write_text("before")
    undoer.snapshot(target)
    target.write_text("after")
    expected = fs.file_bytes.hash_bytes(b"after")
    restoring, proceed, writing_started = threading.Event(), threading.Event(), threading.Event()
    put_in_place = fs._put_in_place

    def pause_restore(*args):
        restoring.set()
        assert proceed.wait(5)
        return put_in_place(*args)

    def write():
        writing_started.set()
        return fs.write(str(target), "stale", overwrite=True, append=append, expected_hash=expected, context=writer)

    monkeypatch.setattr(fs, "_put_in_place", pause_restore)
    with ThreadPoolExecutor(2) as pool:
        undoing = pool.submit(fs.undo, str(target), context=undoer)
        try:
            assert restoring.wait(5)
            writing = pool.submit(write)
            assert writing_started.wait(5)
            with pytest.raises(TimeoutError):
                writing.result(timeout=0.1)
        finally:
            proceed.set()
        undoing.result(timeout=5)
        assert writing.result(timeout=5).startswith("ERROR")
    assert target.read_text() == "before"


@pytest.mark.parametrize("append", [False, True])
def test_hash_guard_does_not_recreate_a_file_removed_by_undo(tmp_path, append):
    chat = _chat()
    target = tmp_path / "file"
    context = ToolContext(cwd=tmp_path)
    context.configure_snapshot_store(chat)
    fs.write(str(target), "first edit", context=context)
    expected = fs.file_bytes.hash_bytes(target.read_bytes())
    fs.undo(str(target), context=context)

    result = fs.write(str(target), "stale", expected_hash=expected, append=append, context=context)

    assert result.startswith("ERROR")
    assert not target.exists()
    assert context.undo.count(target) == 0


@pytest.mark.parametrize("directory", [False, True])
def test_guarded_write_in_a_different_process_waits_for_undo(tmp_path, monkeypatch, directory):
    lock_base = tmp_path / "lock-base"
    lock_base.mkdir()
    monkeypatch.setattr(oslock, "_EDIT_LOCK_BASE", lock_base)
    tree = tmp_path / "tree"
    tree.mkdir()
    target = tree / "file"
    restored = tree if directory else target
    context = ToolContext(cwd=tmp_path)
    context.configure_snapshot_store(_chat())
    target.write_text("before")
    context.snapshot(restored)
    target.write_text("after")
    expected = fs.file_bytes.hash_bytes(b"after")
    restoring, proceed = threading.Event(), threading.Event()
    put_in_place = fs._put_in_place

    def pause_restore(*args):
        restoring.set()
        assert proceed.wait(5)
        if directory:
            # Exercise publication without requiring filesystem rename exchange.
            tree.rename(tmp_path / "displaced")
        return put_in_place(*args)

    monkeypatch.setattr(fs, "_put_in_place", pause_restore)
    with ThreadPoolExecutor(2) as pool:
        undoing = pool.submit(fs.undo, str(restored), context=context)
        try:
            assert restoring.wait(5)
            child = _child(f"""
                import os
                from pathlib import Path
                from js import oslock, paths, session_store
                from js.toolkit import ToolContext, fs
                os.environ.pop("XDG_RUNTIME_DIR", None)
                os.environ["TMPDIR"] = {str(tree)!r}
                oslock._EDIT_LOCK_BASE = Path({str(lock_base)!r})
                target = Path({str(target)!r})
                writer = ToolContext(cwd=target.parent)
                writer.configure_snapshot_store(session_store.claim(paths.sessions_root() / "-other", "repl"))
                print("ready", flush=True)
                print(fs.write(str(target), "stale", overwrite=True, expected_hash={expected!r}, context=writer))
            """)
            assert not select.select([child.stdout], [], [], 0.1)[0]
            unrelated = tmp_path / "other" / "file"
            independent = pool.submit(fs.write, str(unrelated), "independent", context=ToolContext(cwd=tmp_path))
            independent.result(timeout=2)
            assert unrelated.read_text() == "independent"
        finally:
            proceed.set()
        undoing.result(timeout=5)
    assert child.communicate(timeout=5)[0].startswith("ERROR")
    assert child.returncode == 0
    assert target.read_text() == "before"


def test_undo_restores_a_local_snapshot_while_the_index_is_unwritable(tmp_path, monkeypatch):
    chat = _chat()
    index = chat.parent / paths.UNDO_INDEX
    target = tmp_path / "file"
    context = ToolContext(cwd=tmp_path)
    context.configure_snapshot_store(chat)
    target.write_text("original")
    context.snapshot(target)
    target.write_text("first edit")
    real_open = os.open

    def read_only(path, flags, *args, **kwargs):
        if path == index and flags & os.O_RDWR:
            raise PermissionError("undo index is read-only")
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", read_only)
        context.snapshot(target)
        target.write_text("second edit")

        assert context.undo.consume_notices()
        fs.undo(str(target), context=context)
        assert target.read_text() == "first edit"
        assert context.undo.count(target) == 1
        fs.undo(str(target), context=context)
        assert target.read_text() == "first edit"

    fs.undo(str(target), context=context)
    assert target.read_text() == "original"


def test_restore_without_exchange_leaves_a_nonempty_current_tree_in_place(tmp_path, monkeypatch):
    chat = _chat()
    tree = tmp_path / "tree"
    tree.mkdir()
    child = tree / "file"
    child.write_bytes(b"original")
    context = ToolContext(cwd=tmp_path)
    context.configure_snapshot_store(chat)
    context.snapshot(tree)
    child.write_bytes(b"changed")

    with monkeypatch.context() as patch:
        patch.setattr(fs, "_exchange", lambda *_: False)
        fs.undo(str(tree), context=context)
        assert child.read_bytes() == b"changed"
        assert context.undo.count(tree) == 1
    tree.rename(tmp_path / "preserved-tree")
    fs.undo(str(tree), context=context)
    assert child.read_bytes() == b"original"


def test_restore_without_exchange_can_replace_a_file(tmp_path, monkeypatch):
    target = tmp_path / "file"
    target.write_bytes(b"original")
    context = ToolContext(cwd=tmp_path)
    context.snapshot(target)
    target.write_bytes(b"changed")
    monkeypatch.setattr(fs, "_exchange", lambda *_: False)

    fs.undo(str(target), context=context)
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".file.undo-*"))


def test_a_failed_replacement_without_exchange_keeps_the_current_file(tmp_path, monkeypatch):
    target = tmp_path / "file"
    target.write_bytes(b"original")
    context = ToolContext(cwd=tmp_path)
    context.snapshot(target)
    target.write_bytes(b"changed")

    def fail_restore(rename):
        def operation(source, destination):
            if destination == target and source.name.startswith(".file.undo-"):
                raise OSError("injected replacement failure")
            return rename(source, destination)
        return operation

    with monkeypatch.context() as patch:
        patch.setattr(fs, "_exchange", lambda *_: False)
        patch.setattr(os, "rename", fail_restore(os.rename))
        patch.setattr(os, "replace", fail_restore(os.replace))
        fs.undo(str(target), context=context)
        assert target.read_bytes() == b"changed"
        assert context.undo.count(target) == 1
    fs.undo(str(target), context=context)
    assert target.read_bytes() == b"original"


def test_a_directory_restore_that_fails_leaves_the_current_tree_whole(tmp_path, monkeypatch):
    chat = _chat()
    tree = paths.user_home() / "tree"
    tree.mkdir()
    (tree / "a.txt").write_text("old a")
    context = ToolContext(cwd=paths.user_home())
    context.configure_snapshot_store(chat)
    context.snapshot(tree)
    (tree / "a.txt").write_text("new a")
    (tree / "b.txt").write_text("new b")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(fs, "_build_file", fail)
    assert fs.undo(str(tree), context=context).startswith("ERROR")
    assert {p.name: p.read_text() for p in tree.iterdir()} == {"a.txt": "new a", "b.txt": "new b"}
    assert context.undo.count(tree) == 1
    monkeypatch.undo()
    tree.rename(tree.with_name("changed-tree"))
    assert fs.undo(str(tree), context=context).startswith("restored directory")
    assert {p.name: p.read_text() for p in tree.iterdir()} == {"a.txt": "old a"}
    assert not [p for p in tree.parent.iterdir() if ".undo" in p.name]


# --- images and spilled results ---------------------------------------------------


def test_a_record_is_not_written_when_its_image_cannot_be_placed(tmp_path):
    part = media.store(b"\x89PNG" + os.urandom(16), "image/png")
    shutil.rmtree(paths.cache_root())
    media._known.clear()
    chat = _chat()
    with pytest.raises(OSError):
        session_store.append(chat, {"kind": "message", "message": {"role": "user", "content": "x", "media": [part]}})
    assert chat.read_text() == ""


def test_an_open_chat_reads_its_images_with_the_cache_gone(tmp_path):
    data = b"\x89PNG" + os.urandom(16)
    part = media.store(data, "image/png")
    chat = _chat()
    session_store.append(chat, {"kind": "message", "message": {"role": "user", "content": "x", "media": [part]}})
    shutil.rmtree(paths.cache_root())
    assert media.load(part) == data


@pytest.mark.parametrize("rotated", [False, True])
def test_a_branch_carries_its_referenced_artifacts_and_leaves_control_files(tmp_path, rotated):
    data = b"\x89PNG" + os.urandom(16)
    part = media.store(data, "image/png")
    parent = _chat()
    workspace = session_store.work_dir("agent", parent)
    workspace_record = parent.parent / paths.WORKSPACE_FILE
    spilled = parent.parent / paths.TOOL_RESULTS_DIR / "result-1.txt"
    spilled.parent.mkdir()
    spilled.write_text("the whole result")
    plan = paths.plans_dir(parent.parent) / "fix-v1.md"
    plan.parent.mkdir()
    plan.write_text("parent plan")
    index = parent.parent / paths.UNDO_INDEX
    index.write_text("parent undo history")
    alias = plan.parent / "alias"
    alias.symlink_to(index)
    memory.append_message(parent, {"role": "user", "content": "look", "media": [part]})
    memory.append_message(parent, {"role": "assistant", "content": "",
                                   "tool_calls": [{"id": "c1", "type": "function",
                                                   "function": {"name": "shell", "arguments": "{}"}}]})
    memory.append_message(parent, {"role": "tool", "tool_call_id": "c1", "name": "shell",
                                   "content": (f"spilled to {spilled}\nplan: `{plan}`\nworkspace: {workspace_record}"
                                               f"\nundo: {index}\nalias: {alias}")})
    assert str(parent.parent) not in parent.read_text()
    memory.append_message(parent, {"role": "user", "content": "go on"})
    assert f"{paths.CHAT_TOKEN}/{paths.WORKSPACE_FILE}" in parent.read_text()
    last = [json.loads(line) for line in parent.read_text().splitlines()][-1]["id"]
    if rotated:
        for path in rotate.chat_files(parent):
            archive.archive_file(path, "xz")
        assert archive.is_archived(spilled)
        assert archive.is_archived(plan)

    branch = session_catalog.branch_session(parent, last, cwd=tmp_path)

    assert archive.is_archived(spilled) == rotated
    assert not (branch.parent / paths.WORKSPACE_FILE).exists()
    assert not (branch.parent / paths.UNDO_INDEX).exists()
    assert not (paths.plans_dir(branch.parent) / alias.name).is_symlink()
    assert not (paths.plans_dir(branch.parent) / alias.name).exists()
    assert session_store.work_dir("agent", branch) != workspace
    image = paths.image_path(branch.parent, part["sha256"])
    assert image.stat().st_ino == paths.image_path(parent.parent, part["sha256"]).stat().st_ino
    copied = branch.parent / paths.TOOL_RESULTS_DIR / "result-1.txt"
    assert copied.read_text() == "the whole result"
    replayed = memory.load_replay_messages(branch)
    tool = next(message for message in replayed if message["role"] == "tool")
    assert tool["content"].splitlines()[0] == f"spilled to {copied}"
    branch_plan = paths.plans_dir(branch.parent) / plan.name
    assert f"plan: `{branch_plan}`" in tool["content"]
    assert branch_plan.read_text() == "parent plan"
    branch_plan.write_text("branch plan")
    with archive.open_read(plan) as original:
        assert original.read() == "parent plan"


# --- /wipe, workspaces, names --------------------------------------------------------


def test_wipe_leaves_the_old_chat_whole_and_continues_in_a_new_one(tmp_path, monkeypatch):
    chat = _chat()
    memory.append_message(chat, {"role": "user", "content": "old turn"})
    (chat.parent / "screen.log").write_text("shown\n")
    before = _files(chat.parent)
    state = SimpleNamespace(messages=[{"role": "user", "content": "old turn"}], switch_session=None, running=True)
    cfg = SimpleNamespace(session_file=chat, agent_dir=paths.agent_cache_dir("agent"), agent_id="agent")

    repl_session_commands._cmd_wipe("", state, cfg)

    assert _files(chat.parent) == before
    fresh = Path(state.switch_session.path)
    assert fresh.parent.parent == chat.parent.parent and fresh != chat
    assert fresh.read_text() == "" and state.running is False


def test_a_new_chat_of_the_same_run_starts_with_the_runs_options(tmp_path, monkeypatch):
    # The command line as cli dispatched it: run options, and the chat and
    # agent the new start names for itself. The listing refuses -a and -s
    # once the command line is recorded.
    cli.main(["-m", "prov/model", "--extra", "A=1", "--preset", "fast", "-r", "high",
              "-a", "default", "-s", "old-chat", "--list-sessions", "--json"])
    assert command_line.run_option_words(command_line.INVOKED) == [
        "-m", "prov/model", "--extra", "A=1", "--preset", "fast", "-r", "high"]
    chat = _chat()
    state = SimpleNamespace(messages=[], switch_session=None, running=True)
    cfg = SimpleNamespace(session_file=chat, agent_dir=paths.agent_cache_dir("agent"), agent_id="agent")
    ran = []
    monkeypatch.setattr(session_picker, "enter_session_dir", lambda _target: None)
    monkeypatch.setattr(cli.os, "execv", lambda program, words: ran.append(words[3:]))

    repl_session_commands._cmd_wipe("", state, cfg)
    repl.exec_session(state.switch_session)
    repl_session_commands.start_new_chat(state, cfg, "coder")
    repl.exec_session(state.switch_session)

    for argv, agent in zip(ran, ("agent", "coder"), strict=True):
        assert argv[argv.index("-a") + 1] == agent and argv.count("-a") == 1
        assert argv.count("--session") == 1 and "-s" not in argv and "old-chat" not in argv
        assert argv[argv.index("--session") + 1] != str(chat)
        assert argv[argv.index("-m") + 1] == "prov/model"
        assert argv[argv.index("--extra") + 1] == "A=1" and argv[argv.index("--preset") + 1] == "fast"
        assert argv[argv.index("-r") + 1] == "high"


def test_bare_is_carried_as_what_it_stands_for_besides_its_agent():
    assert command_line.run_option_words(["--bare", "-C", "x", "--no-tools", "-p", "hi"]) == [
        "--no-env", "--no-skills", "--no-mcp", "--no-tools"]


def test_two_chats_of_one_name_get_their_own_workspaces(tmp_path):
    started = time.time()
    first = session_store.claim(paths.sessions_root() / "-a", "repl", started)
    second = session_store.claim(paths.sessions_root() / "-b", "repl", started)
    assert first.parent.name == second.parent.name
    one = session_store.work_dir("agent", first)
    two = session_store.work_dir("agent", second)
    assert one != two
    assert session_store.work_dir("agent", first) == one


def test_two_openers_share_the_workspace_even_if_the_first_pauses_after_open(tmp_path, monkeypatch):
    chat = _chat()
    record = chat.parent / paths.WORKSPACE_FILE
    opened = threading.Event()
    proceed = threading.Event()
    real_open = os.open

    def pause_first_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if path == record and flags & os.O_CREAT and not opened.is_set():
            opened.set()
            if not proceed.wait(5):
                os.close(fd)
                raise TimeoutError("workspace test did not release the first opener")
        return fd

    monkeypatch.setattr(os, "open", pause_first_open)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session_store.work_dir, "agent", chat)
        try:
            assert opened.wait(5)
            second = pool.submit(session_store.work_dir, "agent", chat).result(timeout=5)
        finally:
            proceed.set()
        assert first.result(timeout=5) == second
    assert session_store.work_dir("agent", chat) == second
    assert list(second.parent.iterdir()) == [second]


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", " lead", "trail ", "nul\0", "tab\tbed",
                                  "\udcff", "session.jsonl", "x" * 256])
def test_a_name_that_cannot_be_used_as_given_is_refused(tmp_path, name):
    folder = paths.sessions_root() / "-p"
    with pytest.raises(ValueError):
        config.resolve_session_file(folder, name, create=True)
    assert not folder.exists() or not any(folder.iterdir())


def test_a_name_is_used_exactly_as_given(tmp_path):
    folder = paths.sessions_root() / "-p"
    session = config.resolve_session_file(folder, "Ça va?", create=True)
    assert session == folder / "Ça va?" / "session.jsonl"


def test_a_dot_prefixed_chat_is_discovered_live_and_rotated(tmp_path):
    folder = paths.sessions_root() / "-p"
    session = config.resolve_session_file(folder, ".quiet", create=True)
    assert session in session_store.chats()
    os.utime(session, (0, 0))
    assert session in rotate.plan(rotate.Age(older=True, seconds=1), open_files=set()).sessions

    archive.archive_file(session, "xz")
    session.parent.rmdir()
    assert session in session_store.chats()


# --- ACP ----------------------------------------------------------------------------


def test_a_resumed_acp_session_gets_its_model_from_a_rotated_chat(tmp_path):
    marker = paths.sessions_root() / "-p" / "0123456789ab4def8123456789abcdef"
    marker.mkdir(parents=True)
    (marker / "session.jsonl").write_text("")
    (marker / "model").write_text("chosen/model")
    os.utime(marker / "model", (0, 0))
    archive.archive_file(marker / "model", "xz")
    assert acp_agent._saved_model(acp_agent._restored(marker)) == "chosen/model"


# --- js cleanup -------------------------------------------------------------------------


def _area_piece(tmp_path) -> tuple[cleanup.Cleanup, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    run = cleanup.Cleanup(workspace, cleanup.Ages(1, 1, 1e12), archive=tmp_path / "area", log=tmp_path / "log")
    piece = run.area / "piece"
    piece.mkdir(parents=True)
    return run, piece


def test_gzip_keeps_a_file_and_its_compressed_twin(tmp_path):
    run, piece = _area_piece(tmp_path)
    (piece / "report.txt").write_text("plain")
    (piece / "report.txt.gz").write_bytes(gzip.compress(b"packed"))
    run._gzip(piece)
    assert gzip.decompress((piece / "report.txt.gz").read_bytes()) == b"plain"
    twin = gzip.decompress((piece / "report.txt.gz.gz").read_bytes())
    assert gzip.decompress(twin) == b"packed"


def test_two_cleanup_runs_on_one_archive_area_do_not_overlap(tmp_path):
    run, _piece = _area_piece(tmp_path)
    second = cleanup.Cleanup(run.workspace, run.ages, archive=run.area, log=tmp_path / "log")
    with run.alone(), pytest.raises(cleanup.Busy), second.alone():
        pass


# --- a home of the old layout ----------------------------------------------------------


def test_an_old_home_is_left_byte_identical_by_listing_indexing_rotate_and_cleanup(tmp_path):
    home = paths.home()
    old = {
        "sessions/-home-me-proj/session.jsonl": b'{"kind":"message","role":"user"}\n',
        "sessions/-home-me-proj/2026-10-01T1200-ab12.jsonl": b'{"kind":"session_metadata"}\n',
        "sessions/-home-me-proj/2026-10-01T1200-ab12/undo/x/session.jsonl": b'{"a":1}\n',
        "state/agent/undo/s-0011/x/session.jsonl": b'{"b":2}\n',
        "state/agent/latest.json": b'{"session_file":"/old/x.jsonl","session_name":"x"}\n',
        "logs/agent/2026-10-01T1200-ab12.log": b"log\n",
        "work/keeper/notes.txt": b"keep\n",
    }
    for rel, data in old.items():
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_bytes(data)
        os.utime(home / rel, (0, 0))

    assert session_catalog.catalog_sessions(paths.sessions_root()) == []
    assert session_index.catalog() == []
    assert rotate_cli.main(["0h"]) == 1
    # The old work/ is no workspace of the layout: nothing is there to clean.
    assert cleanup_cli.main(["--no-model"]) == 0
    session_store.write_latest(paths.agent_cache_dir("agent"), _chat())

    assert {home / rel: (home / rel).read_bytes() for rel in old} == {home / rel: data for rel, data in old.items()}
