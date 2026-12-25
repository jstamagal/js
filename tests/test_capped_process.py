from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from js import capped_process
from js.capped_process import run_capped


def test_excerpt_does_not_advertise_a_spill_that_fails_during_read(tmp_path, monkeypatch):
    capture = capped_process._StreamCapture(8, tmp_path / "spill.log")
    capture.feed(b"abcdefghijklmnop")

    def disk_full():
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(capture._file, "flush", disk_full)
    try:
        excerpt = capture.excerpt(0, 12)
        assert excerpt.head == b"abcd"
        assert excerpt.tail == b"mnop"
        assert excerpt.path is None
    finally:
        capture.close()


def test_run_capped_timeout_attaches_captured_stdout_and_stderr():
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_capped(
            [
                "/bin/sh",
                "-c",
                "printf 'IMPORTANT_PROGRESS_LINE\\n'; "
                "printf 'IMPORTANT_ERROR_LINE\\n' >&2; sleep 30",
            ], None,
            timeout=0.2,
            cwd=None,
            cap=4096,
        )

    assert raised.value.output == b"IMPORTANT_PROGRESS_LINE\n"
    assert raised.value.stdout == b"IMPORTANT_PROGRESS_LINE\n"
    assert raised.value.stderr == b"IMPORTANT_ERROR_LINE\n"


def test_run_capped_timeout_attaches_no_more_than_the_cap():
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_capped(
            ["/bin/sh", "-c", "head -c 4096 /dev/zero; sleep 30"], None,
            timeout=0.2,
            cwd=None,
            cap=64,
        )

    assert raised.value.output == b"\0" * 64


def test_run_capped_stops_its_reader_when_grandchild_keeps_pipes_open(monkeypatch):
    real_thread = threading.Thread
    created_threads = []

    class ObservedThread(real_thread):
        def __init__(self, *args, target, **kwargs):
            self.finished = threading.Event()

            def observed_target(*target_args, **target_kwargs):
                try:
                    target(*target_args, **target_kwargs)
                finally:
                    self.finished.set()

            super().__init__(*args, target=observed_target, **kwargs)
            created_threads.append(self)

    monkeypatch.setattr(capped_process.threading, "Thread", ObservedThread)
    monkeypatch.setattr(capped_process, "READER_GRACE_S", 0.1)
    result = run_capped(
        ["/bin/sh", "-c", "sleep 30 & printf '%s\\n' \"$!\""], None,
        timeout=5,
        cwd=None,
        cap=4096,
    )
    grandchild_pid = int(result.stdout.strip())
    try:
        assert len(created_threads) == 1
        assert created_threads[0].finished.wait(1)
    finally:
        try:
            os.kill(grandchild_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_stopping_readers_never_closes_a_file_opened_under_a_freed_fd(monkeypatch, tmp_path):
    # A grandchild keeps both pipes open, so the readers are stopped after the
    # grace. Each time a descriptor is released, another thread opens a file
    # and gets that number back; that file must still be open afterwards.
    monkeypatch.setattr(capped_process, "READER_GRACE_S", 0.1)
    job = capped_process.start_capped(["/bin/sh", "-c", "sleep 30 &"], None, cwd=None, cap=4096)
    real_close = os.close
    reopened = []

    def close_then_reopen(fd):
        real_close(fd)
        spare = []
        while len(spare) < 4096:
            new = os.open(tmp_path / f"other-{len(reopened)}-{len(spare)}", os.O_RDWR | os.O_CREAT)
            if new == fd:
                reopened.append((new, os.fstat(new).st_ino))
                break
            spare.append(new)
        for extra in spare:
            real_close(extra)

    monkeypatch.setattr(os, "close", close_then_reopen)
    try:
        assert job.wait(5) is not None
    finally:
        monkeypatch.setattr(os, "close", real_close)
    try:
        job._reader.join(5)
        lost = []
        for fd, inode in reopened:
            try:
                alive = os.fstat(fd).st_ino == inode
            except OSError:
                alive = False
            if alive:
                real_close(fd)
            else:
                lost.append(fd)
        assert lost == []
        assert job.proc.stdout.closed and job.proc.stderr.closed
    finally:
        try:
            os.killpg(job.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_a_reader_busy_past_the_grace_keeps_its_pipe_until_it_exits(monkeypatch):
    monkeypatch.setattr(capped_process, "READER_GRACE_S", 0.05)
    entered = threading.Event()
    release = threading.Event()
    real_feed = capped_process._StreamCapture.feed

    def stuck_feed(self, chunk):
        entered.set()
        release.wait(10)
        real_feed(self, chunk)

    monkeypatch.setattr(capped_process._StreamCapture, "feed", stuck_feed)
    job = capped_process.start_capped(["/bin/sh", "-c", "echo out; sleep 30 &"], None, cwd=None, cap=4096)
    try:
        assert entered.wait(5)
        assert job.wait(5) is not None
        reader = job._reader
        assert reader.is_alive()
        assert not job.proc.stdout.closed
        release.set()
        reader.join(5)
        assert job.proc.stdout.closed
    finally:
        release.set()
        try:
            os.killpg(job.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_kill_reaches_a_grandchild_that_moved_to_its_own_process_group():
    # `timeout` puts itself in a new process group inside the session.
    job = capped_process.start_capped(
        ["/bin/sh", "-c", "timeout 30 sh -c 'echo $$; exec sleep 30'; true"], None, cwd=None, cap=4096)
    deadline = time.monotonic() + 5
    while not job.stream("stdout").snapshot()[0].strip() and time.monotonic() < deadline:
        time.sleep(0.01)
    sleeper = int(job.stream("stdout").snapshot()[0])
    assert os.getpgid(sleeper) != job.pid
    job.kill()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with open(f"/proc/{sleeper}/stat") as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    break
        except (FileNotFoundError, ProcessLookupError):
            break
        time.sleep(0.01)
    else:
        os.kill(sleeper, signal.SIGKILL)
        pytest.fail("the grandchild outlived the kill")


def test_a_kill_leaves_alone_what_an_exited_command_started():
    job = capped_process.start_capped(
        ["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"], None, cwd=None, cap=4096)
    deadline = time.monotonic() + 5
    while job.running():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    result = job.kill()
    daemon = int(result.stdout)
    try:
        assert result.returncode == 0
        os.kill(daemon, 0)
    finally:
        os.kill(daemon, signal.SIGKILL)


def test_stop_waiting_ends_a_wait_and_leaves_the_command_running():
    job = capped_process.start_capped(["/bin/sh", "-c", "sleep 1; echo done"], None, cwd=None, cap=4096)
    threading.Timer(0.1, job.stop_waiting).start()
    started = time.monotonic()
    assert job.wait(30) is None
    assert time.monotonic() - started < 0.9
    assert job.wait(30).stdout == b"done\n"


def test_a_kill_is_logged_with_its_command(tmp_path, monkeypatch):
    log = tmp_path / "kill.log"
    monkeypatch.setenv("JS_KILL_LOG_FILE", str(log))
    job = capped_process.start_capped(["/bin/sh", "-c", "sleep 30"], None, cwd=None, cap=4096)
    job.kill()
    assert str(job.pid) in log.read_text()
    assert "sleep 30" in log.read_text()


@pytest.mark.parametrize("ended", ["killed", "with js"])
def test_what_left_the_session_of_a_command_ends_too(ended, tmp_path):
    """`setsid -f` leaves the session, and its parent is gone at once. The second has
    no environment, and nobody may read its memory (ssh-agent, gpg-agent)."""
    pids, closed = tmp_path / "pids", tmp_path / "closed.py"
    closed.write_text("import ctypes, sys, os, time\nctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\n"
                      "print(os.getpid(), file=open(sys.argv[1], 'a'), flush=True)\ntime.sleep(47)\n")
    command = (f"setsid -f sh -c 'echo $$ >>{pids}; exec sleep 47'; env -i setsid -f {sys.executable} {closed} {pids}; "
               f"until [ $(wc -l <{pids}) = 2 ]; do sleep 0.01; done; ")
    code = ("import sys; from js.capped_process import start_capped;"
            "job = start_capped(['/bin/sh', '-c', sys.argv[1]], None, cwd=None, cap=99);"
            "job.wait(1) is None and job.kill()")
    subprocess.run([sys.executable, "-c", code, command + ("sleep 48" if ended == "killed" else "")],
                   capture_output=True, timeout=20, check=True)
    left = [int(pid) for pid in pids.read_text().split()]
    assert len(left) == 2
    deadline = time.monotonic() + 2
    while (left := [pid for pid in left if _runs(pid)]) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not left


def _runs(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False
