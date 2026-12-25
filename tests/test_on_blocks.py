"""`on EVENT "PATTERN" { ... }`: how a jsrc reads one, and which handler runs."""

from __future__ import annotations

import pytest
from turn_driver import config

from js import events, setcmd, settings_save
from js.repl_commands import run_rc_commands
from js.repl_state import ReplState

BLOCK = """\
on ^error "*content*filter*" {
    # Don't stop at this }, nor at this {
    first one; second ${#two}
    exec awk '{ print $1; print $2 }' it\\;s {
    } ;
    on turn_end { third; fourth }
}
"""


def _table(*lines: str) -> tuple[events.EventHooks, list[str]]:
    """An `on` table with ``lines`` registered, and the commands its handlers ran."""
    ran: list[str] = []
    hooks = events.EventHooks(lambda hook, emission: ran.append(hook.handler) or events.EventHandlerResult(hook))
    for line in lines:
        assert setcmd.on_command(hooks, line).error is None
    return hooks, ran


def test_a_jsrc_block_holds_commands_and_the_lines_after_it_run(tmp_path):
    jsrc = tmp_path / "jsrc"
    jsrc.write_text(BLOCK + "alias x stats\non turn_end { stats\n", encoding="utf-8")
    state = ReplState()

    errors = run_rc_commands(state, config(tmp_path), [jsrc])

    assert len(errors) == 1 and f"{jsrc}:9" in errors[0]  # the block nothing closes, by the line it opens on
    assert state.aliases == {"x": "stats"}
    ran: list[str] = []
    state.events.set_dispatcher(lambda hook, emission: ran.append(hook.handler) or events.EventHandlerResult(hook))
    state.events.emit("error", error="stopped by our CONTENT\nmanagement (content_filter)")
    assert ran == ["first one", "second ${#two}", "exec awk '{ print $1; print $2 }' it;s {\n    }",
                   "on turn_end { third; fourth }"]
    # What /on lists and /save writes is the same handler again, and is not written twice.
    [line] = setcmd.event_lines(state.events)
    assert setcmd.event_lines(_table(line.removeprefix("on "))[0]) == [line]
    assert settings_save.save_settings(tmp_path / "settings.json", jsrc, {}, keys=(), extra_lines=[line]).lines == 0


@pytest.mark.parametrize("text, ran", [
    ("the content was filtered", ["every", "longest"]),
    ("other content", ["every", "short"]),
    ("a[b] x", ["every", "brackets"]),
    ("nothing of it", ["every"]),
])
def test_of_the_patterns_that_fit_only_the_best_runs(text, ran):
    hooks, commands = _table("error every", 'error "*content*" replaced', 'error "*CONTENT*filter*" longest',
                             'error "*content*" short', 'error "z*content*" longer but does not fit', 'error "a[b]*" brackets')

    hooks.emit("error", error=text)

    assert commands == ran
