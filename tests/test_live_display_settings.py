"""A display setting changed with /set reaches what every running agent draws
next, at any depth; a setting an agent works by stays as the agent started
with it, and /set says so while subagents run."""

from __future__ import annotations

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest
import turn_driver
from test_runtime_offline_integration import offline_config

from js import (
    console,
    display,
    kernel_display,
    messages as msgs,
    persona,
    repl,
    repl_commands,
    runtime,
    settings,
    tool_display,
    turn_settings,
    turn_stream,
)
from js.toolkit import ToolContext, python_kernel, subagents
from js.toolkit.tool_screen import call_kind


def _repl(tmp_path):
    """A REPL's live state on the stock settings, its config, and the context
    of a subagent two levels down that started before any /set: it holds a
    copy of the settings its parent's turn had, as a started subagent does."""
    cfg = offline_config(tmp_path)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    state = repl.live_state(cfg, persona.load_configured_prompt_spec(cfg), live_settings=settings.seed_defaults())
    main = ToolContext(cwd=tmp_path)
    main.config = state.config_for_turn(cfg)
    turn_settings.install(main, main.config)
    context = main
    for agent in ("worker", "helper"):
        child = subagents._child_context(context, None, agent)
        child.config = replace(context.config, settings=copy.deepcopy(context.config.settings))
        turn_settings.install(child, child.config)
        context = child
    return state, cfg, context


def _set(state, cfg, line: str) -> None:
    assert repl_commands.handle_command(f"/set {line}", state, cfg)


def test_display_settings_set_in_the_repl_reach_a_subagent_already_running(tmp_path):
    state, cfg, child = _repl(tmp_path)
    drawn = console._tool_settings(child)
    assert python_kernel.resolve_verbosity(child) != "quiet"
    assert call_kind("jev", {"question": "q"}, drawn) != "quiet"

    _set(state, cfg, "KERNEL_VERBOSITY quiet")
    _set(state, cfg, "KERNEL_LINES_MAX 3")
    _set(state, cfg, "TOOLS_DISPLAY 0")
    _set(state, cfg, "TOOLS_PREVIEW_LINES 2")
    _set(state, cfg, 'TOOLS_QUIET ["jev"]')
    _set(state, cfg, 'SHELL_QUIET ["make"]')
    _set(state, cfg, "SHELL_LIVE_LINES_MAX 2")
    _set(state, cfg, "REASONING_DISPLAY 0")
    _set(state, cfg, "MARKDOWN off")

    assert python_kernel.resolve_verbosity(child) == "quiet"
    assert kernel_display.render_max_lines(child) == 3
    assert tool_display.tools_level(drawn) == 0
    assert tool_display.preview_lines(drawn) == 2
    assert call_kind("jev", {"question": "q"}, drawn) == "quiet"
    assert call_kind("shell", {"command": "make"}, drawn) == "quiet"
    assert display.setting(drawn, "SHELL_LIVE_LINES_MAX") == 2
    assert turn_stream.reasoning_level(drawn) == 0
    assert display.markdown_enabled(drawn) is False


def test_a_running_subagent_keeps_the_settings_it_works_by(tmp_path):
    state, cfg, child = _repl(tmp_path)
    before = child.shell_wait_seconds
    _set(state, cfg, f"SHELL_WAIT {before + 7}")
    assert child.shell_wait_seconds == before
    assert settings.display_value(console._tool_settings(child), "SHELL_WAIT") == before
    assert settings.reach("SHELL_WAIT") == settings.REACH_LATER_AGENTS


def test_the_per_call_verbosity_still_beats_the_operators(tmp_path):
    state, cfg, child = _repl(tmp_path)
    _set(state, cfg, "KERNEL_VERBOSITY quiet")
    assert python_kernel.resolve_verbosity(child, "verbose") == "verbose"


@pytest.mark.parametrize("operator", [True, False])
def test_a_turn_without_a_trace_override_traces_as_the_operator_says(tmp_path, monkeypatch, operator):
    banners: list = []
    monkeypatch.setattr(runtime, "_trace_banner", lambda *args: banners.append(args))
    settings.bind_screen_settings({"TRACE": operator})
    turn_driver.run(tmp_path, monkeypatch, turn_driver.registry(), [],
                    cfg=turn_driver.config(tmp_path, trace=not operator), trace=None)
    assert bool(banners) is operator


class _Row:
    """An exchange row on the screen: what it was opened, updated and closed with."""

    rows: list[_Row] = []

    def __init__(self) -> None:
        self.closed: str | None = None
        _Row.rows.append(self)

    def open(self, rendered):
        pass

    def update(self, rendered, expanded=None):
        pass

    def close(self, rendered, expanded=None):
        self.closed = rendered


@pytest.mark.parametrize("change", ["TOOLS_DISPLAY 0", 'TOOLS_QUIET ["jev"]'])
def test_a_row_drawn_before_a_set_is_closed_when_its_call_returns(tmp_path, change):
    state, cfg, child = _repl(tmp_path)
    _set(state, cfg, "TOOLS_DISPLAY 1")
    _Row.rows = []
    telemetry = runtime.Telemetry(None)
    telemetry.pane = SimpleNamespace(exchange=_Row)
    args = {"question": "q"}

    opened = console.trace_call(telemetry, child, "jev", args)
    [row] = _Row.rows
    _set(state, cfg, change)
    console.trace_result(telemetry, child, "jev", "answer", args=args, exchange=opened)
    console.settle_tool_trace(telemetry)

    assert row.closed is not None
    assert _Row.rows == [row]


def test_set_says_when_a_change_reaches_only_agents_started_later(tmp_path, monkeypatch):
    state, cfg, _child = _repl(tmp_path)
    said: list[msgs.Message] = []
    monkeypatch.setattr(msgs, "say", lambda message, *a, **k: said.append(message))

    _set(state, cfg, "SHELL_WAIT 9")
    assert said == []

    with subagents._running_turn():
        _set(state, cfg, "SHELL_WAIT 11")
        assert said == [msgs.SETTING_LATER_AGENTS]
        said.clear()
        _set(state, cfg, "KERNEL_VERBOSITY quiet")
        _set(state, cfg, "SPELLCHECK_LANGUAGE de_DE")
        assert said == []
        _set(state, cfg, "TRACE off")
        assert said == [msgs.SETTING_NEXT_TURN]
    assert subagents.running_count() == 0
