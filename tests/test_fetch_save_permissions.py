"""Atomic fetch publication preserves existing regular-file permissions."""

import io
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import tool_binaries
from js.toolkit import fetch, fs
from js.toolkit.core import ToolContext


@pytest.fixture
def fake_aria(monkeypatch):
    def start(argv, **kwargs):
        directory = Path(next(arg[6:] for arg in argv if arg.startswith("--dir=")))
        partial = directory / next(arg[6:] for arg in argv if arg.startswith("--out="))
        partial.write_bytes(b"new payload")
        return SimpleNamespace(returncode=0, poll=lambda: 0)

    monkeypatch.setattr(tool_binaries.subprocess, "Popen", start)


@pytest.mark.parametrize("mode", [0o444, 0o640, 0o750])
@pytest.mark.parametrize("backend", ["file", "aria"])
@pytest.mark.parametrize("use_symlink", [False, True])
def test_fetch_existing_save_preserves_mode_and_snapshot(tmp_path, monkeypatch, fake_aria, mode, backend, use_symlink):
    target = tmp_path / "target.txt"
    target.write_bytes(b"before")
    target.chmod(mode)
    context = ToolContext(cwd=tmp_path)
    save_path = tmp_path / "link.txt" if use_symlink else target
    if use_symlink:
        save_path.symlink_to(target)
    source = tmp_path / "source.txt"
    source.write_bytes(b"new payload")
    if backend == "file":
        url = source.as_uri()
    else:
        monkeypatch.setattr(fetch, "_saved_content_type", lambda *args: "text/plain")
        url = "https://example.test/file"

    result = fetch.fetch(url, save=str(save_path), context=context, download_resolver=lambda name: "fake-aria")

    assert result.startswith("SAVED_RESPONSE")
    assert target.read_bytes() == b"new payload"
    assert save_path.is_symlink() == use_symlink
    assert stat.S_IMODE(target.stat().st_mode) == mode
    if not mode & 0o200:
        # Undo writes the existing file before restoring its recorded mode.
        target.chmod(mode | 0o200)
    assert fs.undo(str(target), context=context).startswith("restored ")
    assert target.read_bytes() == b"before"
    assert stat.S_IMODE(target.stat().st_mode) == mode
    assert not list(target.parent.glob(f".{target.name}.*"))


@pytest.mark.parametrize("backend", ["stream", "aria"])
def test_failed_mode_copy_leaves_destination_and_cleans_partial(tmp_path, monkeypatch, fake_aria, backend):
    directory = tmp_path / "downloads"
    directory.mkdir()
    target = directory / "target.txt"
    target.write_bytes(b"before")
    target.chmod(0o750)
    context = ToolContext(cwd=tmp_path)
    snapshots = []
    monkeypatch.setattr(context, "snapshot", snapshots.append)

    def fail(*args, **kwargs):
        raise PermissionError("mode copy denied")

    snapshots = []
    monkeypatch.setattr(context, "snapshot", snapshots.append)
    monkeypatch.setattr(fetch.os, "fchmod", fail)
    if backend == "stream":
        result = fetch._stream_download(io.BytesIO(b"new payload").read, target, "text/plain", context, None)
        assert result.startswith("ERROR:")
    else:
        with pytest.raises(PermissionError, match="mode copy denied"):
            tool_binaries.download_with_aria2("fake-aria", "https://example.test/file", target, timeout_s=5,
                                             before_publish=lambda: context.snapshot(target))
    assert target.read_bytes() == b"before"
    assert stat.S_IMODE(target.stat().st_mode) == 0o750
    assert snapshots == []
    assert sorted(path.name for path in directory.iterdir()) == ["target.txt"]


@pytest.mark.parametrize("mask", [0o022, 0o077])
@pytest.mark.parametrize("backend", ["stream", "aria"])
def test_new_download_retains_kernel_umask_policy(tmp_path, mask, backend):
    script = r'''
import io, os, stat, sys
from pathlib import Path
from types import SimpleNamespace
from js import tool_binaries
from js.toolkit import fetch
from js.toolkit.core import ToolContext

target = Path(sys.argv[1]) / 'new.txt'
mask = int(sys.argv[2])
os.umask(mask)
if sys.argv[3] == 'stream':
    result = fetch._stream_download(io.BytesIO(b'payload').read, target, 'text/plain', ToolContext(cwd=target.parent), None)
    assert result.startswith('SAVED_RESPONSE'), result
else:
    def start(argv, **kwargs):
        directory = Path(next(arg[6:] for arg in argv if arg.startswith('--dir=')))
        partial = directory / next(arg[6:] for arg in argv if arg.startswith('--out='))
        partial.write_bytes(b'payload')
        return SimpleNamespace(returncode=0, poll=lambda: 0)
    tool_binaries.subprocess.Popen = start
    tool_binaries.download_with_aria2('fake-aria', 'https://example.test/file', target, timeout_s=5)
assert stat.S_IMODE(target.stat().st_mode) == 0o666 & ~mask
'''
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(mask), backend], capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
