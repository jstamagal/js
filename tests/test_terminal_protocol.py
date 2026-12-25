"""What a program in a terminal sees: the bytes keys and text send,
answers to its terminal queries, and its output through control sequences."""

import re
import shlex
import sys

import pytest

from js.toolkit.core import ToolContext
from js.toolkit.terminal import close_terminal_sessions, ptyd

pytestmark = pytest.mark.usefixtures("either_engine")


def _python(script):
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"


def _run_output(tmp_path, output):
    context = ToolContext(cwd=tmp_path)
    script = f"import sys, time; sys.stdout.write({output!r}); sys.stdout.flush(); time.sleep(5)"
    try:
        return ptyd("start", command=_python(script), until={"quiet_ms": 200}, context=context)
    finally:
        close_terminal_sessions(context)


@pytest.mark.parametrize("sequence", ["\x1b[?4m", "\x1b[?6n", "\x1b[?1A", "\x1b[?9999z"])
def test_private_csi_preserves_following_output(tmp_path, sequence):
    assert "AFTER" in _run_output(tmp_path, sequence + "AFTER")


def test_coloured_text_reads_as_text_and_names_its_colour(tmp_path):
    screen = _run_output(tmp_path, "\x1b[31mRED\x1b[0m and the plain text after it")
    assert "RED and the plain text after it" in screen
    assert re.search(r"\bred\b", screen)


# The raw-mode program prints every chunk it reads as hex.
_ECHO_HEX = ("import os,tty; tty.setraw(0); os.write(1,b'READY')\n"
             "while True:\n data=os.read(0,1024); os.write(1,b'\\r\\nGOT:'+data.hex().encode())")


def _received(screen):
    """The bytes the screen's rows say the program read."""
    return b"".join(bytes.fromhex(chunk) for chunk in re.findall(r"GOT:([0-9a-f]+)$", screen, re.M))


@pytest.mark.parametrize("key,expected", [
    *[(f"ctrl-{chr(letter)}", bytes([letter - 96])) for letter in range(97, 123) if chr(letter) not in "im"],
    # Ghostty keeps these apart from Tab and Enter, as fixterms and Kitty do.
    ("ctrl-i", b"\x1b[105;5u"),
    ("ctrl-m", b"\x1b[109;5u"),
    ("tab", b"\t"),
    ("enter", b"\r"),
    ("CTRL-R", b"\x12"),
    ("ctrl-R", b"\x12"),
    ("alt-x", b"\x1bx"),
    ("alt-X", b"\x1bX"),
    ("alt-enter", b"\x1b\r"),
    ("alt-left", b"\x1b[1;3D"),
    ("shift-tab", b"\x1b[Z"),
    ("f5", b"\x1b[15~"),
    (",", b","),
    ("space", b" "),
])
def test_key_chords_reach_actual_pty(tmp_path, key, expected):
    context = ToolContext(cwd=tmp_path)
    try:
        assert "READY" in ptyd("start", command=_python(_ECHO_HEX), until={"regex": "READY"},
                                           context=context)
        sent = ptyd("do", actions=[{"key": key}], view="full", until={"regex": "GOT:"}, context=context)
        assert _received(sent) == expected
    finally:
        close_terminal_sessions(context)


def test_literal_text_precedes_keys_without_interpreting_commas(tmp_path):
    context = ToolContext(cwd=tmp_path)
    text = "echo a, b,enter,ctrl-r,comma"
    try:
        ptyd("start", command=_python(_ECHO_HEX), until={"regex": "READY"}, context=context)
        sent = ptyd("do", actions=[{"text": text}, {"key": "enter"}], view="full", until={"regex": r"GOT:\w*0d$"},
                                context=context)
        assert _received(sent) == text.encode() + b"\r"
    finally:
        close_terminal_sessions(context)


def test_an_unknown_key_is_an_error_and_sends_nothing(tmp_path):
    context = ToolContext(cwd=tmp_path)
    try:
        ptyd("start", command=_python(_ECHO_HEX), until={"regex": "READY"}, context=context)
        refused = ptyd("do", actions=[{"text": "typed"}, {"key": "ctrl-banana"}], context=context)
        assert refused.startswith("ERROR:")
        assert "banana" in refused
        looked = ptyd("do", until={"quiet_ms": 200}, view="full", context=context)
        assert "GOT:" not in looked
    finally:
        close_terminal_sessions(context)


def test_cursor_keys_follow_application_cursor_mode(tmp_path):
    context = ToolContext(cwd=tmp_path)
    script = "import sys; sys.stdout.write('\\x1b[?1h'); sys.stdout.flush()\n" + _ECHO_HEX
    try:
        ptyd("start", command=_python(script), until={"regex": "READY"}, context=context)
        sent = ptyd("do", actions=[{"keys": ["up", "left"]}], view="full", until={"regex": "GOT:1b4f44"}, context=context)
        assert _received(sent) == b"\x1bOA\x1bOD"
    finally:
        close_terminal_sessions(context)


@pytest.mark.parametrize("name,query", [
    ("DA1", "\x1b[c"), ("CPR", "\x1b[6n"), ("DSR", "\x1b[5n"), ("XTVERSION", "\x1b[>0q"),
    ("OSC11", "\x1b]11;?\x1b\\"), ("DECRQM", "\x1b[?2026$p"), ("KITTY", "\x1b[?u"),
])
def test_queries_get_answers(tmp_path, either_engine, name, query):
    if name == "KITTY" and either_engine != "js-term":
        pytest.skip("pyte has no kitty keyboard, and says so by its silence")
    context = ToolContext(cwd=tmp_path)
    script = (
        "import os,select,tty; tty.setraw(0); "
        f"os.write(1, {query.encode()!r}); "
        "ready=select.select([0],[],[],2)[0]; "
        "os.write(1, b'\\r\\nANSWERED' if ready and os.read(0,1024) else b'\\r\\nSILENT')"
    )
    try:
        screen = ptyd("start", command=_python(script), until={"regex": "ANSWERED|SILENT"},
                                  context=context)
        assert re.search(r"│ANSWERED$", screen, re.M), name
    finally:
        close_terminal_sessions(context)
