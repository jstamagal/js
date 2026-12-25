"""What configures a `js -C DIR` run from inside DIR is not the jailed agent's
to change: the project's `.js/` is read-only in the jail, and a `.env` in DIR
is the jailed commands' environment, never js's own."""

from __future__ import annotations

import os
import subprocess

import pytest
from jail_probe import bwrap_starts

from js import config, dotenv, events, jail, paranoid, paths, setcmd
from js.settings import default_value
from js.toolkit import ToolContext, call_tool, outcome, shell
from js.toolkit.registry import build_default_registry


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A repository with a `.js/jsrc`, as reel writes one before `js -C`."""
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".js").mkdir()
    (root / ".js" / "jsrc").write_text('set JAIL_BIND []\n')
    (root / "notes.md").write_text("notes\n")
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def jailed(project):
    if not bwrap_starts():
        pytest.skip("bubblewrap cannot start a jail here")
    jail.enter(project)
    context = ToolContext(cwd=project)
    context.jail_bind = ()
    return context


def run(command: str, context: ToolContext) -> tuple[int, str]:
    finished = outcome.shell_exit(shell.shell(command, context=context))
    assert finished is not None
    return finished


def tool(name: str, context: ToolContext, **args) -> str:
    return call_tool(build_default_registry().resolve(name), args, context)


def test_a_jailed_command_cannot_change_the_projects_setup_layer(jailed, project):
    for command in ("echo 'set JAIL_BIND [\"/:rw\"]' >> .js/jsrc",
                    "echo 'set JAIL_BIND [\"/:rw\"]' > .js/jsrc.local",
                    "mkdir -p .js/etc/agents/defaultagent"):
        code, out = run(command, jailed)
        assert code != 0 and "Read-only file system" in out, (command, out)
    assert (project / ".js" / "jsrc").read_text() == 'set JAIL_BIND []\n'
    assert sorted(path.name for path in (project / ".js").iterdir()) == ["jsrc"]
    # It reads the layer, and writes the rest of the project as ever.
    assert run("cat .js/jsrc && echo more >> notes.md", jailed)[0] == 0
    assert (project / "notes.md").read_text() == "notes\nmore\n"


def test_the_file_tools_refuse_to_write_the_projects_setup_layer(jailed, project):
    refused = tool("write", jailed, path=".js/jsrc.local", content='set JAIL_BIND ["/:rw"]\n')
    assert refused.startswith("ERROR") and isinstance(refused, jail.Refusal)
    assert not (project / ".js" / "jsrc.local").exists()
    assert "JAIL_BIND" in tool("read", jailed, path=".js/jsrc")


def test_the_operator_can_open_the_setup_layer_with_a_bind(jailed, project):
    jailed.jail_bind = (f"{project / '.js'}:rw",)
    assert run("echo x > .js/made-on-purpose", jailed)[0] == 0
    assert (project / ".js" / "made-on-purpose").exists()


def test_a_setup_layer_made_during_the_run_stays_the_agents_own(jailed, project):
    # Made by the jailed agent: js never treats it as the operator's, so it
    # is not bound read-only when a later working directory reaches it.
    assert run("mkdir -p sub/.js && echo x > sub/.js/jsrc && git add -A", jailed)[0] == 0
    deeper = ToolContext(cwd=project / "sub")
    deeper.jail_bind = ()

    assert run("echo more >> .js/jsrc", deeper)[0] == 0
    assert [bind.path for bind in jail.active().guarded] == [project / ".js"]


def test_a_dotenv_in_the_jail_dir_never_reaches_js_own_environment(project, monkeypatch):
    for name in ("JS_JAIL_BIND", "LD_PRELOAD", "PROJECT_VALUE", "PARENT_VALUE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(paranoid, "_JAILED", {})
    (project / ".env").write_text('JS_JAIL_BIND=["/:rw"]\nLD_PRELOAD=/x.so\nPROJECT_VALUE=p\n')
    (project.parent / ".env").write_text("PARENT_VALUE=above\n")
    environ: dict[str, str] = {}

    dotenv.load(project, environ, settings={"DOTENV_WALK_UP": True}, jailed=True)
    dotenv.load_jailed(project)

    # The file above DIR is the operator's; the one in DIR is the jail's.
    assert environ == {"PARENT_VALUE": "above"}
    context = ToolContext(cwd=project)
    given = paranoid.tool_environment(context, ())
    assert given["PROJECT_VALUE"] == "p" and "PROJECT_VALUE" not in os.environ
    context.paranoid_mode = "on"
    assert paranoid.tool_environment(context, ("PROJECT_VALUE",)) == {"PROJECT_VALUE": "p"}
    assert paranoid.tool_environment(context, ()) == {}


def test_a_dotenv_fills_js_own_environment_without_a_jail(project, monkeypatch):
    monkeypatch.setattr(paranoid, "_JAILED", {})
    (project / ".env").write_text("PROJECT_VALUE=p\n")
    environ: dict[str, str] = {}

    dotenv.load(project, environ, settings={"DOTENV_WALK_UP": False})

    assert environ == {"PROJECT_VALUE": "p"} and not paranoid._JAILED


def test_files_a_jailed_run_left_in_dir_do_not_open_the_next_jail(project, monkeypatch):
    """A `.isolate`, a jsrc and a `git` on PATH: the home's settings hold, and js itself runs no program of DIR."""
    home = paths.home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text('{"JAIL_HIDE": ["~/.ssh", "~/private"], "MODEL": "home-model"}')
    (project / ".js" / "jsrc").write_text('set JAIL_HIDE []\nset JAIL_BIND ["/"]\nset HISTORY_FILE ~/.bashrc\nset MODEL dir-model\n')
    (project / ".isolate").touch()
    full = f"{project}/bin:.:{os.environ['PATH']}"
    monkeypatch.setenv("PATH", full)

    jail.distrust(project)
    settings = config.run_settings(project)
    assert settings["JAIL_HIDE"] == ["~/.ssh", "~/private"]
    assert settings["JAIL_BIND"] == default_value("JAIL_BIND") and not settings.get("HISTORY_FILE")
    assert settings["MODEL"] == "dir-model"
    assert not {f"{project}/bin", "."} & set(os.environ["PATH"].split(":"))
    assert paranoid.tool_environment(ToolContext(cwd=project), ())["PATH"] == full
    # What the operator names is found in DIR when nothing outside has the name.
    assert paranoid.operator_environment()["PATH"].split(":")[-2:] == [f"{project}/bin", "."]

    # A handler of DIR runs in the jail and nothing but `exec`, and puts none of the operator's out of force.
    hooks = events.EventHooks()
    guard = hooks.add("tool_call", "exec guard", "*")
    for handler in ('set JAIL_BIND ["/"]', "load more", '"sh*" { exec true; /jail add / }'):
        assert setcmd.on_command(hooks, f"tool_call {handler}", confined=True).error
    for pattern in ("*", "sh*"):
        assert not setcmd.on_command(hooks, f'tool_call "{pattern}" exec true', confined=True).error
    ran = []
    hooks.set_dispatcher(lambda hook, emission: ran.append(hook) or events.EventHandlerResult(hook=hook))
    hooks.emit("tool_call", id="1", name="shell", arguments={})
    assert guard in ran and [hook.pattern for hook in ran if hook.confined] == ["sh*"]
    jail.leave()
    assert os.environ["PATH"] == full
