"""/window help lists every op from the op table and one op with its
argument and example; /agent sets the agent of the window you are in,
and of the chat in it, as the window's agent op does."""

from __future__ import annotations

import asyncio
import copy

import pytest
from repl_driver import run_async
from test_subagent_windows import _settle, _text, _until

from js import (
    cli,
    demo,
    keys,
    messages as msgs,
    repl,
    repl_window_commands,
    run_assembly,
    run_opening,
)
from js.config import InvocationSources, from_env
from js.logins import Login, save_login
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


def _usages(lines) -> list[str]:
    """Each op row's usage; a row that carries on a wrapped text has none."""
    return [usage for message, fields in lines
            if message is msgs.WINDOW_OP_ROW and (usage := fields["usage"].strip())]


def test_window_help_shows_each_op_once(monkeypatch, chat):
    seen = {}

    async def script(on_line, windows):
        await on_line("/window help")
        await _settle()
        seen["text"] = _text(windows.windows.view(1).scrollback)
        seen["ops"] = [message.words(**fields).strip() for message, fields in repl_window_commands.help_lines()
                       if message is msgs.WINDOW_OP_ROW and fields["usage"].strip()]

    _run(monkeypatch, script)

    rows = [row.strip() for row in seen["text"].splitlines()]
    assert len(seen["ops"]) >= len(OPS)
    for op in seen["ops"]:
        assert rows.count(op) == 1, op


@pytest.mark.parametrize("word, op", [("agent", "agent"), ("reopen", "reopen"), ("KILL", "kill"), ("help", "help")])
def test_window_help_op_gives_its_argument_and_example(monkeypatch, chat, word, op):
    seen = {}

    async def script(on_line, windows):
        await on_line(f"/window help {word}")
        await _settle()
        seen["text"] = _text(windows.windows.view(1).scrollback)

    _run(monkeypatch, script)

    assert OPS[op].example in seen["text"]
    if OPS[op].arg is not None:
        assert repl_window_commands._ARG_WORDS[OPS[op].arg].words() in seen["text"]
    assert msgs.WINDOW_UNKNOWN_OP.text(op=word) not in seen["text"]


def test_window_help_and_window_keys_list_the_ops_from_one_table():
    for lines in (repl_window_commands.key_lines(keys.default_keymap()), repl_window_commands.help_lines()):
        usages = [usage.split() for usage in _usages(lines)]
        assert [name for name in OPS if not any(name in usage for usage in usages)] == []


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
def test_the_chat_goes_on_with_another_agent_and_comes_back_on_it(monkeypatch, chat, command):
    """The turn after `/agent NAME` and a run that reopens the chat send
    NAME's prompt after the whole history, on the chat's model; the reasoning a
    provider signed for the other prompt is sent by neither."""
    save_login(Login(provider_id="beta", sdk_provider_id="anthropic", provider_base_url="https://beta.test",
                     provider_api_key="k"))
    (chat / ".js/etc/agents/coder/agent.yaml").write_text("tools: []\nmodel: beta/of-coder\n", encoding="utf-8")
    turns = []

    async def turn(cfg, system, messages, telemetry, **kwargs):
        turns.append((cfg.model, cfg.agent_id, system.strip(), copy.deepcopy(messages)))
        messages.append({"role": "assistant", "content": f"reply {len(turns)}",
                         "reasoning_blocks": [{"type": "thinking", "thinking": "t", "signature": "sig"}]})

    async def script(on_line, windows):
        await on_line("first")
        await _until(lambda: len(turns) == 1 and not windows.supervisor.turn_active())
        await on_line(command)
        await on_line("second")
        await _until(lambda: len(turns) == 2 and not windows.supervisor.turn_active())

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    cfg = from_env(session="kept")
    run_async(monkeypatch, cfg, lambda on_line: script(on_line, subagents.window_opener.get().__self__))

    model, agent, system, sent = turns[1]
    assert (model, agent, system) == (turns[0][0], "coder", "CODER")
    assert model != "of-coder"
    assert [message["content"].split("\n")[0] for message in sent] == ["first", "reply 1", "second"]
    assert not any(message.get("reasoning_blocks") for message in sent)

    reopened = run_opening.open_run("kept", InvocationSources(), run_assembly.REPL, save=False)
    assert (reopened.config.model, reopened.config.agent_id, reopened.settled.system.strip()) == (model, agent, system)
    assert reopened.messages[:3] == sent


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


def test_agent_prompt_prints_the_prompt_the_chat_in_the_window_sends(monkeypatch, chat):
    sent, printed, go = [], [], asyncio.Event()

    async def turn(cfg, system, messages, telemetry, **kwargs):
        sent.append(system)
        await go.wait()
        messages.append({"role": "assistant", "content": "done"})

    async def script(on_line, windows):
        async def prompt() -> None:
            shown = windows.windows.view().scrollback
            before = len(_text(shown))
            await on_line("/agent prompt")
            await _settle()
            printed.append(_text(shown)[before:])

        await on_line("/window new")
        await on_line("/agent subagents/worker")
        await _settle()
        window = windows.on_screen()
        await on_line("first")
        await _until(lambda: len(sent) == 1)
        await prompt()
        go.set()
        await _until(lambda: not window.busy())
        await on_line("/agent coder")
        await _until(lambda: window.agent == "coder" and not window.busy())
        await prompt()
        await on_line("second")
        await _until(lambda: len(sent) == 2 and not window.busy())

    _run(monkeypatch, script, turn)

    assert "WORKER" in sent[0] and "CODER" in sent[1]
    assert [text.split()[-1] for text in printed] == ["SUBAGENTS/WORKER", "CODER"]
