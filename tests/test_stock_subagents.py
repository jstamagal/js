"""The stock subagents `look`, `do`, `check` and `custom`, and what makes them:
agent.yaml `read_only:` and `snippets:`, and the MODEL_ROLES role of a
subagent's name."""

from __future__ import annotations

import http.server
import os
import socket
import threading
from pathlib import Path

import pytest
from jail_probe import bwrap_starts, needs_bwrap
from test_subagent_defaults import _run, child_turns, parent_cfg  # noqa: F401 - fixtures

from js import (
    agent_catalog,
    agent_files,
    config,
    jail,
    model_roles,
    paths,
    persona,
    verify,
)
from js.toolkit import ToolContext, call_tool, subagents
from js.toolkit.registry import registry_for_roots

SHAPES = ("check", "custom", "do", "look")


def _stock(name: str) -> persona.PromptSpec:
    return persona.load_agent_prompt_spec(f"subagents/{name}", (paths.stock_agents_dir(),))


def _surface(spec: persona.PromptSpec):
    return registry_for_roots((paths.stock_agents_dir(),)).select(
        spec.tool_selectors, subagents=spec.subagents, read_only=spec.read_only)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --- the four ----------------------------------------------------------------

def test_the_stock_subagents_are_four_and_only_their_roles_choose_a_model():
    assert tuple(subagents.callable_names((paths.stock_agents_dir(),))) == SHAPES
    listed = ["cpa/claude-opus-5-6", "cpa/gpt-6.3-astra", "cpa/gpt-6.1-terra"]
    chosen = {}
    for name in SHAPES:
        spec = _stock(name)
        assert (spec.model, spec.reasoning_effort) == ("", None), name
        chosen[name] = model_roles.resolve(name, {}, known=listed)
        # On a machine with none of the stock models the role is no other's:
        # the subagent runs on its parent's.
        assert model_roles.resolve(name, {"MODEL": "local/qwen"}, known=["local/qwen"]) is None, name
    assert chosen == {"look": model_roles.Assignment("cpa/gpt-6.3-astra", "low", "look"),
                      "do": model_roles.Assignment("cpa/claude-opus-5-6", "medium", "do"),
                      "check": model_roles.Assignment("cpa/claude-opus-5-6", "medium", "check"), "custom": None}


@pytest.mark.parametrize("name", SHAPES)
def test_a_stock_subagents_prompt_leaves_no_variable_unexpanded(name):
    # A `%%NAME%%` in a code span is kept as written.
    spec = persona.load_configured_prompt_spec(config.from_env(agent_id=f"subagents/{name}", save_session=False))
    assert "%%" not in spec.system and "{{" not in spec.system


def test_look_has_no_tool_that_can_write():
    surface = _surface(_stock("look"))

    assert {"read", "fs_search", "shell", "fetch"} <= set(surface.by_name)
    assert all(tool.read_only for tool in surface.tools)
    assert not surface.mcp.reaches("anything") and not surface.mcp.admits("anything__tool", "anything")


# --- read_only: ----------------------------------------------------------------

def test_a_read_only_agent_keeps_only_what_its_tools_do_without_writing():
    entries = ["read", "write", "patch", "kernel:lazy", "task", "terminal_session", "fetch", "browse", "shell"]
    surface = registry_for_roots((paths.stock_agents_dir(),)).select(entries, read_only=True)

    assert set(surface.by_name) == {"read", "fetch", "browse", "shell"}
    assert surface.lazy == frozenset()


@pytest.fixture
def server():
    """An HTTP server that records the methods it was asked for."""
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            seen.append(self.command)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"hello")

        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/", seen
    httpd.shutdown()
    httpd.server_close()


def test_a_read_only_fetch_reads_and_neither_saves_nor_posts(server, tmp_path):
    url, seen = server
    fetch = registry_for_roots((paths.stock_agents_dir(),)).select(["fetch"], read_only=True).resolve("fetch")
    context = ToolContext(cwd=tmp_path)

    assert "hello" in call_tool(fetch, {"url": url}, context)
    assert call_tool(fetch, {"url": url, "save": "page.txt"}, context).startswith("ERROR")
    assert call_tool(fetch, {"url": url, "method": "POST", "body": "x"}, context).startswith("ERROR")
    assert seen == ["GET"] and not list(tmp_path.glob("page*"))


@pytest.fixture(params=["free", "jailed"])
def read_only_shell(request, tmp_path, monkeypatch):
    """Runs a command in a read-only agent's shell, in a project holding one
    file, without a jail and in one."""
    project = tmp_path / "project"
    _write(project / "kept.txt", "as it was\n")
    monkeypatch.chdir(project)
    if request.param == "jailed":
        if not bwrap_starts():
            pytest.skip("bubblewrap cannot start a jail here")
        jail.enter(project)
    shell = registry_for_roots((paths.stock_agents_dir(),)).select(["shell"], read_only=True).resolve("shell")
    context = ToolContext(cwd=project)
    return lambda command, **args: call_tool(shell, {"command": command, **args}, context)


@needs_bwrap
def test_a_read_only_shell_reads_and_computes(read_only_shell):
    assert "as it was" in read_only_shell("cat kept.txt")
    assert "\n3\n" in "\n" + read_only_shell("echo $((1+2)) > $TMPDIR/sum && cat $TMPDIR/sum")


@needs_bwrap
def test_a_read_only_shell_changes_no_file(read_only_shell):
    # The argument is no parameter of the tool: a model cannot turn it off.
    read_only_shell("echo x >> kept.txt; rm -f kept.txt; touch new.txt; chmod 000 kept.txt", read_only=False)

    assert Path("kept.txt").read_text() == "as it was\n"
    assert os.listdir() == ["kept.txt"] and os.access("kept.txt", os.R_OK)


@needs_bwrap
def test_a_read_only_shell_reaches_no_network_process_or_service(read_only_shell, server):
    url, seen = server
    with socket.socket(socket.AF_UNIX) as service:
        service.bind("service.sock")
        service.listen()
        connect = "import socket; socket.socket(socket.AF_UNIX).connect('service.sock')"
        assert "PermissionError" in read_only_shell(f'python3 -c "{connect}"')
    get = f"import urllib.request; print(urllib.request.urlopen({url!r}, timeout=2).read())"
    assert "hello" not in read_only_shell(f'python3 -c "{get}"') and seen == []
    assert "reached" not in read_only_shell(f"kill -0 {os.getpid()} && echo reached")


def test_a_read_only_shell_without_bwrap_is_refused(tmp_path, monkeypatch):
    shell = registry_for_roots((paths.stock_agents_dir(),)).select(["shell"], read_only=True).resolve("shell")
    monkeypatch.setattr(jail.shutil, "which", lambda name, **kw: None if name == "bwrap" else f"/bin/{name}")

    result = call_tool(shell, {"command": f"touch {tmp_path}/made"}, ToolContext(cwd=tmp_path))

    assert result.startswith("ERROR") and "bwrap" in result and not (tmp_path / "made").exists()


# --- snippets: -----------------------------------------------------------------

@pytest.fixture
def agent(tmp_path):
    root = tmp_path / "agents"
    _write(root / "worker" / "01-prompt.md", "MY PROMPT\n")
    _write(root / "worker" / "agent.yaml", "snippets: [second, first, where-env]\n")
    snippets = paths.etc_dir() / "snippets"
    for name in ("first", "second", "where-env"):
        _write(snippets / f"{name}.md", f"{name} snippet\n")
    return root


def test_the_prompt_ends_with_the_snippets_agent_yaml_lists_in_order(agent):
    spec = persona.load_agent_prompt_spec("worker", (agent,))
    assert spec.system.split("\n\n") == ["MY PROMPT", "second snippet", "first snippet", "where-env snippet\n"]
    # --no-env leaves out an env snippet as it does an env file, --system-prompt replaces the rest.
    assert "where-env" not in persona.load_agent_prompt_spec("worker", (agent,), env=False).system
    replaced = persona.load_agent_prompt_spec("worker", (agent,), prompt="THEIRS").system
    assert replaced.split("\n\n") == ["THEIRS", "where-env snippet\n"]


def test_a_snippet_in_the_home_replaces_the_stock_one_in_every_agent_that_lists_it():
    name = _stock("look").snippets[0]
    _write(paths.etc_dir() / "snippets" / f"{name}.md", "MINE\n")

    listing = [shape for shape in SHAPES if name in _stock(shape).snippets]
    assert len(listing) > 1 and all("MINE" in _stock(shape).system for shape in listing)


def test_an_agent_listing_a_snippet_that_is_not_there_does_not_load(agent):
    _write(agent / "worker" / "agent.yaml", "snippets: [nowhere]\n")
    [entry] = agent_catalog.entries((agent,), names=["worker"])
    assert [problem.code for problem in entry.problems] == ["load"] and "nowhere" in entry.problems[0].detail


@pytest.mark.parametrize("text", ["snippets: first\n", "snippets: [1]\n", "read_only: sure\n"])
def test_a_bad_snippets_or_read_only_value_does_not_load(tmp_path, text):
    with pytest.raises(ValueError, match=agent_files.AGENT_MANIFEST):
        persona.load_agent_manifest(_write(tmp_path / agent_files.AGENT_MANIFEST, text))


# --- the role --------------------------------------------------------------------

def test_a_subagent_runs_on_the_role_of_its_name(parent_cfg, child_turns, tmp_path):  # noqa: F811
    cfg = parent_cfg("model: testes/yaml-model\nreasoning: low\ntools: []\n")
    cfg.settings["MODEL_ROLES"] = {"worker": {"model": "testes/role-model", "effort": "xhigh"}}

    _result, events = _run(cfg, tmp_path)
    (start,) = events.named("subagent_start")
    assert (start["model"], start["effort"]) == ("role-model", "xhigh")
    assert (start["model_from"], start["effort_from"]) == ("role", "role")

    # The model one call names beats the role, its effort too.
    _result, events = _run(cfg, tmp_path, model="testes/task-model")
    (start,) = events.named("subagent_start")
    assert (start["model"], start["model_from"]) == ("task-model", "task")
    assert (start["effort"], start["effort_from"]) == ("low", "agent.yaml")


@pytest.mark.parametrize(("role", "inherit"), [
    ({"model": "claude-opus >= 99", "effort": "xhigh"}, False),   # nothing here is one
    ({"model": "testes/role-model", "effort": "xhigh"}, True),
])
def test_a_role_with_nothing_here_or_left_aside_leaves_the_parents_model_and_effort(parent_cfg, child_turns,  # noqa: F811
                                                                                    tmp_path, role, inherit):
    cfg = parent_cfg(prefer_inherit=inherit)
    cfg.settings["MODEL_ROLES"] = {"worker": role}

    _result, events = _run(cfg, tmp_path)
    (start,) = events.named("subagent_start")
    assert (start["model"], start["effort"]) == ("parent-model", "low")
    assert (start["model_from"], start["effort_from"]) == ("parent", "parent")


def test_verify_names_a_role_nothing_runs_but_not_a_subagents_that_has_the_main_model():
    live = {"MODEL_ROLES": {"look": "claude-opus >= 99", "slow": "claude-opus >= 99", "do": "nowhere/model"}}
    told = verify._idle_roles(live, None)
    assert [line.split(":")[0].split()[-1] for line in told] == ["slow", "do"]


def test_a_role_that_names_no_effort_leaves_it_to_the_agent_and_its_parent(parent_cfg, child_turns, tmp_path):  # noqa: F811
    cfg = parent_cfg()
    cfg.settings["MODEL_ROLES"] = {"worker": ["testes/first", "testes/second"], "other": "testes/other"}

    _result, events = _run(cfg, tmp_path)
    (start,) = events.named("subagent_start")
    assert (start["model"], start["model_from"]) == ("first", "role")
    assert (start["effort"], start["effort_from"]) == ("low", "parent")
