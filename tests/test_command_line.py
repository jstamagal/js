"""Every js command line js writes or rewrites."""
from __future__ import annotations

import argparse
import shlex
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import (
    cli,
    command_line,
    home_cli,
    login_defaults,
    loop_controller,
    paths,
    repl,
    run_assembly,
    session_picker,
)
from js.cli_options import RunOptions, invocation


def _parse(argv: list[str]):
    """`argv` as js reads it; a command line js refuses fails the test."""
    parser = command_line.parser()
    cli._refuse_glued_short_options(parser, argv)
    return parser.parse_args(argv)


def _run(command: str):
    """The program a shell command starts and the options js reads from it."""
    program, *argv = shlex.split(command)
    return program, _parse(argv)


@pytest.mark.parametrize("argv", [
    ["-p", "hello", "--model", "m"], ["-lp", "x"], ["-lp=x"], ["-lp"], ["--prompt=x y"], ["-p=x"], ["-pfoo"],
    ["-p", "-"], ["-p", "-4.5"], ["-p", "-v is broken"], ["-p", "-a b"], ["-p", "--model", "m"], ["-p", ""],
    ["-s", "--model", "m"], ["-s=name"], ["--session", "-5"], ["--session", "-"],
    ["-C", "-"], ["--max-out", "5"], ["--extra", "a=1", "--extra", "b=2", "-f", "x", "-f", "y"],
    ["-qn", "--last", "-d"], ["--commit", "--", "--last"], ["--commit", "msg"], ["--you-are"],
    ["--you-are", "--chat"], ["--you-are", "voice"], ["--loop", "2h", "-p", "two words"], ["--loop"],
    ["--system-prompt", "--last x"], ["--extra", "x=--loop", "--loop=3"], ["--home", "/h", "--json"],
    ["--list-models"], ["--list-models", "deepseek", "flash", "--json"], ["--list-models=^cpa"],
    ["--list-models", "gpt", "--", "hi"],
])
def test_read_takes_the_values_the_parser_takes(argv):
    js = command_line.parser()
    parsed = vars(js.parse_args(argv))
    args = command_line.read(argv)
    assert command_line.words(args) == argv
    actions = {action.dest: action for action in js._actions}
    taken: dict = {}
    for arg in args:
        if arg.dest is None:
            continue
        action = actions[arg.dest]
        if action.nargs == 0:
            value = True
        elif arg.value is None:
            value = action.const
        else:
            value = action.type(arg.value) if action.type else arg.value
        if isinstance(action, argparse._AppendAction):
            taken.setdefault(arg.dest, []).append(value)
        else:
            taken[arg.dest] = value
    assert {dest: parsed[dest] for dest in taken} == taken
    positional = [arg.value for arg in args if arg.option is None]
    if positional[:1] == ["--"]:
        positional = positional[1:]
    assert parsed["target"] == (positional[0] if positional else None)


@pytest.mark.parametrize("prompt", ["-v is broken, fix", "--fix this", "-4", "-4.5", "-.5", "plain opener", "-", ""])
@pytest.mark.parametrize("flag", ["-p", "--prompt", "-lp"])
def test_read_takes_the_prompt_the_parser_takes(flag, prompt):
    argv = [flag, prompt, "--model", "m"]
    dest = "last_prompt" if flag == "-lp" else "prompt"
    assert getattr(command_line.parser().parse_args(argv), dest) == prompt
    assert [(arg.dest, arg.value) for arg in command_line.read(argv)] == [(dest, prompt), ("model", "m")]


def test_argv_gives_each_option_its_value():
    words = command_line.argv(("--chat", True), ("--no-env", False), ("--tools", None), ("--you-are", ""),
                              ("--append-system-prompt", ("a", "b c")), ("-C", "/w"), ("--max-out", 5))
    parsed = command_line.parser().parse_args(words)
    assert (parsed.chat, parsed.no_env, parsed.tools, parsed.you_are) == (True, False, None, "")
    assert (parsed.append_system_prompt, parsed.cd, parsed.max_out) == (["a", "b c"], "/w", 5)
    assert "--no-env" not in words and "--tools" not in words


@pytest.mark.parametrize("options", [
    RunOptions(system_prompt="S", append_system_prompt=("a", "b c"), no_env=True, chat=True, tools="read"),
    RunOptions(you_are="", no_agents_md=True, no_skills=True, no_mcp=True, no_tools=True),
    RunOptions(system_prompt_file="/p f"),
    RunOptions(pi=True),
    RunOptions(pi_strict=True),
    RunOptions(),
])
def test_options_argv_reproduces_the_options(options):
    parsed = command_line.parser().parse_args(command_line.options_argv(options))
    for field in fields(options):
        if field.name != "agent":
            value = getattr(parsed, field.name)
            assert (tuple(value) if isinstance(value, list) else value) == getattr(options, field.name)


@pytest.mark.parametrize(("argv", "child"), [
    (["-C", "/tmp", "--loop", "10", "-m", "sol", "--extra", "x=y"], ["-C", "/tmp", "-m", "sol", "--extra", "x=y"]),
    (["--loop=45M", "--bench", "a"], ["--bench", "a"]),
    (["--loop"], []),
    (["--loop", "-p", "x"], ["-p", "x"]),
    (["-p", "--loop", "3"], ["-p"]),
    (["-lp", "--loop", "3"], ["-lp"]),
    (["-lp=x", "--loop", "3"], ["-lp=x"]),
    (["--loop", "3", "--loop", "5"], []),
    (["--loop", "3", "-p", "--loop", "3"], ["-p"]),
    (["--loop", "3", "--prompt", "--loop", "3"], ["--prompt"]),
    (["--loop", "3", "-lp", "--loop", "3"], ["-lp"]),
    (["--extra", "x=--loop", "--loop", "2"], ["--extra", "x=--loop"]),
    (["-p", "hi", "--loop=2", "--loop", "2"], ["-p", "hi"]),
    (["--loop", "2h", "-p", "two words"], ["-p", "two words"]),
])
def test_loop_child_command(argv, child):
    _parse(argv)
    assert loop_controller.child_argv(argv) == child
    assert _parse(child).loop is None


@pytest.mark.parametrize(("argv", "home", "rest"), [
    (["--home", "/h", "-p", "x"], "/h", ["-p", "x"]),
    (["--home=/h", "login", "provider"], "/h", ["login", "provider"]),
    (["-p", "text --home is literal", "--", "--home", "literal"], None,
     ["-p", "text --home is literal", "--", "--home", "literal"]),
    (["-p", "x", "--home", "/a", "--home=/b"], "/b", ["-p", "x"]),
    (["-m", "m"], None, ["-m", "m"]),
])
def test_home_is_taken_out_of_the_command(monkeypatch, argv, home, rest):
    chosen = []
    monkeypatch.setattr(home_cli.paths, "configure_home", chosen.append)
    assert home_cli.configure_home(argv) == rest
    assert chosen == [home]


@pytest.fixture
def resume_command(monkeypatch):
    """The command that reopens the chat `hint` of a run on prov/mod."""
    monkeypatch.setattr(paths, "custom_home", lambda: True)
    monkeypatch.setattr(paths, "home", lambda: Path("/h o"))
    folder = paths.sessions_root() / "-s-dir"

    def command(route: dict | None = None, *, login: str | None = None, options: dict | None = None, **asked) -> str:
        cfg = SimpleNamespace(**{"agent_id": "defaultagent", "settings": {}, "provider_id": "prov",
                                 "provider_base_url": None, "model": "mod", "sessions_dir": folder,
                                 "session_file": folder / "hint" / "session.jsonl", **(route or {})})
        monkeypatch.setattr(login_defaults, "login_for",
                            lambda _provider, _url: None if login is None else SimpleNamespace(provider_id=login))
        with invocation(RunOptions(**(options or {}))):
            return run_assembly.resume_command(cfg, **asked)

    return command


@pytest.mark.parametrize(("options", "words"), [
    ({}, ""),
    ({"chat": True, "no_tools": True, "no_env": True, "no_agents_md": True, "no_skills": True, "no_mcp": True},
     " --chat --no-tools --no-env --no-agents-md --no-skills --no-mcp"),
    ({"tools": "read,fetch:lazy", "you_are": ""}, " --tools read,fetch:lazy --you-are ''"),
    ({"system_prompt": "A prompt", "append_system_prompt": ("one", "two words")},
     " --system-prompt 'A prompt' --append-system-prompt one --append-system-prompt 'two words'"),
    ({"system_prompt_file": "/p f", "tools": "read"}, " --tools read --system-prompt-file '/p f'"),
    ({"you_are": "voice"}, " --you-are voice"),
])
def test_resume_command_repeats_the_run_options(resume_command, options, words):
    assert _run(resume_command(options=options)) == _run(f"js --model prov/mod{words} --home '/h o' --session hint")


_LOCAL = "http://local.test/v1"


@pytest.mark.parametrize(("route", "login", "asked", "line"), [
    ({"agent_id": "other"}, None, {}, "js --agent other --model prov/mod --home '/h o' --session hint"),
    ({"settings": {"DEFAULT_AGENT": "other"}}, None, {},
     "js --agent defaultagent --model prov/mod --home '/h o' --session hint"),
    ({"provider_id": None, "model": "a mod"}, None, {}, "js --model 'a mod' --home '/h o' --session hint"),
    ({"provider_id": "openai-responses", "provider_base_url": _LOCAL}, None, {},
     "js -u responses+http://mod@local.test/v1 --home '/h o' --session hint"),
    ({"provider_id": "mine", "provider_base_url": _LOCAL}, "mine", {},
     "js --model mine/mod --home '/h o' --session hint"),
    ({"provider_id": "openai-completions", "provider_base_url": _LOCAL}, "openai-completions", {"explicit_endpoint": True},
     "js -u openai+http://mod@local.test/v1 --home '/h o' --session hint"),
    ({}, None, {"flags": ["-r", "high", "--top-k", "37"]},
     "js --model prov/mod -r high --top-k 37 --home '/h o' --session hint"),
    ({"agent_id": "zz"}, None, {"prefix": "js-dev --extra 'A=b c'"},
     "js-dev --extra 'A=b c' --model prov/mod --home '/h o' --session hint"),
])
def test_resume_command_names_the_agent_and_the_model(resume_command, route, login, asked, line):
    assert _run(resume_command(route, login=login, **asked)) == _run(line)


def test_resume_command_of_a_chat_inside_another_names_both(resume_command):
    session_file = paths.sessions_root() / "-s-dir" / "sub" / "name" / "session.jsonl"
    command = resume_command({"session_file": session_file})
    assert _run(command) == _run("js --model prov/mod --home '/h o' --session sub/name")


def test_resume_command_in_the_standard_home(monkeypatch, resume_command):
    monkeypatch.setattr(paths, "custom_home", lambda: False)
    assert _run(resume_command()) == _run("js --model prov/mod --session hint")


@pytest.mark.parametrize(("target", "argv"), [
    (session_picker.SessionTarget(Path("/s/a.jsonl"), "/w", "research"), ["--session", "/s/a.jsonl", "-a", "research"]),
    (session_picker.SessionTarget(Path("/s/a.jsonl"), "/w", None, True), ["--session", "/s/a.jsonl", "-C", "/w"]),
    (session_picker.SessionTarget(Path("/s/a.jsonl"), None, "", True), ["--session", "/s/a.jsonl"]),
    (session_picker.SessionTarget(Path("/s/a.jsonl"), "/w", "r", True), ["--session", "/s/a.jsonl", "-a", "r", "-C", "/w"]),
])
def test_session_switch_command(monkeypatch, target, argv):
    ran = []
    monkeypatch.setattr(session_picker, "enter_session_dir", lambda _target: None)
    monkeypatch.setattr(cli.os, "execv", lambda program, words: ran.append(words))
    repl.exec_session(target)
    assert [_parse(words[4:]) for words in ran] == [_parse(argv)]


def test_session_metadata_omits_endpoint_credentials():
    recorded = cli._recorded_command([
        "--extra", "apikey=synthetic-key", "--extra=EXTRA_HEADERS=Authorization: synthetic-header",
        "--extra=EXTRA_PARAMS.auth=synthetic-param", "--extra", "MODEL=fixture",
        "-u", "http://fixture:sk-synthetic-url@127.0.0.1/v1",
    ])
    assert "synthetic" not in " ".join(recorded)
    assert _parse(recorded[1:]).extras == ["MODEL=fixture"]
