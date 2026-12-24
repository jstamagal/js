"""The keys file: named actions, their default keys, remapping and its errors,
and the table that turns a keymap into prompt_toolkit bindings."""

from __future__ import annotations

from prompt_toolkit.application import Application
from prompt_toolkit.input import DummyInput
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_bindings import _parse_key
from prompt_toolkit.output import DummyOutput

from js import keys, screen, screen_scrollback

# The keys the screen answered to before the keys file existed, with
# Ctrl-R moved to history_search, fold_toggle on Ctrl-O, and Ctrl-W then
# a digit showing that window; the other fold keys are Alt with a key.
DEFAULTS = {
    "submit": (("enter",),),
    "history_search": (("c-r",),),
    "ex_open": ((":",),),
    "ex_run": (("enter",),),
    "ex_cancel": (("escape",),),
    "interrupt": (("c-c",),),
    "cancel_turn": (("escape",),),
    "eof": (("c-d",),),
    "suspend": (("c-z",),),
    "fold_toggle": (("c-o",),),
    "fold_previous": (("escape", "up"),),
    "fold_next": (("escape", "down"),),
    "fold_all": (("escape", "o"),),
    "redraw": (("c-l",),),
    "scroll_up": (("pageup",),),
    "scroll_down": (("pagedown",),),
    "complete": (("tab",),),
    **{f"window_{n}": (("c-w", str(n)),) for n in range(1, 10)},
    "window_focus_next": (("c-w", "w"), ("c-w", "c-w")),
    "window_next": (("c-w", "n"),),
    "window_previous": (("c-w", "p"),),
    "window_back": (("c-w", "b"),),
    "window_active": (("c-w", "+"),),
    "window_up": (("c-w", "u"),),
    "window_goto": (("c-w", "g"),),
    "window_list": (("c-w", "l"),),
    "window_keys": (("c-w", "?"),),
    "window_hide": (("c-w", "h"),),
    "window_kill": (("c-w", "k"),),
    "agents": (("c-w", "a"),),
}


def _parse(text: str):
    return keys.parse(text, "/k")


def test_the_defaults_are_the_screens_keys():
    assert keys.default_keymap() == DEFAULTS


def test_an_empty_or_comment_only_file_gives_the_defaults():
    keymap, errors = _parse("# my keys\n\n   \n")

    assert keymap == DEFAULTS
    assert errors == []


def test_a_missing_file_gives_the_defaults(tmp_path):
    assert keys.load(tmp_path / "keys") == (DEFAULTS, [])


def test_bind_adds_a_key_to_an_action():
    keymap, errors = _parse("bind c-f history_search\n")

    assert errors == []
    assert keymap["history_search"] == (("c-r",), ("c-f",))


def test_bind_takes_the_key_off_another_action_in_the_same_place():
    keymap, errors = _parse("bind c-r fold_toggle\n")

    assert errors == []
    assert keymap["fold_toggle"] == (("c-o",), ("c-r",))
    assert keymap["history_search"] == ()


def test_bind_leaves_an_action_that_fires_elsewhere_alone():
    # ex_cancel fires in the ex line, submit on the input line.
    keymap, _ = _parse("bind enter ex_cancel\n")

    assert keymap["submit"] == (("enter",),)
    assert keymap["ex_run"] == ()
    assert ("enter",) in keymap["ex_cancel"]


def test_a_key_alias_is_the_same_key():
    # c-m is prompt_toolkit's name for enter; redraw fires everywhere.
    keymap, _ = _parse("bind c-m redraw\n")

    assert keymap["submit"] == ()
    assert keymap["ex_run"] == ()
    assert keymap["redraw"] == (("c-l",), ("c-m",))


def test_bind_takes_a_key_sequence():
    keymap, errors = _parse("bind escape r redraw\n")

    assert errors == []
    assert ("escape", "r") in keymap["redraw"]
    assert keymap["ex_cancel"] == (("escape",),)


def test_unbind_takes_a_key_off_every_action():
    keymap, errors = _parse("unbind enter\nunbind c-z\n")

    assert errors == []
    assert keymap["submit"] == keymap["ex_run"] == keymap["suspend"] == ()


def test_a_trailing_comment_and_a_leading_slash_are_allowed():
    keymap, errors = _parse("/bind c-f history_search   # search on c-f too\n")

    assert errors == []
    assert ("c-f",) in keymap["history_search"]


def test_each_bad_line_is_one_error_naming_its_line_and_is_skipped():
    text = "\n".join([
        "bind c-f history_search",
        "bind ctrl-q redraw",
        "bind c-q no_such_action",
        "rebind c-q redraw",
        "bind redraw",
        "unbind",
        "bind c-g redraw",
    ])

    keymap, errors = _parse(text)

    assert [error.split(":")[:2] for error in errors] == [
        ["/k", "2"], ["/k", "3"], ["/k", "4"], ["/k", "5"], ["/k", "6"],
    ]
    assert all("\n" not in error for error in errors)
    assert ("c-f",) in keymap["history_search"]
    assert ("c-g",) in keymap["redraw"]
    assert not any(("c-q",) in seqs for seqs in keymap.values())


def test_key_names_are_prompt_toolkits():
    for good in ("c-r", "escape", "enter", "tab", "pageup", "f5", "space", "x", ":", "s-tab"):
        assert keys.key_error(good) is None, good
    for bad in ("ctrl-r", "C-r", "esc", "", "f99"):
        assert keys.key_error(bad) is not None, bad


def test_an_unreadable_file_is_one_error_and_the_defaults(tmp_path):
    path = tmp_path / "keys"
    path.write_bytes(b"\xff\xfe bind")

    keymap, errors = keys.load(path)

    assert keymap == DEFAULTS
    assert len(errors) == 1


def test_keys_file_setting_names_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    assert keys.keys_file({}) == tmp_path / ".js" / "etc" / "keybindings"
    assert keys.keys_file({"KEYBINDS_FILE": "~/elsewhere/keys"}) == tmp_path / "elsewhere" / "keys"


def _bound(kb: KeyBindings) -> dict[str, set[tuple]]:
    table: dict[str, set[tuple]] = {}
    for binding in kb.bindings:
        table.setdefault(binding.handler.__name__, set()).add(tuple(binding.keys))
    return table


def _named(name: str):
    def handler(event) -> None:
        pass

    handler.__name__ = name
    return handler


def _expected(keymap) -> dict[str, set[tuple]]:
    return {name: {tuple(_parse_key(key) for key in seq) for seq in seqs}
            for name, seqs in keymap.items() if seqs}


def test_bind_actions_binds_every_key_of_every_action_to_its_handler():
    keymap, _ = _parse("bind c-f history_search\nunbind c-z\nbind escape r redraw\n")
    handlers = {action.name: screen.Handler(_named(action.name)) for action in keys.ACTIONS}
    kb = KeyBindings()

    screen.bind_actions(kb, keymap, handlers)

    assert _bound(kb) == _expected(keymap)


def test_bind_actions_carries_each_actions_filter_and_eager_flag():
    handlers = {"ex_cancel": screen.Handler(_named("ex_cancel"), False, eager=True)}
    kb = KeyBindings()

    screen.bind_actions(kb, {"ex_cancel": (("escape",),)}, handlers)

    [binding] = kb.bindings
    assert binding.eager()
    assert not binding.filter()


def test_the_screen_binds_the_history_search_keys():
    keymap, _ = _parse("bind c-f history_search\n")

    app, _ = screen.build_app(prompt="", history=None, completer=None,
                              on_line=lambda line: None, on_interrupt=lambda: False, on_eof=lambda: None,
                              keymap=keymap, application_factory=lambda **kwargs: Application(input=DummyInput(), output=DummyOutput(), **kwargs))

    for key in ("c-r", "c-f"):
        bound = app.key_bindings.get_bindings_for_keys((_parse_key(key),))
        assert [binding.handler for binding in bound] == [keys.history_search], key


def test_the_marked_block_names_the_toggle_key_and_the_first_other_the_keys_that_move_the_mark():
    scroll = screen_scrollback.Scrollback()
    scroll.toggle_key, scroll.choose_keys = screen_scrollback.fold_key_names(
        keys.parse("bind c-t fold_toggle\nunbind c-o\nunbind escape up\nbind c-up fold_previous\n", "/k")[0])
    first, second, third = scroll.reasoning(1), scroll.reasoning(1), scroll.reasoning(1)
    for block in (first, second, third):
        block.append("thinking")
        block.finish()

    def shown(block) -> str:
        return "\n".join(block.lines)

    assert scroll.step_mark(1)
    assert "Ctrl-T" in shown(first) and "Ctrl-T" not in shown(second)
    # The keys that move the mark are named once, by the first block that
    # named them, whichever other block the mark is on.
    assert "c-up" not in shown(second) and "c-up" not in shown(third)
    assert scroll.step_mark(1)
    assert "Ctrl-T" in shown(second) and "c-up" in shown(first) and "c-up" not in shown(third)


def test_pseudo_keys_are_not_bindable():
    for pseudo in ("<any>", "<sigint>", "<bracketed-paste>", "<ignore>", "<cursor-position-response>"):
        assert keys.key_error(pseudo) is not None, pseudo
    assert keys.key_error("c-f") is None
    keymap, error = keys.apply_line(keys.default_keymap(), "bind <any> redraw")
    assert error is not None
    assert keymap == keys.default_keymap()


def test_trailing_comment_is_dropped_even_after_a_lone_quote_key():
    for quote in ("'", '"'):
        keymap, error = keys.apply_line(keys.default_keymap(), f"bind {quote} redraw  # c")
        assert error is None, (quote, error)
        assert (quote,) in keymap["redraw"]


def test_a_first_word_hash_is_still_the_hash_key():
    keymap, error = keys.apply_line(keys.default_keymap(), "bind # redraw")
    assert error is None and ("#",) in keymap["redraw"]
    bound = keymap
    keymap, error = keys.apply_line(bound, "unbind #")
    assert error is None and ("#",) not in keymap["redraw"]
