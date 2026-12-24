"""The demo draws one of everything js draws, through the code a chat
draws with: every message, every stock tool at each TOOLS_DISPLAY level,
every colour, every display setting and every event the console draws; in
the theme and settings in force; in a window of the REPL screen that a
changed /fset redraws and `q` closes, and printed by `js demo`."""

from __future__ import annotations

import asyncio
import re

import pytest
from repl_driver import run_async

from js import (
    agents_view,
    console,
    demo,
    demo_cli,
    fset,
    messages as msgs,
    screen,
    screen_scrollback,
    settings,
)
from js.config import from_env
from js.toolkit import outcome, subagents
from js.toolkit.tool_screen import stock_tools, tool_output

SGR = re.compile(r"\x1b\[[0-9;]*m")


def _render(*groups: str, **values) -> tuple[str, demo.Stage]:
    live = settings.seed_defaults()
    for key, value in values.items():
        live[key] = value
    fset.bind_settings(live)
    return demo.render(groups, live, columns=100)


def test_every_message_entry_is_drawn_under_its_section():
    _text, stage = _render("notices")

    assert stage.drawn["entries"] == set(msgs.ENTRIES)
    placed = [name for _title, names in demo.message_sections() for name in names]
    assert sorted(placed) == sorted(msgs.ENTRIES)


def test_every_stock_tool_is_drawn_at_each_tools_display_level():
    _text, stage = _render("tools")

    names = {tool.name for tool in stock_tools()}
    for level in (1, 2, 3):
        assert stage.drawn[f"tools {level}"] == names


def test_the_tools_draw_a_call_of_each_outcome():
    _text, stage = _render("tools")

    assert stage.drawn["outcomes"] == {outcome.OK, outcome.NO, outcome.ERROR}


def test_the_chrome_draws_each_window_state_and_each_agents_pane_section():
    _text, stage = _render("chrome")

    assert stage.drawn["window kinds"] == {"running", "ended", "new"}
    assert stage.drawn["agent sections"] == {agents_view.NEEDS_YOU, agents_view.RUNNING, agents_view.FINISHED}


def test_the_groups_between_them_emit_every_event_the_console_draws():
    _text, stage = _render(*demo.GROUPS)

    drawn_by_console = {name.removeprefix("_on_") for name in dir(console.ConsoleSink) if name.startswith("_on_")}
    assert drawn_by_console <= stage.drawn["events"]


def test_every_colour_entry_and_palette_slot_is_drawn():
    _text, stage = _render("colors")

    slots = {fset.palette_name(slot) for slot in range(fset.PALETTE_SIZE)}
    assert stage.drawn["colours"] == {*fset.ROLES, fset.HOST_COLOR, *slots}


def test_every_display_setting_is_listed_with_its_value():
    text, _stage = _render("colors", TOOLS_PREVIEW_LINES=7)

    plain = SGR.sub("", text)
    for spec in settings.REGISTRY:
        if settings.is_display(spec.key):
            assert re.search(rf"\b{spec.key}\b", plain), spec.key
    assert re.search(r"\bTOOLS_PREVIEW_LINES\s+7\b", plain)


def test_each_sample_result_reads_as_its_tool_reads_a_result():
    for tool in stock_tools():
        args, result = demo.tool_call(tool)
        shown = tool_output(tool.name, result)
        kind = tool.presentation.result
        if kind == "command":
            assert not any(line.startswith("shell=") for line, _err in shown.lines), tool.name
        elif kind == "file":
            assert shown.read is not None, tool.name
        elif kind == "diff":
            assert shown.diff is not None, tool.name
        assert isinstance(args, dict), tool.name


def test_every_hand_picked_sample_names_a_stock_tool():
    assert set(demo.SAMPLES) <= {tool.name for tool in stock_tools()}


def test_a_killed_command_draws_as_failed():
    shown = tool_output("shell", demo.shell_result("", exit_code=-9))

    assert shown.failed


def test_the_demo_draws_in_the_colours_in_force():
    fset.set_entry("COLOR_ERROR", "#123456")

    text, _stage = _render("tools")

    assert "38;2;18;52;86m" in text


def _rgb(name: str) -> str:
    colour = fset.hex_for(name)
    return f"{int(colour[1:3], 16)};{int(colour[3:5], 16)};{int(colour[5:7], 16)}"


def test_the_status_bar_text_after_its_clock_is_in_the_bar_s_colours():
    fset.set_entry("COLOR_STATUS_TEXT", "#123456")

    text, _stage = _render("chrome")

    rows = text.split("\n")
    bar = next(row for row in rows if "]" in SGR.sub("", row) and "ctx" in SGR.sub("", row))
    after_clock = bar[bar.index("]") + 1:]
    assert f"38;2;{_rgb('COLOR_STATUS_TEXT')};48;2;{_rgb('COLOR_STATUS_BACKGROUND')}" in after_clock


def test_a_group_name_picks_its_group_and_an_unknown_one_is_refused():
    assert demo.parse_groups([]) == (list(demo.GROUPS), None)
    assert demo.parse_groups(["colors", "tools"]) == (["tools", "colors"], None)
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

    assert all(agent in SGR.sub("", text) for agent in ("explore", "review", "theme"))


def test_js_demo_prints_folded_details_without_interactive_controls(capsys):
    assert demo_cli.main([]) == 0

    printed = capsys.readouterr().out
    demos, catalog, samples = printed.partition(msgs.DEMO_ENTRIES.words(section=""))
    assert catalog and "a group name shows one group" in samples
    assert "a group name shows one group" not in demos
    assert "to expand" not in demos
    assert demos.count("The operator wants every row") == 3
    assert "test_demo.py::test_40 PASSED" in demos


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
            return next((line for line in text.split("\n") if line.startswith(f"███ {name} ")), "")

        await on_line("/demo colors")
        await _until(lambda: bool(row("COLOR_ERROR")))
        seen["current"] = windows.windows.current == view().number
        shown = view().scrollback
        seen["top"] = shown.cursor_row() < min(shown.line_count - 1, 40)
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

    assert seen["current"] and seen["top"] and seen["closed"] and seen["runs no agent"] and seen["listed"]
    assert seen["before"] != seen["after"]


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
