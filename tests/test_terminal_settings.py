from types import SimpleNamespace

from js import turn_settings
from js.toolkit.core import ToolContext
from js.toolkit.terminal import close_terminal_sessions, ptyd


def test_terminal_setting_can_filter_inherited_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_TERMINAL_TEST", "inherited")
    context = ToolContext(cwd=tmp_path)
    turn_settings.install(context, SimpleNamespace(**turn_settings.project({"TERMINAL_ENVIRONMENT_INHERIT": False})))
    try:
        result = ptyd(
            action="start", command='printf "%s\\n" "${JS_TERMINAL_TEST-filtered}"', until={"exit": True},
            context=context,
        )
        # The command holds "filtered" too: the screen's row ends with it.
        assert any(line.endswith("filtered") for line in result.splitlines()) and "inherited" not in result
    finally:
        close_terminal_sessions(context)


def test_the_terminal_describes_itself_whatever_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default")
    context = ToolContext(cwd=tmp_path, terminal_cols=50, terminal_rows=12)
    try:
        result = ptyd(
            action="start", command='echo "$TERM ${TMUX-none} $COLUMNS $LINES $(stty size)"', until={"exit": True},
            context=context,
        )
        assert "xterm-256color none 50 12 12 50" in result
    finally:
        close_terminal_sessions(context)
