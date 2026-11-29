"""The agent catalog: what agent.yaml declares about each agent (`description:`,
`kind:`), which agents a directory tree holds (a directory that only groups
nested agents is a namespace, not an agent), each agent's health with the
check that failed, the `--list-agents` filter, and where the model reads a
description: the named-agent tool."""
from __future__ import annotations

import json

import pytest

from js import agent_catalog, cli, config, logins, paths, persona, providers
from js.toolkit import descriptions, subagents
from js.toolkit.registry import registry_for_roots


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home whose agents directory the tests fill, js run from a directory
    outside any project."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    paths.ensure_home()
    return paths.global_agents_dir()


def _agent(root, name, prompt="You are a test agent.", manifest=None):
    directory = root.joinpath(*name.split(":"))
    directory.mkdir(parents=True, exist_ok=True)
    if prompt is not None:
        _write(directory / "01-prompt.md", prompt)
    if manifest is not None:
        _write(directory / "agent.yaml", manifest)
    return directory


def _entries(**kwargs) -> dict[str, agent_catalog.Entry]:
    return {entry.name: entry for entry in agent_catalog.entries(**kwargs)}


def _codes(entry) -> list[str]:
    return [problem.code for problem in entry.problems]


# --- agent.yaml: description and kind ---------------------------------------

def test_description_and_kind_are_read_from_agent_yaml(tmp_path):
    manifest = _write(tmp_path / "agent.yaml", "description: |\n  Reads code\n  and reports.\nkind: Subagent\n")
    spec = persona.load_agent_manifest(manifest)
    assert (spec.description, spec.kind) == ("Reads code and reports.", "subagent")


@pytest.mark.parametrize("text", ["kind: persona\n", "kind: [chat]\n", "description: [a, b]\n", "description: 3\n"])
def test_an_unknown_kind_or_a_description_that_is_not_text_does_not_load(tmp_path, text):
    with pytest.raises(ValueError):
        persona.load_agent_manifest(_write(tmp_path / "agent.yaml", text))


def test_every_stock_agent_declares_what_it_is_for_and_its_kind():
    for directory in sorted((paths.defaults_dir() / "agents").iterdir()):
        spec = persona.load_agent_manifest(directory / "agent.yaml")
        assert spec.description and spec.kind, directory.name


def test_stock_agents_have_no_problem_but_an_unrouted_model(home):
    entries = {name: entry for name, entry in _entries().items() if entry.layer == agent_catalog.STOCK}
    assert entries
    assert {name: codes for name, entry in entries.items() if (codes := set(_codes(entry)) - {"model"})} == {}


# --- what is an agent --------------------------------------------------------

def test_a_directory_that_only_groups_agents_is_a_namespace_not_an_agent(home):
    _agent(home, "bench:web-art")
    _agent(home, "bench:games")
    _write(home / "bench" / "README.txt", "what these are")
    _agent(home, "meta", manifest="kind: chat\n")
    _agent(home, "meta:child")
    roots = paths.agent_roots()

    names = set(paths.agent_names(roots))
    assert {"bench:web-art", "bench:games", "meta", "meta:child"} <= names
    assert "bench" not in names
    assert "bench" not in _entries()
    assert "bench" not in {tool.name for tool in registry_for_roots(roots).tools}
    assert paths.agent_dirs("meta", roots) == (home / "meta",)
    with pytest.raises(ValueError, match="unknown agent 'bench'"):
        persona.load_agent_prompt_spec("bench", roots)


def test_a_namespace_in_a_higher_layer_does_not_replace_a_lower_agent(home, tmp_path):
    lower = tmp_path / "lower"
    _agent(lower, "group")
    _agent(home, "group:child")
    assert paths.agent_dirs("group", (lower, home)) == (lower / "group",)


def test_an_empty_directory_is_still_listed_as_an_agent_with_its_problem(home):
    (home / "blank").mkdir()
    entry = _entries()["blank"]
    assert _codes(entry) == ["empty"] and not entry.healthy


# --- health ------------------------------------------------------------------

def test_a_complete_agent_is_healthy(home):
    _agent(home, "worker", manifest="description: Does work.\nkind: subagent\ntools: [read:eager, shell:eager]\n")
    entry = _entries()["worker"]
    assert entry.healthy and entry.problems == () and entry.notes == ()
    assert (entry.description, entry.kind, entry.kind_declared, entry.layer) == (
        "Does work.", "subagent", True, agent_catalog.HOME)


def test_markdown_that_js_does_not_read_as_a_prompt_is_named(home):
    directory = _agent(home, "persona", prompt=None, manifest="tools: [read:eager]\n")
    _write(directory / "persona.md", "You are a persona.")
    _write(directory / "01-prompts.md", "Misnamed.")
    entry = _entries()["persona"]
    assert _codes(entry) == ["no-prompt"]
    assert "persona.md" in entry.problems[0].detail and "01-prompts.md" in entry.problems[0].detail


def test_a_prompt_file_with_no_text_is_no_prompt(home):
    _agent(home, "hollow", prompt="  \n\n")
    assert _codes(_entries()["hollow"]) == ["no-prompt"]


def test_an_agent_with_only_agent_yaml_has_no_prompt(home):
    _agent(home, "bare", prompt=None, manifest="tools: [read:eager]\n")
    assert _codes(_entries()["bare"]) == ["no-prompt"]


def test_symlinks_to_nothing_are_link_problems(home, tmp_path):
    directory = _agent(home, "linked")
    (directory / "02-env.md").symlink_to(tmp_path / "gone.md")
    (home / "away").symlink_to(tmp_path / "gone")
    entries = _entries()
    assert "link" in _codes(entries["linked"])
    assert str(tmp_path / "gone.md") in entries["linked"].problems[0].detail
    assert _codes(entries["away"]) == ["link"]


@pytest.mark.parametrize("files", [
    {"agent.yaml": "colour: blue\n"},
    {"agent.yaml": "tools: [\n"},
    {"00-tools.yaml": "tools: [read:eager]\n"},
])
def test_an_agent_that_does_not_load_is_a_load_problem(home, files):
    directory = _agent(home, "broken")
    for name, text in files.items():
        _write(directory / name, text)
    assert _codes(_entries()["broken"]) == ["load"]


def test_a_tool_entry_that_selects_no_tool_is_a_tool_problem(home):
    _agent(home, "typo", manifest="tools: [read:eager, bowser_probe:eager, 'wiki_*:lazy']\n")
    entry = _entries()["typo"]
    assert _codes(entry) == ["tool"]
    assert "bowser_probe" in entry.problems[0].detail


def test_an_unknown_tag_is_a_tool_problem(home):
    _agent(home, "tagged", manifest="tools: ['tag:missing']\n")
    assert _codes(_entries()["tagged"]) == ["tool"]


def test_a_tool_entry_that_runs_an_agent_of_another_kind_is_a_tool_kind_problem(home):
    _agent(home, "persona", manifest="description: Talks with the owner.\nkind: chat\n")
    _agent(home, "helper", manifest="kind: subagent\n")
    _agent(home, "undeclared")
    _agent(home, "lead", manifest="tools: [persona:eager, helper:eager, undeclared:lazy, 'persona:ban']\n")
    entry = _entries()["lead"]
    assert _codes(entry) == ["tool-kind"]
    assert "persona" in entry.problems[0].detail


def test_benchmark_files_make_a_benchmark_by_its_files(home):
    directory = _agent(home, "bench")
    _write(directory / "01-benchmark.md", "Build a thing.")
    entry = _entries()["bench"]
    assert (entry.kind, entry.kind_declared, entry.benchmarks, entry.healthy) == ("benchmark", False, 1, True)


def test_a_declared_benchmark_without_benchmarks_is_a_kind_problem(home):
    _agent(home, "nobench", manifest="kind: benchmark\n")
    assert _codes(_entries()["nobench"]) == ["kind"]


def _no_env_key(monkeypatch, provider_id):
    for name in providers.get_provider(provider_id).api_key_env:
        monkeypatch.delenv(name, raising=False)


def test_a_model_of_a_provider_with_no_login_is_a_model_problem(home, monkeypatch):
    _no_env_key(monkeypatch, "deepseek")
    _agent(home, "pinned", manifest="model: deepseek/deepseek-chat\n")
    entry = _entries()["pinned"]
    assert _codes(entry) == ["model"]
    assert "deepseek" in entry.problems[0].detail


def test_a_model_its_provider_does_not_list_is_a_model_problem(home, monkeypatch):
    _no_env_key(monkeypatch, "deepseek")
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    logins.save_model_cache({"deepseek": ["deepseek-chat"]})
    _agent(home, "listed", manifest="model: deepseek/deepseek-chat\n")
    _agent(home, "unlisted", manifest="model: deepseek/deepseek-gone\n")
    entries = _entries()
    assert entries["listed"].healthy
    assert _codes(entries["unlisted"]) == ["model"]
    assert "deepseek-gone" in entries["unlisted"].problems[0].detail


def test_a_model_whose_provider_has_no_cached_list_is_a_note(home, monkeypatch):
    _no_env_key(monkeypatch, "deepseek")
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    _agent(home, "unchecked", manifest="model: deepseek/deepseek-chat\n")
    entry = _entries()["unchecked"]
    assert entry.healthy and len(entry.notes) == 1


def test_a_model_without_a_provider_goes_to_the_configured_one(home, monkeypatch):
    _no_env_key(monkeypatch, "deepseek")
    logins.save_login(logins.Login(provider_id="deepseek", provider_api_key="sk-test"))
    logins.save_model_cache({"deepseek": ["deepseek-chat"]})
    _agent(home, "bare-model", manifest="model: deepseek-chat\n")
    assert _entries(provider="deepseek")["bare-model"].healthy
    assert _codes(_entries(provider=None)["bare-model"]) == ["model"]


def test_a_name_no_layer_has_is_a_load_problem_naming_every_directory_searched(home):
    roots = paths.agent_roots()
    [entry] = agent_catalog.entries(roots, names=["missing"])
    assert _codes(entry) == ["load"]
    assert all(str(root / "missing") in entry.problems[0].detail for root in roots)


def test_the_nearest_layer_supplies_the_entry_and_shadows_the_rest(home):
    project = paths.home().parent / "project"
    (project / ".git").mkdir(parents=True)
    _agent(home, "twice", manifest="description: home\n")
    _agent(project / ".js" / "etc" / "agents", "twice", manifest="description: project\n")
    entry = _entries(roots=paths.agent_roots(project))["twice"]
    assert (entry.layer, entry.description, entry.shadows) == (agent_catalog.PROJECT, "project", (home / "twice",))


# --- the filter --------------------------------------------------------------

@pytest.fixture
def catalog(home):
    _agent(home, "worker", manifest="kind: subagent\n")
    _agent(home, "persona", manifest="kind: chat\n")
    _agent(home, "plain")
    (home / "blank").mkdir()
    _agent(home, "suite:one", manifest="kind: subagent\n")
    _agent(home, "suite:deep:two")
    return _entries()


@pytest.mark.parametrize("text, expected", [
    ("subagent", {"worker", "suite:one"}),
    ("subagent,chat", {"worker", "suite:one", "persona"}),
    ("none,unhealthy", {"blank"}),
    ("suite:", {"suite:one", "suite:deep:two"}),
    ("suite:deep:", {"suite:deep:two"}),
    ("suite:,subagent", {"suite:one"}),
    ("p*", {"persona", "plain"}),
    ("unhealthy", {"blank"}),
])
def test_a_filter_keeps_the_agents_every_named_sort_admits(catalog, text, expected):
    terms = agent_catalog.parse_filter(text)
    kept = {name for name, entry in catalog.items() if agent_catalog.matches(entry, terms)}
    assert kept & {"worker", "persona", "plain", "blank", "suite:one", "suite:deep:two"} == expected


# --- --list-agents -------------------------------------------------------------

def test_list_agents_json_carries_the_catalog(catalog, capsys):
    assert cli.main(["--list-agents", "subagent", "--json"]) == 0
    agents = {agent["name"]: agent for agent in json.loads(capsys.readouterr().out)["agents"]}
    assert {"worker", "suite:one"} <= set(agents)
    assert all(agent["kind"] == "subagent" for agent in agents.values())
    assert agents["suite:one"]["namespace"] == "suite"
    assert set(agents["worker"]) >= {"description", "kind", "kind_declared", "healthy", "problems", "layer", "path"}


def test_list_agents_text_shows_each_problem_with_its_agent(catalog, capsys):
    assert cli.main(["--list-agents", "unhealthy"]) == 0
    out = capsys.readouterr().out
    assert "blank" in out
    blank = _entries()["blank"]
    assert blank.problems[0].detail in out


def test_list_agents_with_a_filter_nothing_matches_exits_one(catalog, capsys):
    assert cli.main(["--list-agents", "stage,suite:"]) == 1


# --- the model reads the catalog --------------------------------------------

def test_a_named_agent_tool_leads_with_its_description_and_kind(home):
    _agent(home, "persona", manifest="description: Talks with the owner about books.\nkind: chat\n")
    _agent(home, "undeclared")
    tools = {tool.name: tool for tool in registry_for_roots(paths.agent_roots()).tools}
    base = subagents.named_agent_tool("undeclared").description
    assert tools["undeclared"].description == base
    persona_text = tools["persona"].description
    assert persona_text.startswith("Talks with the owner about books.")
    assert persona_text.endswith(subagents.named_agent_tool("persona").description)
    assert len(persona_text) > len("Talks with the owner about books.\n\n") + len(
        subagents.named_agent_tool("persona").description)


@pytest.mark.parametrize("kind", ["subagent", "chat", "benchmark", "stage"])
def test_every_kind_renders_in_the_named_agent_description(kind):
    descriptions.reset_cache()
    text = subagents.named_agent_tool("x", about="About x.", kind=kind).description
    assert text.startswith("About x.") and "{{" not in text and "<!--" not in text


def test_a_run_of_a_namespace_is_an_unknown_agent(home):
    _agent(home, "bench:web-art")
    with pytest.raises(ValueError, match="unknown agent 'bench'"):
        cfg = config.from_env(agent_id="bench", save_session=False)
        persona.load_configured_prompt_spec(cfg, expand=False)
