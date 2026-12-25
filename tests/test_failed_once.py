"""A place that fails reports its error the first time only, and a trace
that fails a write is dropped without breaking the writer."""

from __future__ import annotations

import pytest

from js import debug_trace, output, setting_layers


class _Broken:
    name = "/broken.log"
    closed = False

    def write(self, text):
        raise OSError(28, "No space left on device")

    def flush(self):
        raise OSError(28, "No space left on device")

    def close(self):
        self.closed = True


class _Notices:
    def __init__(self):
        self.lines = []

    def emit(self, event):
        if event.name == "notice":
            self.lines.append(dict(event.fields)["fields"]["error"])


@pytest.fixture
def notices():
    sink = _Notices()
    with output.using_sink(sink):
        yield sink.lines


def test_failed_once_reports_each_place_once(notices):
    output.failed_once("here", ValueError("first failure"))
    output.failed_once("here", ValueError("b"))
    output.failed_once("there", ValueError("c"))
    assert len(notices) == 2
    assert "first failure" in notices[0]


def test_a_bad_environment_value_is_reported_once_however_often_the_settings_are_read(notices):
    for _ in range(3):
        setting_layers.apply_env_overrides({}, {"JS_SHELL_WAIT": "abc", "JS_FETCH_TIMEOUT": "q"})
    assert len(notices) == 2


def test_debug_trace_that_fails_a_write_stops_and_reports_once(notices, tmp_path):
    sink = debug_trace.DebugTraceSink(tmp_path / "trace.log")
    sink.write("one\n")
    good, sink._file = sink._file, _Broken()
    sink.write("two\n")
    sink.write("three\n")
    sink.close()
    good.close()
    assert len(notices) == 1 and "/broken.log" in notices[0]
    assert (tmp_path / "trace.log").read_text() == "one\n"


def test_debug_trace_that_does_not_open_is_reported_and_left_out(notices, tmp_path):
    assert debug_trace.open_trace(tmp_path) is None
    assert debug_trace.open_trace(None) is None
    assert len(notices) == 1
