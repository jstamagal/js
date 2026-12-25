"""Which layer directories and files each agent is assembled from, seen through
the public entries: `config.from_env` with `persona.load_configured_prompt_spec`,
`--list-agents`, `--verify` and the tool registry a run selects from."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from js import cli, config, paths, persona
from js.cli_options import RunOptions, invocation
from js.toolkit.registry import registry_for_roots

STOCK, HOME, PROJECT = "stock", "home", "project"

# agent -> layer -> {filename: text}; an empty mapping is an empty directory.
AGENTS = {
    "prompt-only": {STOCK: {"01-prompt.md": "stock prompt"}, HOME: {"01-prompt.md": "home prompt"}},
    "yaml-only": {STOCK: {"01-prompt.md": "stock prompt", "agent.yaml": "model: stock-model\n"},
                  PROJECT: {"agent.yaml": "model: project-model\n"}},
    "both": {STOCK: {"01-prompt.md": "stock prompt", "agent.yaml": "model: stock-model\n"},
             HOME: {"01-prompt.md": "home prompt", "agent.yaml": "model: home-model\n"}},
    "shadowed": {STOCK: {"01-prompt.md": "stock prompt", "02-env.md": "stock env"}, HOME: {"02-env.md": "home env"}},
    "manifest": {HOME: {"agent.yaml": "model: home-model\n"}},
    "one-layer": {PROJECT: {"01-prompt.md": "project prompt"}},
    "empty": {HOME: {}},
    "notes": {STOCK: {"01-prompt.md": "stock prompt"}, PROJECT: {"notes.txt": "not an agent file"}},
}

# agent -> (layers in prompts_dir, assembled system prompt without the space around it, agent.yaml model).
# The nearest layer holding the agent supplies all of it.
ASSEMBLED = {
    "prompt-only": ((HOME,), "home prompt", ""),
    "yaml-only": ((PROJECT,), "", "project-model"),
    "both": ((HOME,), "home prompt", "home-model"),
    "shadowed": ((HOME,), "home env", ""),
    "manifest": ((HOME,), "", "home-model"),
    "one-layer": ((PROJECT,), "project prompt", ""),
    "empty": ((HOME,), "", ""),
    "notes": ((PROJECT,), "", ""),
}


@pytest.fixture
def layers(tmp_path, monkeypatch):
    """A stock layer mirroring defaults/ with the fixture agents added, the
    home layer, and a project directory js runs in."""
    real = paths.defaults_dir()
    stock = tmp_path / "stock"
    stock_agents = stock / paths.AGENTS_REL
    stock_agents.mkdir(parents=True)
    for source, target in ((real, stock), (real / "etc", stock / "etc"), (paths.stock_agents_dir(), stock_agents)):
        for entry in source.iterdir():
            if not (target / entry.name).exists() and not entry.is_symlink():
                (target / entry.name).symlink_to(entry)
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    roots = {STOCK: stock_agents, HOME: paths.global_agents_dir(), PROJECT: project / ".js" / "etc" / "agents"}
    for agent, by_layer in AGENTS.items():
        for layer, files in by_layer.items():
            directory = roots[layer] / agent
            directory.mkdir(parents=True)
            for name, text in files.items():
                (directory / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(paths, "defaults_dir", lambda: stock)
    monkeypatch.chdir(project)
    return roots


def _listed(capsys) -> list[str]:
    return [agent["name"] for agent in json.loads(capsys.readouterr().out)["agents"]]


def _layer(roots, directory):
    return next(layer for layer, root in roots.items() if directory.parent == root)


@pytest.mark.parametrize("agent", sorted(AGENTS))
def test_agent_is_assembled_from_its_layers(layers, agent):
    cfg = config.from_env(agent_id=agent, cwd=Path.cwd(), save_session=False)
    spec = persona.load_configured_prompt_spec(cfg, expand=False)
    expected_layers, system, model = ASSEMBLED[agent]
    assert tuple(_layer(layers, directory) for directory in cfg.prompts_dir) == expected_layers
    assert (spec.system.strip(), spec.model) == (system, model)


def test_chat_takes_the_agent_prompt_from_its_layers_without_env(layers):
    (layers[HOME] / "shadowed" / "01-prompt.md").write_text("home prompt", encoding="utf-8")
    with invocation(RunOptions(chat=True, agent="shadowed")):
        cfg = config.from_env(agent_id="shadowed", cwd=Path.cwd(), save_session=False)
        assert persona.load_configured_prompt_spec(cfg, expand=False).system.strip() == "home prompt"
    cfg = config.from_env(agent_id="shadowed", cwd=Path.cwd(), save_session=False)
    assert persona.load_configured_prompt_spec(cfg, expand=False).system.split() == ["home", "prompt", "home", "env"]


def test_missing_agent_names_every_directory_searched(layers):
    cfg = config.from_env(agent_id="missing", cwd=Path.cwd(), save_session=False)
    searched = tuple(root / "missing" for root in layers.values())
    assert cfg.prompts_dir == searched
    with pytest.raises(FileNotFoundError) as error:
        persona.load_configured_prompt_spec(cfg, expand=False)
    assert "missing" in str(error.value)
    assert all(str(directory) in str(error.value) for directory in searched)


def test_list_agents_is_every_agent_directory_of_every_layer(layers, capsys):
    assert cli.main(["--list-agents", "--json"]) == 0
    stock = {name for name, _ in paths.walk_agent_dirs(layers[STOCK])}
    assert sorted(_listed(capsys)) == sorted(stock | set(AGENTS))


def test_nested_agents_resolve_by_full_name_across_layers(layers, capsys):
    child = layers[HOME] / "meta" / "worker"
    child.mkdir(parents=True)
    (child / "prompt.md").write_text("home child")
    (child / "agent.yaml").write_text("model: home-model")
    project_child = layers[PROJECT] / "meta" / "worker"
    leaf = project_child / "group" / "leaf"
    leaf.mkdir(parents=True)
    (leaf / "user.md").write_text("leaf exchange")
    (project_child / "notes.txt").write_text("resource")

    assert cli.main(["--list-agents", "--json"]) == 0
    assert sorted(name for name in _listed(capsys) if name.startswith("meta")) == ["meta/worker", "meta/worker/group/leaf"]
    roots = tuple(layers.values())
    assert paths.agent_dirs("meta/worker", roots) == (child,)
    assert paths.agent_dirs("meta/worker/group/leaf", roots) == (leaf,)
    assert cli.main(["--verify", "meta/worker/group", "--json"]) == 1
    capsys.readouterr()

    (project_child / "agent.yaml").write_text("model: project-model")
    cfg = config.from_env(agent_id="meta/worker", save_session=False)
    spec = persona.load_configured_prompt_spec(cfg, expand=False)
    assert (cfg.prompts_dir, spec.system.strip(), spec.model) == ((project_child,), "", "project-model")


@pytest.mark.parametrize("agent", ["/meta", "meta/", "meta//worker", "meta/../worker", "/tmp/meta", "meta:worker"])
def test_invalid_qualified_agent_ids_are_rejected(layers, agent):
    with pytest.raises(ValueError):
        config.from_env(agent_id=agent, save_session=False)


def test_nested_agent_without_explicit_roots_uses_stock_root():
    cfg = config.Config(model="m", agent_id="meta/worker")
    root = paths.stock_agents_dir()
    assert cfg.prompts_dir == root / "meta" / "worker"
    assert persona.config_roots(cfg) == (root,)


def test_verify_reads_every_layer_of_every_agent(layers, capsys):
    (layers[PROJECT] / "broken").mkdir()
    (layers[PROJECT] / "broken" / "agent.yaml").write_text("model: [\n", encoding="utf-8")
    cli.main(["--verify", "--json"])
    errors = json.loads(capsys.readouterr().out)["errors"]
    effective = {agent: layers[ASSEMBLED[agent][0][0]] / agent for agent in AGENTS}
    shadowed = [roots / agent for agent in AGENTS for roots in layers.values() if roots / agent != effective[agent]]
    assert not [error for error in errors if any(error.startswith(f"{path}:") for path in shadowed)]
    assert [error for error in errors if error.startswith(f"{layers[PROJECT] / 'broken'}:")]


def test_verify_of_a_missing_agent_names_every_directory_searched(layers, capsys):
    assert cli.main(["--verify", "missing", "--json"]) == 1
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert len(errors) == 1
    assert all(str(root / "missing") in errors[0] for root in layers.values())


def test_the_task_tool_offers_only_the_agents_under_subagents(layers):
    from js.toolkit.registry import _agent_directories, described_agents

    cfg = config.from_env(cwd=Path.cwd(), save_session=False)
    registry = registry_for_roots(cfg.prompt_roots)
    offered = {name for name, _ in described_agents(_agent_directories(cfg.prompt_roots))}
    assert offered == {name.removeprefix("subagents/") for name, _ in paths.walk_agent_dirs(layers[STOCK])
                       if name.startswith("subagents/")}
    assert offered
    assert not [tool for tool in registry.tools if tool.source == "agent"]


def test_a_lone_agent_directory_without_prompt_or_manifest_is_an_agent(tmp_path):
    directory = tmp_path / "bare"
    directory.mkdir()
    (directory / "notes.txt").write_text("not an agent file", encoding="utf-8")
    cfg = config.Config(model="m", agent_id="bare", prompts_dir=directory)
    spec = persona.load_configured_prompt_spec(cfg, expand=False)
    assert (spec.system.strip(), spec.tool_selectors) == ("", ())
