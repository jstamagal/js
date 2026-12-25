import hashlib
import io
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from js import media


def test_concurrent_stores_use_independent_partial_files(tmp_path, monkeypatch):
    tmp_path = tmp_path / "media"
    tmp_path.mkdir()
    monkeypatch.setattr(media.paths, "shared_images_dir", lambda: tmp_path)
    replace = os.replace
    barrier = threading.Barrier(4)
    data = b"same media" * 1000

    def once_all_are_written(partial, destination):
        barrier.wait(timeout=5)
        replace(partial, destination)

    monkeypatch.setattr(os, "replace", once_all_are_written)
    with ThreadPoolExecutor(max_workers=4) as executor:
        parts = list(executor.map(lambda _: media.store(data, "image/png"), range(4)))

    digest = hashlib.sha256(data).hexdigest()
    assert parts == [{"type": "media", "sha256": digest, "mime": "image/png", "size": len(data)}] * 4
    assert (tmp_path / digest).read_bytes() == data
    assert all(media.load(part) == data for part in parts)
    assert list(tmp_path.iterdir()) == [tmp_path / digest]


@pytest.mark.parametrize("failure", ["write", "replace"])
def test_store_failure_removes_partial_file(tmp_path, monkeypatch, failure):
    tmp_path = tmp_path / "media"
    tmp_path.mkdir()
    monkeypatch.setattr(media.paths, "shared_images_dir", lambda: tmp_path)
    write_bytes = Path.write_bytes

    class FullDisk(io.FileIO):
        def write(self, data):
            super().write(data[:2])
            raise OSError("write failed")

    def failed_replace(partial, destination):
        write_bytes(destination, b"existing data")
        raise OSError("replace failed")

    if failure == "write":
        monkeypatch.setattr(media.atomic, "open", FullDisk, raising=False)
    else:
        monkeypatch.setattr(media.os, "replace", failed_replace)
    with pytest.raises(OSError, match=f"{failure} failed"):
        media.store(b"sample media", "image/png")
    if failure == "replace":
        destination = tmp_path / hashlib.sha256(b"sample media").hexdigest()
        assert destination.read_bytes() == b"existing data"
        assert list(tmp_path.iterdir()) == [destination]
    else:
        assert list(tmp_path.iterdir()) == []


def test_an_image_two_chats_sent_is_one_file_on_disk(tmp_path):
    from js import memory, paths, session_store

    folder = paths.sessions_root() / "-proj"
    part = media.store(b"\x89PNG one image", "image/png")
    chats = [session_store.claim(folder, "repl") for _ in range(2)]
    for session in chats:
        memory.append_message(session, {"role": "user", "content": "look", media.MEDIA_KEY: [part]})

    copies = [paths.image_path(session.parent, part["sha256"]) for session in chats]
    shared = paths.shared_image_path(part["sha256"])
    inodes = {(path.stat().st_dev, path.stat().st_ino) for path in (*copies, shared)}
    assert len(inodes) == 1
    assert all(path.read_bytes() == b"\x89PNG one image" for path in copies)


def test_a_chat_puts_back_a_shared_image_the_cache_lost(tmp_path):
    from js import memory, paths, session_store

    part = media.store(b"\x89PNG kept", "image/png")
    session = session_store.claim(paths.sessions_root() / "-proj", "repl")
    memory.append_message(session, {"role": "user", "content": "look", media.MEDIA_KEY: [part]})
    paths.shared_image_path(part["sha256"]).unlink()

    memory.load_replay_messages(session)

    assert media.load(part) == b"\x89PNG kept"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list an unreadable directory")
def test_a_chat_whose_images_folder_cannot_be_read_still_opens(tmp_path):
    from js import memory, paths, session_store

    part = media.store(b"\x89PNG locked", "image/png")
    session = session_store.claim(paths.sessions_root() / "-proj", "repl")
    memory.append_message(session, {"role": "user", "content": "look", media.MEDIA_KEY: [part]})
    images = paths.image_path(session.parent, part["sha256"]).parent
    images.chmod(0)
    try:
        assert [message["content"] for message in memory.load_replay_messages(session)] == ["look"]
        assert media.load(part) == b"\x89PNG locked"
    finally:
        images.chmod(0o700)
