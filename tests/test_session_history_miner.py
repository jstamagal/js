"""The packaged miner reads committed records with and without js installed."""

import fcntl
import gzip
import lzma
import selectors
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from js import journal_tail

MINER = (Path(__file__).resolve().parents[1]
         / "defaults/skills/js-sessions-and-history/scripts/js-session-mine.py")
ORIGINAL = (
    b'{"kind":"message","version":1,"message":{"role":"user","content":"committed question"}}\n'
    b'{"kind":"message","version":1,"message":{"role":"assistant","content":"committed answer"}}\n'
)
PENDING = (
    b'{"kind":"mark","version":1,"marker":"rollback_to:0"}\n'
    b'{"kind":"message","version":1,"message":{"role":"user","content":"tentative question"}}\n'
)


@pytest.fixture
def exported_miner(tmp_path):
    export = tmp_path / "exported-skill"
    shutil.copytree(MINER.parent.parent, export)
    return export / "scripts" / MINER.name


@pytest.mark.parametrize("standalone", [False, True], ids=["installed", "exported"])
@pytest.mark.parametrize("mode", [(), ("--live",)], ids=["retained", "live"])
def test_miner_hides_uncommitted_rewrite(tmp_path, exported_miner, standalone, mode):
    path = tmp_path / "session.jsonl"
    committed = ORIGINAL.rstrip(b"\n")
    path.write_bytes(committed + b"\n" + PENDING)
    journal_tail._checkpoint(path).write_text(str(len(committed)))
    script = ["-I", "-S", str(exported_miner)] if standalone else [str(MINER)]

    result = subprocess.run([sys.executable, *script, str(path), *mode],
                            check=True, capture_output=True, text=True, timeout=10)

    assert "committed question" in result.stdout
    assert "committed answer" in result.stdout
    assert "tentative question" not in result.stdout


@pytest.mark.parametrize(("suffix", "compress"), [(".gz", gzip.compress), (".xz", lzma.compress)])
def test_exported_miner_reads_rotated_chat_directory(tmp_path, exported_miner, suffix, compress):
    chat = tmp_path / "chat"
    chat.mkdir()
    (chat / ("session.jsonl" + suffix)).write_bytes(compress(ORIGINAL))

    result = subprocess.run([sys.executable, "-I", "-S", str(exported_miner), str(chat), "--live"],
                            check=True, capture_output=True, text=True, timeout=10)

    assert "committed answer" in result.stdout


def test_exported_miner_holds_shared_lock_while_replaying(tmp_path, exported_miner):
    path = tmp_path / "session.jsonl"
    path.write_bytes(ORIGINAL + PENDING)
    journal_tail._checkpoint(path).write_text(str(len(ORIGINAL)))
    program = """
import json
import runpy
import sys

script, path = sys.argv[1:]
sys.argv = [script, path]
loads = json.loads

def pause_at_first_record(line):
    json.loads = loads
    print("reading", flush=True)
    sys.stdin.readline()
    return loads(line)

json.loads = pause_at_first_record
runpy.run_path(script, run_name="__main__")
"""
    command = [sys.executable, "-I", "-S", "-c", program, str(exported_miner), str(path)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(reader.stdout, selectors.EVENT_READ)
                assert ready.select(timeout=10)
                assert reader.stdout.readline() == b"reading\n"
            with path.open("rb") as journal:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(journal.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(journal.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            stdout, _ = reader.communicate(input=b"continue\n", timeout=10)
            assert reader.returncode == 0
            assert b"committed answer" in stdout
            assert b"tentative question" not in stdout
        finally:
            if reader.poll() is None:
                reader.kill()
                reader.wait(timeout=10)
