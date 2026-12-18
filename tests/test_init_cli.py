"""`js init`, `js init --full` and `js init agent NAME`."""

from __future__ import annotations

import datetime
import json
import subprocess
from pathlib import Path
from string import Template

import pytest

from js import config, entry, init_cli, paths, persona, settings
from js.toolkit import policy, registry
from js.toolkit.registry import build_default_registry

_SKELETON = {".js/settings.json", ".js/jsrc", *(f".js/{name}/.gitkeep" for name in init_cli.PROJECT_DIRS)}
_FULL = {"README.md", "LICENSE", ".gitignore"}


@pytest.fixture
def project(tmp_path, monkeypatch):
    """An empty directory outside any repository, below a temporary home."""
    directory = tmp_path / "proj"
    directory.mkdir()
    monkeypatch.chdir(directory)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return directory


def _files(directory: Path) -> set[str]:
    return {str(path.relative_to(directory)) for path in directory.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(directory).parts[:1]}


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=False)


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {rel: (directory / rel).read_bytes() for rel in _files(directory)}


def test_init_makes_a_repository_and_the_skeleton(project):
    assert entry.main(["init"]) == 0
    assert (project / ".git").is_dir()
    assert _files(project) == _SKELETON
    assert (project / ".js/jsrc").read_bytes() == b""
    for name in init_cli.PROJECT_DIRS:
        assert (project / ".js" / name).is_dir()
    for name, target in paths.LAYER_LINKS:
        assert (project / ".js" / name).readlink() == target


def test_init_inside_a_repository_does_not_run_git_init(project, monkeypatch):
    _git(project, "init", "-q")
    head = (project / ".git/HEAD").read_bytes()
    sub = project / "sub"
    sub.mkdir()
    (project / ".git/js-marker").write_text("kept")
    monkeypatch.chdir(sub)
    assert entry.main(["init"]) == 0
    assert not (sub / ".git").exists()
    assert (project / ".git/js-marker").read_text() == "kept"
    assert (project / ".git/HEAD").read_bytes() == head
    assert _files(sub) == _SKELETON


def test_init_twice_changes_nothing(project):
    assert init_cli.run_init(full=False) == 0
    (project / ".js/jsrc").write_text("set MODEL mine/model\n")
    before = _snapshot(project)
    assert init_cli.run_init(full=False) == 0
    assert _snapshot(project) == before


def test_init_leaves_existing_parts_alone_and_fills_the_rest(project):
    (project / ".js/etc/agents").mkdir(parents=True)
    (project / ".js/jsrc").write_text("set MODEL mine/model\n")
    assert init_cli.run_init(full=False) == 0
    assert (project / ".js/jsrc").read_text() == "set MODEL mine/model\n"
    # An existing directory gets nothing added to it.
    assert list((project / ".js/etc/agents").iterdir()) == []
    for name in ("lib/skills", "etc/commands", "bin"):
        assert (project / ".js" / name / ".gitkeep").is_file()


def test_init_does_not_write_through_a_dangling_symlink(project, tmp_path):
    (project / ".js").mkdir()
    target = tmp_path / "elsewhere"
    (project / ".js/jsrc").symlink_to(target)
    assert init_cli.run_init(full=False) == 0
    assert not target.exists()
    assert (project / ".js/jsrc").is_symlink()


@pytest.mark.parametrize("target_exists", [True, False])
@pytest.mark.parametrize("full", [True, False])
def test_project_init_leaves_a_dot_js_symlink_and_its_target_alone(project, tmp_path, full, target_exists):
    target = tmp_path / "shared-js"
    if target_exists:
        target.mkdir()
        (target / "marker").write_bytes(b"shared settings")
    layer = project / ".js"
    layer.symlink_to(target, target_is_directory=True)

    assert entry.main(["init", *(["--full"] if full else [])]) == 0

    assert layer.readlink() == target
    if target_exists:
        assert _snapshot(target) == {"marker": b"shared settings"}
        assert list(target.iterdir()) == [target / "marker"]
    else:
        assert not target.exists()
    assert (project / ".git").is_dir()
    assert _files(project) == (_FULL if full else set())


def test_init_recognizes_a_symlink_to_the_selected_home(project, tmp_path, monkeypatch):
    home = tmp_path / "selected-home"
    monkeypatch.setenv("JS_HOME", str(home))
    layer = project / ".js"
    layer.symlink_to(home, target_is_directory=True)

    assert entry.main(["init"]) == 0

    assert layer.readlink() == home
    assert (home / "jsrc").is_file()
    assert not (project / ".git").exists()


def test_init_refuses_where_dot_js_is_the_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.chdir(tmp_path)
    assert (tmp_path / ".js").resolve() == paths.home().resolve()
    assert init_cli.run_init(full=True) != 0
    assert not (tmp_path / ".git").exists()
    assert not (tmp_path / "README.md").exists()


def test_an_empty_project_jsrc_is_an_empty_layer(project):
    paths.global_config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.global_config_file().write_text("set MODEL home/model\nset BANNER >>>\n")
    without = config.run_settings(project)
    assert init_cli.run_init(full=False) == 0
    assert project / ".js/jsrc" in config.config_files(project)
    assert project / ".js/settings.json" in config.config_files(project)
    within = config.run_settings(project)
    assert settings.knob(within, "MODEL") == "home/model"
    assert settings.knob(within, "BANNER") == ">>>"
    assert within == without


def test_the_skeleton_adds_no_agent_command_skill_or_tool(project):
    from js import prompt_commands, skills
    from js.toolkit import toolbox

    def seen():
        catalog = skills.discover_skills(project)
        return (paths.agent_names(), sorted(prompt_commands.discover(project)),
                sorted(toolbox.discover(project)), sorted(record.metadata.name for record in catalog._records.values()))

    before = seen()
    assert init_cli.run_init(full=False) == 0
    assert seen() == before


def test_init_full_adds_readme_license_gitignore(project):
    _git(project, "init", "-q")
    _git(project, "config", "user.name", "Ada Example")
    assert entry.main(["init", "--full"]) == 0
    assert _files(project) == _SKELETON | _FULL
    assert "proj" in (project / "README.md").read_text()
    license_text = (project / "LICENSE").read_text()
    assert "MIT" in license_text
    assert "Ada Example" in license_text
    assert str(datetime.date.today().year) in license_text


def test_init_full_license_falls_back_to_the_os_user(project, monkeypatch):
    monkeypatch.setattr(init_cli.getpass, "getuser", lambda: "osuser")
    assert init_cli.run_init(full=True) == 0
    assert "osuser" in (project / "LICENSE").read_text()


def test_init_full_never_overwrites(project):
    for name in _FULL:
        (project / name).write_text("mine\n")
    assert init_cli.run_init(full=True) == 0
    for name in _FULL:
        assert (project / name).read_text() == "mine\n"


def test_the_gitignore_ignores_secrets_and_local_settings_only(project):
    assert init_cli.run_init(full=True) == 0
    for rel in (".env", ".env.local", ".js/jsrc.local", ".js/settings.local.json", "node_modules/x", "__pycache__/x.pyc", ".venv/x", "a.log"):
        assert _git(project, "check-ignore", "-q", rel).returncode == 0, rel
    for rel in (".env.example", ".js/jsrc", ".js/settings.json", ".js/etc/agents/.gitkeep", ".js/bin/.gitkeep", "README.md", "LICENSE"):
        assert _git(project, "check-ignore", "-q", rel).returncode == 1, rel


def test_init_agent_makes_the_agent_in_the_home(project):
    assert entry.main(["init", "agent", "dan"]) == 0
    agent = paths.global_agents_dir() / "dan"
    assert {path.name for path in agent.iterdir()} == {"agent.yaml", "01-prompt.md"}
    assert "dan" in paths.agent_names()
    spec = persona.load_agent_manifest(agent / "agent.yaml")
    assert spec.tool_selectors == _scaffold_manifest(project).tool_selectors
    assert (spec.kind, spec.description) == ("", "")
    assert (agent / "01-prompt.md").read_bytes() == b""
    assert persona.load_agent_prompt_spec("dan", (paths.global_agents_dir(),)).system.strip() == ""


def test_init_agent_flags_set_the_manifest_and_the_prompt(project):
    assert entry.main(["init", "agent", "-t", "shell:eager,kernel:eager", "-m", "some-model",
                       "--secondary-model", "small-model", "-r", "high", "--max-tokens", "900",
                       "-p", "Review diffs.", "dan"]) == 0
    agent = paths.global_agents_dir() / "dan"
    spec = persona.load_agent_manifest(agent / "agent.yaml")
    assert spec.tool_selectors == ("shell:eager", "kernel:eager")
    assert (spec.model, spec.secondary_model, spec.reasoning_effort) == ("some-model", "small-model", "high")
    assert spec.max_output_tokens == 900
    assert (agent / "01-prompt.md").read_text() == "Review diffs.\n"


def _chosen(agent: str) -> policy.Selection:
    spec = persona.load_agent_manifest(paths.global_agents_dir() / agent / "agent.yaml")
    return policy.select(build_default_registry().tools, spec.tool_selectors, policy.ToolsConfig(), warn=False)


@pytest.mark.parametrize("tools", ["*:ban, shell fetch:lazy, tag:read_only:lazy", "*:ban,shell,fetch:lazy,tag:read_only:lazy"])
def test_init_agent_tools_take_the_policy_grammar(project, tools):
    assert entry.main(["init", "agent", "-t", tools, "dan"]) == 0
    chosen = _chosen("dan")
    read_only = {tool.name for tool in build_default_registry().tools if tool.read_only}
    assert chosen.eager == {"shell"}
    assert chosen.lazy == read_only | {"fetch"}


def test_init_agent_tools_without_a_modifier_are_eager(project):
    assert entry.main(["init", "agent", "-t", "shell,fs_*,patch:lazy", "dan"]) == 0
    chosen = _chosen("dan")
    assert {"shell", "fs_search"} <= chosen.eager and "patch" not in chosen.eager
    assert chosen.lazy == {"patch"}


@pytest.mark.parametrize("tools", ["shell:weird", "tag:web:lazy", ":lazy", "shell:"])
def test_init_agent_refuses_tools_it_cannot_read(project, tools, capsys):
    with pytest.raises(SystemExit) as refused:
        entry.main(["init", "agent", "-t", tools, "dan"])
    assert refused.value.code == 2
    assert "-t: tool entry" in capsys.readouterr().err
    assert not (paths.global_agents_dir() / "dan").exists()


def test_init_agent_without_tools_keeps_the_scaffold_tools(project):
    assert entry.main(["init", "agent", "-m", "some-model", "dan"]) == 0
    spec = persona.load_agent_manifest(paths.global_agents_dir() / "dan/agent.yaml")
    assert spec.tool_selectors == _scaffold_manifest(project).tool_selectors
    assert spec.model == "some-model"


def test_init_agent_json_is_the_whole_order(project):
    order = {"agent": "dan", "tools": ["*:ban", "shell", "kernel:lazy"], "model": "some-model", "reasoning": "low",
             "sampling": {"temperature": 0.3}, "prompt": "Hello."}
    assert entry.main(["init", "agent", "-j", json.dumps(order)]) == 0
    agent = paths.global_agents_dir() / "dan"
    spec = persona.load_agent_manifest(agent / "agent.yaml")
    chosen = _chosen("dan")
    assert (chosen.eager, chosen.lazy) == ({"shell"}, {"kernel"})
    assert (spec.model, spec.reasoning_effort) == ("some-model", "low")
    assert spec.sampling == {"temperature": 0.3}
    assert (agent / "01-prompt.md").read_text() == "Hello.\n"


def test_init_agent_json_takes_the_name_from_the_command_line(project):
    assert entry.main(["init", "agent", "-j", '{"model": "some-model"}', "dan"]) == 0
    assert persona.load_agent_manifest(paths.global_agents_dir() / "dan/agent.yaml").model == "some-model"


@pytest.mark.parametrize("argv", [
    ["-j", '{"agent": "dan"}', "-p", "x"],
    ["-j", '{"agent": "dan"}', "eve"],
    ["-j", "[1]"],
    ["-j", "{not json"],
    ["-j", "{}"],
    [],
])
def test_init_agent_refuses_a_bad_command_line(project, argv):
    with pytest.raises(SystemExit) as refused:
        entry.main(["init", "agent", *argv])
    assert refused.value.code == 2
    assert not paths.global_agents_dir().exists() or not any(paths.global_agents_dir().iterdir())


@pytest.mark.parametrize("order", [{"agent": "dan", "tools": {"shell": "eager"}}, {"agent": "dan", "colour": 1},
                                   {"agent": "dan", "tools": ["shell:weird"]}, {"agent": "dan", "tools": [None]},
                                   {"agent": "dan", "tools": "shell:eager"},
                                   {"agent": "dan", "max_tokens": "many"}])
def test_init_agent_refuses_a_bad_manifest_and_makes_nothing(project, order):
    assert entry.main(["init", "agent", "-j", json.dumps(order)]) == 1
    assert not (paths.global_agents_dir() / "dan").exists()


def _scaffold_manifest(directory: Path) -> persona.PromptSpec:
    """The stock scaffold agent.yaml with its holes left blank, loaded."""
    text = (paths.defaults_dir() / "scaffold/agent.yaml").read_text(encoding="utf-8")
    rendered = directory / "scaffold-agent.yaml"
    rendered.write_text(Template(text).safe_substitute(kind="", description=""), encoding="utf-8")
    return persona.load_agent_manifest(rendered)


@pytest.mark.parametrize("description", ["Reads the tree: returns a map", "two\nlines and a \"quote\""])
def test_init_agent_declares_the_kind_and_description_given(project, description):
    assert entry.main(["init", "agent", "dan", "--kind", "subagent", "--description", description]) == 0
    spec = persona.load_agent_manifest(paths.global_agents_dir() / "dan/agent.yaml")
    assert (spec.kind, spec.description) == ("subagent", " ".join(description.split()))


def test_init_agent_refuses_an_unknown_kind(project):
    with pytest.raises(SystemExit) as refused:
        entry.main(["init", "agent", "dan", "--kind", "persona"])
    assert refused.value.code == 2
    assert not (paths.global_agents_dir() / "dan").exists()


def test_init_agent_respects_the_home_flag(project, tmp_path):
    other = tmp_path / "other-home"
    assert entry.main(["--home", str(other), "init", "agent", "dan"]) == 0
    assert (other / "etc/agents/dan/agent.yaml").is_file()


def test_init_agent_makes_a_nested_agent(project):
    assert init_cli.run_init_agent("meta/child") == 0
    assert (paths.global_agents_dir() / "meta/child/agent.yaml").is_file()
    assert "meta/child" in paths.agent_names()


def test_init_agent_refuses_an_existing_agent(project):
    agent = paths.global_agents_dir() / "dan"
    agent.mkdir(parents=True)
    (agent / "01-prompt.md").write_text("mine\n")
    assert entry.main(["init", "agent", "dan"]) != 0
    assert {path.name for path in agent.iterdir()} == {"01-prompt.md"}
    assert (agent / "01-prompt.md").read_text() == "mine\n"


@pytest.mark.parametrize("name", ["bad name", "../up", "a::b", ""])
def test_init_agent_refuses_an_invalid_name(project, name):
    before = sorted(paths.global_agents_dir().rglob("*")) if paths.global_agents_dir().exists() else []
    assert entry.main(["init", "agent", name]) != 0
    after = sorted(paths.global_agents_dir().rglob("*")) if paths.global_agents_dir().exists() else []
    assert after == before


def test_init_agent_proceeds_over_a_stock_name(project):
    assert init_cli.run_init_agent("slim") == 0
    assert (paths.global_agents_dir() / "slim/agent.yaml").is_file()
    assert (paths.defaults_dir() / "agents/slim/02-env.md").is_file()


def test_a_home_scaffold_template_replaces_the_stock_one(project):
    own = paths.etc_dir() / "scaffold/agent.yaml"
    own.parent.mkdir(parents=True)
    own.write_text("# ${name} stays\nkind: ${kind}\ntools:\n  - read:eager\n")
    assert init_cli.run_init_agent("dan", kind="chat") == 0
    assert (paths.global_agents_dir() / "dan/agent.yaml").read_text() == (
        "# ${name} stays\nkind: chat\ntools:\n  - read:eager\n")


def test_every_stock_agent_template_entry_selects_a_tool(tmp_path):
    spec = _scaffold_manifest(tmp_path)
    tools = registry.build_default_registry().tools
    for rule in policy.expand(spec.tool_selectors, policy.ToolsConfig(), "scaffold"):
        # `mcp` names the MCP servers' tools, which are in no registry.
        assert not policy.names_nothing(rule, tools, ()), rule.entry.text


def test_init_refuses_json(project):
    with pytest.raises(SystemExit) as refused:
        entry.main(["init", "--json"])
    assert refused.value.code == 2
    assert not (project / ".js").exists()
