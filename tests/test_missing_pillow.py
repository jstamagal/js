"""Without Pillow, browser_probe raises one error, not a traceback, and\nthe terminal's screenshot, drawn by the terminal engine, works."""

import builtins
import shlex
import sys

import pytest

from js.toolkit import browser, terminal
from js.toolkit.core import ToolContext


def without_pillow(monkeypatch):
    original = builtins.__import__

    def without_optional(name, *args, **kwargs):
        if name.split(".")[0] == "PIL":
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_optional)


def test_a_screenshot_needs_no_pillow(monkeypatch, tmp_path):
    context = ToolContext(cwd=tmp_path)
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote('import time; time.sleep(60)')}"
    try:
        terminal.ptyd("start", command=command, timeout_ms=0, context=context)
        without_pillow(monkeypatch)
        result = terminal.ptyd("screenshot", path=str(tmp_path / "screen.png"), context=context)
    finally:
        monkeypatch.undo()
        terminal.close_terminal_sessions(context)

    assert not result.startswith("ERROR"), result
    assert (tmp_path / "screen.png").read_bytes().startswith(b"\x89PNG")


def test_browser_frame_metrics_report_their_install_extra(monkeypatch):
    without_pillow(monkeypatch)
    with pytest.raises(RuntimeError):
        browser._frame_metrics(b"")
