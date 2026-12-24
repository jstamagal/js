"""`js completions` and the helper its scripts run: every option of every
parser is in every script, each shell offers what fits where the cursor is,
and `js.complete_values`, which imports nothing of js, finds what js finds."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from js import (
    archive,
    command_line,
    commands,
    complete_values,
    logins,
    paths,
    schedule_cli,
    session_store,
    setting_choices,
    settings,
    shell_completion,
)

ROOT = Path(__file__).resolve().parent.parent
_SHELL = {name for name, command in commands.COMMANDS.items() if command.in_shell}


# --- nothing is listed by hand -------------------------------------------------

def _every_parser() -> dict[str, argparse.ArgumentParser]:
    """Every parser js's command modules build, found by the name of the
    function that makes it, not through js.shell_completion."""
    found = {"js.command_line.parser": command_line.parser()}
    for module_name in (command.shell for command in commands.COMMANDS.values() if command.in_shell):
        module = importlib.import_module(f"js.{module_name}")
        for name, make in vars(module).items():
            if callable(make) and (name == "parser" or name.endswith("_parser")) and not name.startswith("_"):
                made = make()
                found[f"{module.__name__}.{name}"] = made[0] if isinstance(made, tuple) else made
    return found


@pytest.mark.parametrize("shell", shell_completion.SHELLS)
def test_every_option_of_every_parser_is_in_the_script(shell):
    script = shell_completion.script(shell)
    missing = [f"{where} {option}" for where, parser in _every_parser().items()
               for action in parser._actions for option in action.option_strings
               if not re.search(rf"(?<![\w-]){re.escape(option)}(?![\w-])", script)]
    assert missing == []


def test_every_option_is_under_its_own_command():
    """The scripts are written from this table, so an option js gains on one
    command is not hidden by the same option of another."""
    found, _lists = shell_completion.commands()
    tables = [set(command.options) for command in found.values()]
    for where, parser in _every_parser().items():
        assert {option for action in parser._actions for option in action.option_strings} in tables, where
    assert set(found["js"].commands) == _SHELL


@pytest.mark.parametrize("shell", shell_completion.SHELLS)
def test_the_command_prints_the_script(shell, capsys):
    assert commands.run("completions", [shell]) == 0
    assert capsys.readouterr().out == shell_completion.script(shell)


def test_the_scripts_run_the_installed_release_when_there_is_one():
    assert shell_completion.helper_python() == sys.executable
    python = paths.user_home() / ".local/share/js/current/.venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    assert shell_completion.helper_python() == str(python)
    assert str(python) in shell_completion.script("bash")


# --- what each shell offers ------------------------------------------------------

# bash splits the line at = and : as well as at spaces before it calls the
# function; the reply is put back whole here.
BASH = r"""
source "$1"
while IFS= read -r line; do
    COMP_LINE=$line COMP_POINT=${#line} COMP_WORDS=() rest=$line
    while [[ -n $rest ]]; do
        rest=${rest#"${rest%%[![:space:]]*}"} word=${rest%%[=:[:space:]]*}
        if [[ -z $word ]]; then word=${rest:0:1}; fi
        if [[ -n $word ]]; then COMP_WORDS+=("$word"); fi
        rest=${rest#"$word"}
        if [[ $rest == ' ' ]]; then COMP_WORDS+=(""); break; fi
    done
    COMP_CWORD=$((${#COMP_WORDS[@]} - 1))
    _js_complete
    last=${line##* } kept=
    if [[ $last == *[=:]* ]]; then kept=${last%"${last##*[=:]}"}; fi
    printf '%s\n' "${COMPREPLY[@]/#/$kept}" @@
done
"""
FISH = "while read -l line; complete -C $line | string split -f 1 \\t; echo @@; end"
# zsh completes only inside its line editor: its own functions are stood in for
# by ones that print what they are given.
ZSH = r"""
setopt extendedglob
compdef() { : }
_describe() { print -rl -- ${${(P)@[-1]}%%:*} }
_wanted() { print -rl -- ${(P)@[-1]} }
_files() { if [[ $1 == -/ ]]; then print -rl -- *(-/N); else print -rl -- *(N); fi }
compset() { PREFIX=${PREFIX#$2} }
source "$1"
while IFS= read -r line; do
    words=(${(z)line}) CURRENT=$#words
    [[ $line == *' ' ]] && (( CURRENT++ ))
    PREFIX=${words[CURRENT]}
    [[ $PREFIX == *=* && $PREFIX == --* ]] && kept=${PREFIX%%=*}= || kept=
    _js | while IFS= read -r name; do [[ $name == ${PREFIX#$kept}* ]] && print -r -- $kept$name; done
    print -r -- @@
done
"""
DRIVERS = {"bash": ("bash", "--norc", "-c", BASH, "bash"), "zsh": ("zsh", "-f", "-c", ZSH, "zsh"),
           "fish": ("fish", "--no-config", "-C", "source {script}", "-c", FISH)}


@pytest.fixture(params=shell_completion.SHELLS)
def tab(request, tmp_path, monkeypatch):
    """What Tab offers after each of the lines given, in one shell."""
    shell = request.param
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell} here")
    script = tmp_path / f"js.{shell}"
    script.write_text(shell_completion.script(shell), encoding="utf-8")
    project = tmp_path / "project"
    (project / "sub").mkdir(parents=True)
    (project / "notes.md").write_text("x")
    monkeypatch.chdir(project)

    def press(*lines: str) -> list[set[str]]:
        argv = [part.replace("{script}", str(script)) for part in DRIVERS[shell]]
        done = subprocess.run([*argv, *([str(script)] if shell != "fish" else [])], text=True,
                              input="".join(line + "\n" for line in lines), capture_output=True, timeout=60,
                              env={**os.environ, "LC_ALL": "C.UTF-8"})
        assert done.stderr == ""
        offered = done.stdout.split("@@\n")
        assert len(offered) == len(lines) + 1, done.stdout
        return [{name.rstrip("/") for name in answer.splitlines() if name} for answer in offered[:-1]]

    return press


def _cache(home: Path, models: dict) -> None:
    path = home / "var/cache/models-cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(models), encoding="utf-8")


def test_each_command_offers_its_own_options(tab):
    found, _lists = shell_completion.commands()
    for command, offered in zip(found.values(), tab(*(f"{name} -" for name in found)), strict=True):
        assert offered == set(command.options), command.name


def test_commands_and_options_at_the_start_of_the_line(tab):
    found, _lists = shell_completion.commands()
    bare, auth, prefix, homed, after_option = tab(
        "js ", "js auth ", "js sche", "js --home /nowhere sche", "js -q sche")
    assert bare == _SHELL | set(found["js"].options)
    assert auth == set(found["js auth"].commands) | set(found["js auth"].options)
    assert {"login", "logout"} <= auth
    assert prefix == homed == {"schedule"}
    # A command is the first word: js reads this one as a TARGET.
    assert after_option == set()


def test_choices_settings_and_effort(tab):
    shapes, joined, jobs, setting, effort = tab(
        "js auth login --api ", "js auth login --api=openai-c", "js schedule ", "js --extra MODEL_R", "js -r ")
    assert shapes == set(logins.API_SHAPES)
    assert joined == {"--api=openai-completions"}
    assert jobs == set(schedule_cli.JOBS)
    assert setting == {f"{key}=" for key in settings.SPEC_BY_KEY if key.startswith("MODEL_R")}
    assert effort == set(setting_choices.for_setting("EFFORT").values)


def test_files_directories_and_text(tab):
    file, numbered, directory, text, after_text, literal = tab(
        "js -f ", "js -f1 ", "js -C ", "js -p ", "js -p hi --ag", "js -- -")
    assert file == numbered == {"notes.md", "sub"}
    assert directory == {"sub"}
    assert text == set()
    assert after_text == {"--agent"}
    assert literal == set()


def test_models_and_logins_of_the_home_the_line_names(tab, tmp_path):
    _cache(paths.home(), {"cpa": ["big", "a:free"], "local": {"models": ["x"]}})
    _cache(tmp_path / "other", {"cpa": ["elsewhere"]})
    logins.save_login(logins.Login(provider_id="work-box", provider_api_key="k"))
    models, joined, colon, other, out, short, new = tab(
        "js -m ", "js --model=lo", "js -m cpa/a:f", f"js --home {tmp_path / 'other'} -m ", "js auth logout ",
        "js --logout ", "js --login work")
    assert models == {"cpa/big", "cpa/a:free", "local/x"}
    assert joined == {"--model=local/x"}
    assert colon == {"cpa/a:free"}
    assert other == {"cpa/elsewhere"}
    assert out == short == new == {"work-box"}


def test_the_short_auth_names_go_on_as_their_command(tab):
    provider, option = tab("js --login deepse", "js --login deepseek --off")
    assert "deepseek" in provider
    assert option == {"--offline"}


# --- the helper finds what js finds ------------------------------------------------

def _agent(root: Path, name: str, file: str = "01-prompt.md") -> None:
    (root / name).mkdir(parents=True)
    (root / name / file).write_text("x")


def _listed_agents() -> list[str]:
    return sorted({name for root in paths.agent_roots() for name, _ in paths.walk_agent_dirs(root)})


@pytest.fixture
def project(tmp_path, monkeypatch):
    here = tmp_path / "repo" / "a" / "b"
    here.mkdir(parents=True)
    (tmp_path / "repo" / ".git").mkdir()
    monkeypatch.chdir(here)
    return here


def test_agents_are_the_catalog_s(project, tmp_path):
    home, repo = paths.global_agents_dir(), tmp_path / "repo/.js/etc/agents"
    _agent(home, "mine")
    _agent(home, "group/one", "agent.yaml")
    _agent(home, "group/deep/two", "03-user.md")
    _agent(home, "group/notes", "README.md")
    (home / "empty").mkdir()
    (home / "gone").symlink_to(tmp_path / "missing")
    (home / "linked").symlink_to(home / "group")
    (home / "loop").mkdir()
    (home / "loop/again").symlink_to(home / "loop")
    (home / "a file.md").write_text("x")
    _agent(repo, "project-agent", "00-x.yaml")
    _agent(project.parent / ".js/etc/agents", "nearer")
    found = complete_values.values("agents")
    assert found == _listed_agents()
    assert {"mine", "group/one", "group/deep/two", "project-agent", "nearer", settings.seed_defaults()["DEFAULT_AGENT"]} <= set(found)
    assert complete_values.values("agents", "group/d") == ["group/deep/two"]


def test_an_isolated_project_hides_the_home(project, tmp_path):
    _agent(paths.global_agents_dir(), "mine")
    _agent(project.parent / ".js/etc/agents", "nearer")
    (project.parent / ".isolate").touch()
    found = complete_values.values("agents")
    assert found == _listed_agents()
    assert "nearer" in found and "mine" not in found


def test_an_agent_link_into_a_network_mount_is_named_and_not_followed(project, tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    _agent(mount, "far/inside")
    paths.global_agents_dir().mkdir(parents=True)
    (paths.global_agents_dir() / "remote").symlink_to(mount / "far")
    monkeypatch.setattr(complete_values, "_network_mounts", lambda: {os.path.realpath(mount)})
    found = complete_values.values("agents")
    assert "remote" in found and "remote/inside" not in found


def _chat(folder: Path, name: str) -> Path:
    record = folder / name / "session.jsonl"
    record.parent.mkdir(parents=True)
    record.write_text("{}\n")
    return record


def test_sessions_are_the_project_s_chats_live_and_rotated(project):
    folder = session_store.project_folder(project)
    _chat(folder, "named one")
    _chat(folder, "repl-2026-01-02-03-04")
    _chat(folder, "swarm-2026-01-02-03-04/coder-1")
    _chat(folder, "not-a-run/member")
    (folder / "no-record").mkdir()
    archive.archive_file(_chat(folder, "rotated"), "xz")
    _chat(session_store.folder_for("/elsewhere"), "other-project")
    found = complete_values.values("sessions")
    assert found == sorted(session_store.display_name(record) for record in session_store.chats_in(folder))
    assert found == ["named one", "repl-2026-01-02-03-04", "rotated", "swarm-2026-01-02-03-04/coder-1"]


def test_models_and_logins_are_the_ones_js_loads(project):
    logins.save_login(logins.Login(provider_id="one", provider_api_key="k"))
    logins.save_login(logins.Login(provider_id="two", provider_api_key="k"))
    logins.cache_models("one", ["m/1", "m:2"])
    assert complete_values.values("logins") == sorted(logins.load_logins()) == ["one", "two"]
    assert complete_values.values("models") == ["one/m/1", "one/m:2"]


def test_presets_of_every_layer_the_run_reads(project, tmp_path):
    for path in (paths.home() / "settings.fast.json", paths.home() / "settings.json", paths.home() / "jsrc",
                 tmp_path / "repo/.js/jsrc.slow", tmp_path / "repo/.js/settings.local.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert complete_values.values("presets") == ["fast", "slow"]
    assert complete_values.values("presets", "fast,s") == ["fast,slow"]


@pytest.mark.parametrize("kind", complete_values.KINDS)
def test_a_home_with_nothing_in_it_or_broken_files_is_silent(kind, tmp_path, capsys):
    for path in (tmp_path / "bad/var/cache/models-cache.json", tmp_path / "bad/etc/auth/logins.toml"):
        path.parent.mkdir(parents=True)
        path.write_text("[[[")
    for home in ("bad", "missing"):
        assert complete_values.main(["--home", str(tmp_path / home), kind, "no-such-prefix"]) == 0
    assert capsys.readouterr() == ("", "")


def test_the_helper_loads_nothing_but_the_standard_library():
    code = ("import sys; before = set(sys.modules); from js import complete_values as c; "
            "[c.values(kind) for kind in c.KINDS]; print(*{m.split('.')[0] for m in set(sys.modules) - before}); "
            "print(*(m for m in sys.modules if m.startswith('js.')))")
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True, cwd=ROOT)
    loaded, of_js = done.stdout.splitlines()
    assert set(loaded.split()) - sys.stdlib_module_names == {"js"}
    assert of_js == "js.complete_values"
