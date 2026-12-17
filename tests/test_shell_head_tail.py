"""Shell output past its budget keeps the head and the tail, and the whole raw
output is on disk, so every byte stays reachable with `read`."""
from __future__ import annotations

import random
import re
import time
from pathlib import Path

from js import paths
from js.capped_process import _StreamCapture
from js.toolkit import ToolContext, fs, outcome
from js.toolkit.core import for_model
from js.toolkit.shell import shell as _shell


def shell(*args, **kwargs):
    """The shell tool's result as the model receives it (`for_model`)."""
    return for_model(_shell(*args, **kwargs))

# The facts a marker carries, in order: the limit that cut the output, the
# omitted byte range, the output's total and the file with all of it.
MARKER_RE = re.compile(
    r"\[truncated at (?P<knob>[\w.]+) \((?P<limit>\d+)\)[^\]]*?\b(?P<first>\d+)-(?P<stop>\d+)\b"
    r"[^\]]*?\b(?P<total>\d+)\b[^\]]*?(?P<path>/\S+?\.log)\]"
)

# 1 MB of stdout: a first line, a middle token at a known offset, ANSI color
# codes in the middle, and a last line.
MB_COMMAND = (
    "printf 'FIRST_LINE\\n'; head -c 500000 /dev/zero | tr '\\0' a; "
    "printf 'MIDDLE_TOKEN\\033[31mred\\033[0m'; head -c 500000 /dev/zero | tr '\\0' b; "
    "printf '\\nLAST_LINE\\n'"
)
MB_OUTPUT = (
    b"FIRST_LINE\n" + b"a" * 500000 + b"MIDDLE_TOKEN\x1b[31mred\x1b[0m" + b"b" * 500000 + b"\nLAST_LINE\n"
)


def _marker(result: str) -> re.Match[str]:
    match = MARKER_RE.search(result)
    assert match is not None, result[-2000:]
    return match


def test_a_megabyte_of_output_returns_head_and_tail_with_a_marker_naming_the_dropped_middle(tmp_path):
    context = ToolContext(cwd=tmp_path)
    result = shell(MB_COMMAND, timeout=60, context=context)

    assert outcome.shell_exit(result)[0] == 0
    assert "FIRST_LINE" in result
    assert "LAST_LINE" in result
    assert "MIDDLE_TOKEN" not in result
    marker = _marker(result)
    first, stop, total = int(marker["first"]), int(marker["stop"]), int(marker["total"])
    assert total == len(MB_OUTPUT)
    assert 0 < first < stop < total
    # What is shown is exactly the bytes around the named gap.
    stdout = outcome.shell_exit(result)[1]
    assert stdout.startswith(MB_OUTPUT[:first].decode())
    assert stdout.endswith(MB_OUTPUT[stop:].decode())


def test_binary_output_still_fits_the_inline_limit(tmp_path):
    # Each invalid UTF-8 byte renders as a 3-byte replacement character.
    context = ToolContext(cwd=tmp_path)
    for size in (30000, 400000):
        result = shell(f"head -c {size} /dev/urandom", timeout=60, context=context)
        assert outcome.shell_exit(result)[0] == 0
        assert len(result.encode()) <= context.max_tool_result_inline_bytes
        assert _marker(result)


def test_merged_streams_under_a_long_spill_path_fit_the_inline_limit(tmp_path, monkeypatch):
    deep = tmp_path / ("d" * 200) / ("e" * 60)
    monkeypatch.setattr(paths, "tool_results_dir", lambda chat=None: deep)
    context = ToolContext(cwd=tmp_path)
    result = shell(
        "head -c 400000 /dev/zero | tr '\\0' o; head -c 400000 /dev/zero | tr '\\0' e >&2; seq 1 50000",
        timeout=60, context=context,
    )
    assert len(result.encode()) <= context.max_tool_result_inline_bytes
    assert len(MARKER_RE.findall(result)) == 1
    assert outcome.shell_exit(result)[1].rstrip().endswith("50000")


def test_the_spill_file_holds_the_full_raw_output(tmp_path):
    context = ToolContext(cwd=tmp_path)
    result = shell(MB_COMMAND, timeout=60, context=context)
    spill = Path(_marker(result)["path"])
    assert spill.read_bytes() == MB_OUTPUT
    # The result itself has the escape codes stripped; the file keeps them.
    assert "\x1b[" not in result


def test_read_with_start_byte_reaches_any_byte_of_the_spill_file(tmp_path):
    context = ToolContext(cwd=tmp_path)
    result = shell(MB_COMMAND, timeout=60, context=context)
    spill = _marker(result)["path"]
    middle = MB_OUTPUT.index(b"MIDDLE_TOKEN")
    for offset, expected in ((middle, "MIDDLE_TOKEN"), (len(MB_OUTPUT) - len(b"LAST_LINE\n"), "LAST_LINE"),
                             (0, "FIRST_LINE")):
        read = fs.fs_read(file_path=spill, range={"start_byte": offset}, context=context)
        assert expected in read


def test_output_under_the_budget_is_whole_and_writes_no_file(tmp_path):
    context = ToolContext(cwd=tmp_path)
    spill_dir = paths.tool_results_dir()
    before = set(spill_dir.glob("shell-*"))
    result = shell("printf 'short\\n'", timeout=30, context=context)
    assert "short" in result
    assert "truncated" not in result
    assert set(spill_dir.glob("shell-*")) == before



def test_output_between_the_budget_and_the_cap_still_names_a_file_with_all_of_it(tmp_path):
    # 20 kB fits the in-memory cap but not an 8 kB inline limit: the file is
    # written when the result is cut.
    context = ToolContext(cwd=tmp_path, max_tool_result_inline_bytes=8192)
    result = shell("head -c 20000 /dev/zero | tr '\\0' z; printf END", timeout=30, context=context)
    marker = _marker(result)
    assert Path(marker["path"]).read_bytes() == b"z" * 20000 + b"END"
    assert outcome.shell_exit(result)[1].rstrip().endswith("END")


def test_a_background_job_reports_head_and_tail_of_new_output_and_spills_it_whole(tmp_path):
    context = ToolContext(cwd=tmp_path)
    gate = tmp_path / "gate"
    started = shell(
        "printf 'EARLY\\n'; while [ ! -e gate ]; do sleep 0.01; done; " + MB_COMMAND,
        timeout=1, context=context,
    )
    assert outcome.shell_exit(started) is None
    handle = started.split("handle ", 1)[1].split(",", 1)[0]
    gate.touch()
    finished = shell(action="wait", handle=handle, timeout=60, context=context)

    assert "EARLY" not in finished  # delivered already
    assert "FIRST_LINE" in finished and "LAST_LINE" in finished
    marker = _marker(finished)
    early = len(b"EARLY\n")
    assert int(marker["total"]) == early + len(MB_OUTPUT)
    assert int(marker["first"]) > early
    assert Path(marker["path"]).read_bytes() == b"EARLY\n" + MB_OUTPUT


def test_a_poll_of_a_running_job_cuts_new_output_the_same_way(tmp_path):
    context = ToolContext(cwd=tmp_path)
    gate = tmp_path / "gate"
    started = shell(
        MB_COMMAND + "; while [ ! -e gate ]; do sleep 0.01; done", timeout=1, context=context,
    )
    handle = started.split("handle ", 1)[1].split(",", 1)[0]
    seen = started
    deadline = time.monotonic() + 30
    while "LAST_LINE" not in seen:
        assert time.monotonic() < deadline
        seen += shell(action="poll", handle=handle, context=context)
    marker = _marker(seen)
    assert Path(marker["path"]).read_bytes().startswith(MB_OUTPUT[: int(marker["stop"])])
    gate.touch()
    shell(action="kill", handle=handle, context=context)


def test_capture_reads_any_range_back_exactly(tmp_path):
    rng = random.Random(7)
    data = bytes(rng.randrange(256) for _ in range(50000))
    capture = _StreamCapture(4096, tmp_path / "s.log")
    at = 0
    while at < len(data):
        step = rng.randrange(1, 3000)
        capture.feed(data[at:at + step])
        at += step
    capture.close()
    assert (tmp_path / "s.log").read_bytes() == data
    for _ in range(200):
        a = rng.randrange(len(data))
        b = rng.randrange(a, len(data) + 1)
        assert capture.read(a, b) == data[a:b]


def test_excerpt_splits_on_character_boundaries(tmp_path):
    text = "é" * 5000  # two bytes each
    capture = _StreamCapture(1000, tmp_path / "u.log")
    capture.feed(text.encode())
    excerpt = capture.excerpt(0, 101)
    excerpt.head.decode()
    excerpt.tail.decode()
    first, stop = excerpt.omitted
    assert excerpt.head == text.encode()[:first]
    assert excerpt.tail == text.encode()[stop:]
