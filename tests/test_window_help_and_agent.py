"""/window help lists every op from the op table and one op with its
argument and example, said once; /agent sets the agent of the window you are
in the same way as the window's agent op."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from repl_driver import run_async
from test_subagent_windows import _settle, _text, _until

from js import cli, demo, keys, messages as msgs, repl, repl_window_commands
from js.config import from_env
from js.repl_window_commands import OPS
from js.toolkit import subagents


@pytest.fixture
def chat(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    for name in ("coder", "subagents/worker"):
        agent = tmp_path / ".js" / "etc" / "agents" / name
        agent.mkdir(parents=True)
        (agent / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
        (agent / "01-prompt.md").write_text(f"{name.upper()}\n", encoding="utf-8")
    yield tmp_path
    repl.pending_switch.clear()


def _run(monkeypatch, script, turn=None) -> object:
    async def no_turn(cfg, system, messages, telemetry, **kwargs):
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn or no_turn)

    async def driver(on_line):
        await script(on_line, subagents.window_opener.get().__self__)

    return run_async(monkeypatch, from_env(), driver)


def _screen_log(tmp_path: Path) -> str:
    return "".join(log.read_text(encoding="utf-8") for log in tmp_path.rglob("screen.log"))


def _usages(lines) -> list[str]:
    """Each op row's usage; a row that carries on a wrapped text has none."""
    return [usage for message, fields in lines
            if message is msgs.WINDOW_OP_ROW and (usage := fields["usage"].strip())]


def test_window_help_lists_every_op_once_said_once(monkeypatch, chat):
    seen = {}

    async def script(on_line, windows):
        await on_line("/window help")
        await _settle()
        seen["text"] = _text(windows.windows.view(1).scrollback)

    _run(monkeypatch, script)

    rows = seen["text"].splitlines()
    for name in OPS:
        assert sum(row.split()[:1] == [name] for row in rows) == 1, name
    heading = msgs.WINDOW_HELP_HEADING.words()
    assert seen["text"].count(heading) == 1
    assert _screen_log(chat).count(heading) == 1


@pytest.mark.parametrize("word, op", [("agent", "agent"), ("reopen", "reopen"), ("KILL", "kill"), ("help", "help")])
def test_window_help_op_gives_its_argument_and_example(monkeypatch, chat, word, op):
    seen = {}

    async def script(on_line, windows):
        await on_line(f"/window help {word}")
        await _settle()
        seen["text"] = _text(windows.windows.view(1).scrollback)

    _run(monkeypatch, script)

    assert seen["text"].count(OPS[op].example) == 1
    assert _screen_log(chat).count(OPS[op].example) == 1
    if OPS[op].arg is not None:
        assert repl_window_commands._ARG_WORDS[OPS[op].arg].words() in seen["text"]
    assert msgs.WINDOW_UNKNOWN_OP.text(op=word) not in seen["text"]


def test_window_help_and_window_keys_list_the_ops_from_one_table():
    keyed = _usages(repl_window_commands.key_lines(keys.default_keymap()))
    helped = _usages(repl_window_commands.help_lines())
    assert keyed == helped
    assert len(helped) == len(OPS) + 1  # the bare window, then every op


def test_window_help_runs_with_no_screen(capsys):
    assert repl_window_commands._cmd_window("help kill", None, None) is None
    assert OPS["kill"].example in capsys.readouterr().out


def test_agent_in_a_subagent_window_sets_its_next_conversation(monkeypatch, chat):
    seen = {}

    async def script(on_line, windows):
        await on_line("/window new")
        await _settle()
        number = windows.windows.current
        await on_line("/agent coder")
        await _settle()
        seen["agent"] = windows.windows.view(number).owner.agent
        await on_line("/agent nosuch")
        await _settle()
        seen["after"] = windows.windows.view(number).owner.agent

    state = _run(monkeypatch, script)

    assert seen["agent"] == "coder"
    assert seen["after"] == "coder"
    assert state.switch_session is None


@pytest.mark.parametrize("command", ["/agent coder", "/window 1 agent coder"])
def test_agent_in_window_1_moves_the_original_chat_to_a_free_slot(monkeypatch, chat, command):
    async def script(on_line, windows):
        original = windows.windows.main
        await on_line(command)
        assert windows.windows.current == 1
        assert windows.windows.view(1).owner.agent == "coder"
        assert original.number == 2
        assert windows.windows.view(2) is original

    assert _run(monkeypatch, script).switch_session is None


def test_bare_agent_names_the_agent_of_the_window_you_are_in(monkeypatch, chat):
    said = []
    say = msgs.say

    def recording(message, *args, **fields):
        said.append((message, fields))
        return say(message, *args, **fields)

    monkeypatch.setattr(msgs, "say", recording)
    seen = {}

    async def script(on_line, windows):
        await on_line("/agent coder")
        await _settle()
        said.clear()
        await on_line("/agent")
        await _settle()
        seen["ordinary"] = list(said)
        await on_line("/demo colors")
        await _until(lambda: isinstance(windows.on_screen(), demo.DemoWindow))
        seen["demo"] = windows.windows.current
        said.clear()
        await on_line("/agent")
        await _settle()
        seen["in demo"] = list(said)

    _run(monkeypatch, script)

    assert seen["ordinary"] == [(msgs.AGENT_OF_WINDOW, {"number": 1, "agent": "coder"})]
    assert [message for message, fields in seen["in demo"]] == [msgs.WINDOW_RUNS_NO_AGENT]
    assert seen["in demo"][0][1]["number"] == seen["demo"]


def test_an_unknown_agent_starts_no_new_chat(monkeypatch, chat):
    async def script(on_line, windows):
        await on_line("/agent nosuch")
        await _settle()

    state = _run(monkeypatch, script)

    assert state.switch_session is None


def test_window_1_keeps_its_chat_while_a_subagent_runs(monkeypatch, chat):
    release = asyncio.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        if messages[-1]["content"] == "hold":
            await release.wait()
        messages.append({"role": "assistant", "content": "done"})

    async def script(on_line, windows):
        await on_line("/window new")
        await _settle()
        number = windows.windows.current
        await on_line("hold")
        await _until(lambda: windows.windows.view(number).owner.busy())
        windows.windows.switch(1)
        await on_line("/agent coder")
        await _settle()
        assert windows.windows.view(1).owner.agent == "coder"
        assert windows.windows.main.number == 3
        assert windows.windows.view(number).owner.busy()
        release.set()
        await _until(lambda: not windows.windows.view(number).owner.busy())

    state = _run(monkeypatch, script, turn)

    assert state.switch_session is None
