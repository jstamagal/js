"""/window help lists every op from the op table and one op with its
argument and example, said once; /agent sets the agent of the window you are
in the way the window's agent op does, window 1's by a new chat."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from repl_driver import run_async
from test_subagent_windows import _settle, _text, _until

from js import cli, keys, messages as msgs, repl, repl_window_commands
from js.config import from_env
from js.repl_window_commands import OPS
from js.toolkit import subagents


@pytest.fixture
def chat(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    for name in ("coder", "worker"):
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
    return [fields["usage"].strip() for message, fields in lines if message is msgs.WINDOW_OP_ROW]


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


@pytest.mark.parametrize("word, op", [("agent", "agent"), ("reop", "reopen"), ("k", "kill"), ("help", "help")])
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


def test_agent_in_window_1_goes_on_in_a_new_chat_with_that_agent(monkeypatch, chat):
    async def script(on_line, windows):
        await on_line("/agent coder")
        await _settle()

    state = _run(monkeypatch, script)

    target = state.switch_session
    assert target is not None and target.agent == "coder"
    # The chat left keeps its directory; the new one has its own.
    chats = {log.parent for log in chat.rglob("screen.log")}
    assert Path(target.path).parent.is_dir() and Path(target.path).parent not in chats


def test_window_1_agent_op_is_the_agent_command(monkeypatch, chat):
    async def script(on_line, windows):
        await on_line("/window 1 agent coder")
        await _settle()

    state = _run(monkeypatch, script)

    assert state.switch_session is not None and state.switch_session.agent == "coder"


def test_an_unknown_agent_starts_no_new_chat(monkeypatch, chat):
    async def script(on_line, windows):
        await on_line("/agent nosuch")
        await _settle()

    state = _run(monkeypatch, script)

    assert state.switch_session is None


def test_window_1_keeps_its_chat_while_a_subagent_runs(monkeypatch, chat):
    """A new chat would stop the subagents running in other windows, so
    window 1's /agent waits for them; the window's own agent is set at once."""
    release = asyncio.Event()
    seen = {}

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
        seen["text"] = _text(windows.windows.view(1).scrollback)
        release.set()
        await _until(lambda: not windows.windows.view(number).owner.busy())

    state = _run(monkeypatch, script, turn)

    assert state.switch_session is None
    assert msgs.AGENT_SUBAGENTS_RUNNING.text(subagents=msgs.plural(1, "subagent")) in seen["text"]
