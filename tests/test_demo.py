"""The demo draws samples through the code a chat draws with, in the theme
and settings in force: in a window of the REPL screen that a changed /fset
redraws and `q` closes, and printed by `js demo`."""

from __future__ import annotations

import asyncio
import re

import pytest
from repl_driver import run_async, run_on_screen

from js import (
    demo,
    demo_cli,
    fset,
    keys,
    messages as msgs,
    screen,
    screen_scrollback,
    settings,
)
from js.config import from_env
from js.toolkit import subagents
from js.toolkit.tool_screen import stock_tools, tool_output

SGR = re.compile(r"\x1b\[[0-9;]*m")


def _render(*groups: str, **values) -> tuple[str, demo.Stage]:
    live = settings.seed_defaults()
    for key, value in values.items():
        live[key] = value
    fset.bind_settings(live)
    return demo.render(groups, live, columns=100)


def test_each_look_is_drawn_as_itself_whatever_the_operators_own_is():
    alone, _stage = _render("tools")
    settings.bind_screen_settings({"DEBUG": True})
    assert _render("tools")[0] == alone


def test_a_display_setting_is_listed_with_its_value():
    text, _stage = _render("colors", SHELL_LIVE_LINES_MAX=7)

    [row] = [line for line in SGR.sub("", text).split("\n") if "SHELL_LIVE_LINES_MAX" in line]
    assert re.search(r"\b7\b", row)


def test_each_sample_result_reads_as_its_tool_reads_a_result():
    for tool in stock_tools():
        _args, result = demo.tool_call(tool)
        shown = tool_output(tool.name, result)
        kind = tool.presentation.result
        if kind == "file":
            assert shown.read is not None, tool.name
        elif kind == "diff":
            assert shown.diff is not None, tool.name


def test_a_killed_command_draws_as_failed():
    shown = tool_output("shell", demo.shell_result("", exit_code=-9))

    assert shown.failed


def test_the_demo_draws_in_the_colours_in_force():
    fset.set_entry("COLOR_ERROR", "#123456")

    text, _stage = _render("tools")

    assert "38;2;18;52;86m" in text


def test_a_group_name_picks_its_group_and_an_unknown_one_is_refused():
    assert demo.parse_groups([]) == (list(demo.GROUPS), None)
    groups, refused = demo.parse_groups(["colors", "tools"])
    assert sorted(groups) == ["colors", "tools"] and refused is None
    # COLOUR is COLOR in a name typed.
    assert demo.parse_groups(["Colours"]) == (["colors"], None)
    assert demo.parse_groups(["tools", "all"]) == (list(demo.GROUPS), None)
    groups, refused = demo.parse_groups(["nope"])
    assert groups == [] and refused.message is msgs.DEMO_UNKNOWN_GROUP


def test_a_demo_scrollback_keeps_every_line_and_clears():
    scrollback = screen_scrollback.Scrollback()
    scrollback.lines_max = 0
    fset.bind_settings(settings.seed_defaults())
    lines = int(fset.setting_value("SCROLLBACK_LINES_MAX")) + 10
    scrollback.append("".join(f"{n}\n" for n in range(lines)))
    scrollback.flush()
    assert scrollback.text.startswith("0\n")
    span = scrollback.exchange("open\n")
    span.close("folded\n", "whole\n")

    scrollback.clear()

    assert scrollback.text == ""
    assert not scrollback.toggle_all()


def test_js_demo_keeps_its_colours_in_a_file_and_drops_them_in_a_pipe(tmp_path, capsys):
    path = tmp_path / "demo.ansi"

    assert demo_cli.main(["colors", "--width", "90", "--output", str(path)]) == 0
    assert "\x1b[38;2;" in path.read_text(encoding="utf-8")

    assert demo_cli.main(["colors"]) == 0
    printed = capsys.readouterr().out
    assert "COLOR_ERROR" in printed and "\x1b[" not in printed


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_split_sample_renders_at_low_window_limits(limit):
    text, _stage = _render("chrome", WINDOW_MAX=limit)

    # No sample window is missing: as many rows as with room for all of them.
    assert text.count("\n") == _render("chrome")[0].count("\n")


def test_js_demo_prints_every_group_without_interactive_controls(capsys):
    assert demo_cli.main([]) == 0
    assert capsys.readouterr().out.strip()

    # The notices are samples of every message, these hints too.
    assert demo_cli.main([group for group in demo.GROUPS if group != "notices"]) == 0
    printed = " ".join(capsys.readouterr().out.split())
    assert " ".join(msgs.DEMO_HINT.words().split()) not in printed
    fold_key = screen_scrollback.fold_key_name(keys.default_keymap())
    assert msgs.FOLD_HINT_EXPAND.words(key=fold_key) not in printed


@pytest.mark.parametrize("destination", [".", "missing/demo.ansi", "~js-no-such-user/demo.ansi"])
def test_js_demo_reports_invalid_output_paths(tmp_path, monkeypatch, capsys, destination):
    monkeypatch.chdir(tmp_path)

    assert demo_cli.main(["colors", "--output", destination]) == 2

    captured = capsys.readouterr()
    assert not captured.out
    assert destination in captured.err


def test_js_demo_draws_in_the_theme_it_is_given(tmp_path):
    plain, themed = tmp_path / "plain.ansi", tmp_path / "themed.ansi"
    theme = fset.themes()[0]

    demo_cli.main(["colors", "--output", str(plain)])
    demo_cli.main(["colors", "--theme", theme, "--output", str(themed)])

    assert plain.read_text(encoding="utf-8") != themed.read_text(encoding="utf-8")


def test_js_demo_refuses_an_unknown_group():
    with pytest.raises(SystemExit) as stopped:
        demo_cli.main(["nope"])
    assert stopped.value.code == 2


def _text(scrollback: screen_scrollback.Scrollback) -> str:
    scrollback.flush()
    return SGR.sub("", scrollback.text)


async def _until(check, timeout: float = 20.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


def test_demo_opens_a_window_a_changed_fset_redraws_and_q_closes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    seen: dict = {}

    async def script(on_line):
        windows = subagents.window_opener.get().__self__

        def view():
            return next((windows.windows.view(n) for n in windows.windows.numbers()
                         if isinstance(windows.windows.view(n).owner, demo.DemoWindow)), None)

        def row(name: str) -> str:
            shown = view()
            text = _text(shown.scrollback) if shown is not None else ""
            return next((line for line in text.split("\n") if re.search(rf"\b{name}\b", line)), "")

        await on_line("/demo colors")
        await _until(lambda: bool(row("COLOR_ERROR")))
        seen["current"] = windows.windows.current == view().number
        seen["before"] = row("COLOR_ERROR")

        await on_line("/fset COLOR_ERROR 09")
        await _until(lambda: fset.hex_for("PALETTE_09") in row("COLOR_ERROR"))
        seen["after"] = row("COLOR_ERROR")

        await on_line("/window agent explore")
        seen["runs no agent"] = view().owner.agent == ""
        # The window list names it and counts no agent for it.
        await on_line("/window list")
        listed = next(row for row in windows.rows() if row["number"] == view().number)
        seen["listed"] = listed["who"] == view().owner.who() and listed["kind"] == ""
        number = view().number
        await on_line("q")
        await _until(lambda: view() is None)
        seen["closed"] = number not in windows.windows.numbers()

    run_async(monkeypatch, from_env(), script)

    assert seen["current"] and seen["closed"] and seen["runs no agent"] and seen["listed"]
    assert seen["before"] != seen["after"]


def test_the_demo_is_on_screen_from_its_first_line_with_the_status_bar(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    async def script(screen):
        await screen.enter("/demo colors")
        await _until(lambda: isinstance(screen.session.windows.on_screen(), demo.DemoWindow))
        assert screen.status()
        window = screen.windows.view(screen.windows.current).window
        await _until(lambda: window.lines[:1] == [0] and window.scrollback.line_count > len(window.lines))

    run_on_screen(monkeypatch, from_env(), script)


def test_a_key_typed_while_a_sample_is_painted_goes_to_the_real_screen():
    """The samples are painted on a worker thread; the thread that reads the
    keys looks up the app they are for in its own session meanwhile."""
    import threading

    from prompt_toolkit.application import Application
    from prompt_toolkit.application.current import get_app, set_app
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.layout import FormattedTextControl, Layout, Window

    painting, looked = threading.Event(), threading.Event()

    def text() -> str:
        painting.set()
        looked.wait(5)
        return f"painted by {get_app() is sample}"

    def app(content: str | object) -> Application:
        return Application(layout=Layout(Window(FormattedTextControl(content))), input=DummyInput(),
                           output=screen.FixedOutput(40, 3))

    sample, real = app(text), app("")

    async def keys() -> tuple[bool, str]:
        with set_app(real):
            drawn = asyncio.create_task(asyncio.to_thread(screen.snapshot, sample))
            await asyncio.to_thread(painting.wait, 5)
            found = get_app() is real
            looked.set()
            return found, fset.plain(await drawn)

    found, drawn = asyncio.run(keys())
    assert found and "painted by True" in drawn
