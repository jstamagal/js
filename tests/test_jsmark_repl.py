"""REPL Mark's cells (bench/jsmark/jsmark/marks/repl.py): every case runs
idle in one of them, and each job of a run in a process of its own."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bench" / "jsmark"))

from jsmark import score, terminal  # noqa: E402
from jsmark.marks import repl  # noqa: E402


def test_every_case_is_in_one_cell_of_each_of_its_conditions():
    cases = repl.all_cases({**repl.surface(), "files": "/S/files"})
    cells = repl._cells(SimpleNamespace(conditions=score.CONDITIONS))
    for case in cases:
        assert "idle" in case.conditions
        for condition in score.CONDITIONS:
            holds = [name for name, of, has in cells if of == condition and has(case)]
            assert len(holds) == 1, case.id
    tests = {case.test for case in cases}
    for condition in score.CONDITIONS:            # a test is scored only with all three
        assert {case.test for case in cases if condition in case.conditions} == tests


def test_jobs_run_side_by_side_and_answer_in_order():
    def job(n: int):
        time.sleep(0.3 - n / 10)
        return n, os.getpid()

    started = time.monotonic()
    out = repl.side_by_side([lambda n=n: job(n) for n in range(3)])
    assert [n for n, _pid in out] == [0, 1, 2]
    assert len({pid for _n, pid in out} | {os.getpid()}) == 4
    assert time.monotonic() - started < 0.55


def test_a_job_that_dies_ends_the_others(tmp_path):
    def dies():
        time.sleep(0.5)
        os._exit(1)

    def long():
        try:
            time.sleep(30)
        finally:
            (tmp_path / "closed").write_text("its js is closed")

    started = time.monotonic()
    with pytest.raises(EOFError):
        repl.side_by_side([dies, long])
    assert time.monotonic() - started < 10 and (tmp_path / "closed").exists()


def test_the_screen_reads_as_pyte_does_and_through_half_a_wide_character():
    import random

    import pyte

    draw = random.Random(3)
    ours, theirs = terminal.Screen(30, 8), pyte.Screen(30, 8)
    stream = pyte.ByteStream(theirs)
    pieces = ["plain text ", "\x1b[2J", "\x1b[3;5H", "\r\n", "\x1b[K", "\x1b[31mred\x1b[0m", "\x1b[2L", "\x1b[1;1H", "é·❯ ",
              "\x1b[5P", "x" * 40, "\x1b[2M", "\x1b[8;1H\n"]
    for step in range(400):
        data = draw.choice(pieces).encode()
        ours.feed(data)
        stream.feed(data)
        if step % 7 == 0:
            ours.resize(size := draw.choice((20, 30, 45)), 8)
            theirs.resize(8, size)
        if step % 3 == 0:
            assert ours.lines == theirs.display
    ours = terminal.Screen(10, 2)
    ours.feed("ab漢字cd".encode())
    assert ours.lines[0] == "ab漢字cd  "
    ours.feed(b"\x1b[1;3Hx")
    assert ours.lines[0] == "abx 字cd  "
