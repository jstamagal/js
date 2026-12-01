"""Agents living in the operator's config dirs must become tools.

Regression for: `js -p "foo"` printing

    js: tool selector 'reviewer' matched no tool; ignoring

for every agent under ~/.config/js/agents. The run's registry was a module-level
registry built with NO prompt roots, so only the js repo's own prompts/ dir was ever
scanned; cfg.prompt_roots reached the builder solely on the lock_subagent_model branch.

These tests go through run_assembly.registry_for rather than calling build_default_registry with
an explicit path — a test that passes the path directly cannot catch this bug, because
the bug was that the path was never passed.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import run_assembly
from js.toolkit import ToolContext, subagents
from js.toolkit.registry import registry_for_roots


def _agent_dir(root: Path, name: str) -> Path:
    agent = root / name
    agent.mkdir(parents=True)
    (agent / "01-prompt.md").write_text("You are a test agent.\n", encoding="utf-8")
    return agent


def _cfg(roots: tuple[Path, ...], *, lock: bool = False) -> SimpleNamespace:
    return SimpleNamespace(prompt_roots=roots, lock_subagent_model=lock)


def test_agent_in_a_config_root_becomes_a_selectable_tool(tmp_path):
    root = tmp_path / "agents"
    _agent_dir(root, "reviewer")

    registry = run_assembly.registry_for(_cfg((root,)))

    assert registry.resolve("reviewer") is not None
    assert "reviewer" in registry.select(["reviewer:lazy"]).by_name


def _dispatched_agent(registry, tool_name, **args):
    async def worker(idx, total, item, context, cfg, tools, agent_id, *rest):
        return agent_id

    ctx = ToolContext()
    ctx.config = _cfg(())
    ctx.subagent_assembly = subagents.SubagentAssembly(
        registry_factory=lambda *a, **kw: registry, worker=worker)
    tool = registry.resolve(tool_name)
    return asyncio.run(subagents.dispatch_fan_out_async(tool, {"tasks": ["test"], **args}, ctx))


def test_nested_agent_tool_selects_and_dispatches_its_qualified_id(tmp_path):
    _agent_dir(tmp_path, "meta")
    _agent_dir(tmp_path, "meta/workflow-creator")
    registry = registry_for_roots((tmp_path,)).select(["meta:eager", "meta__workflow-creator:eager"])

    assert _dispatched_agent(registry, "meta") == "meta"
    child = registry.resolve("meta__workflow-creator")
    assert child.openai_spec()["function"]["name"] == "meta__workflow-creator"
    assert _dispatched_agent(registry, child.name) == "meta:workflow-creator"


def test_flat_agent_keeps_a_tool_name_shared_with_a_nested_agent(tmp_path, capsys):
    _agent_dir(tmp_path, "meta__worker")
    _agent_dir(tmp_path, "meta/worker")
    registry = registry_for_roots((tmp_path,))

    assert _dispatched_agent(registry, "meta__worker") == "meta__worker"
    assert _dispatched_agent(registry, "task", agent_id="meta:worker") == "meta:worker"
    assert "meta:worker" in capsys.readouterr().err


def test_ambiguous_nested_tool_name_is_available_only_via_task(tmp_path, capsys):
    _agent_dir(tmp_path, "one/two__three")
    _agent_dir(tmp_path, "one__two/three")
    registry = registry_for_roots((tmp_path,))

    assert registry.resolve("one__two__three") is None
    warning = capsys.readouterr().err
    for agent_id in ("one:two__three", "one__two:three"):
        assert agent_id in warning
        assert _dispatched_agent(registry, "task", agent_id=agent_id) == agent_id


def test_nested_tool_names_fit_the_provider_limit(tmp_path, capsys):
    fits = "w" * 58
    _agent_dir(tmp_path, f"meta/{fits}")
    _agent_dir(tmp_path, f"meta/{fits}x")
    registry = registry_for_roots((tmp_path,))

    assert registry.resolve(f"meta__{fits}") is not None
    assert registry.resolve(f"meta__{fits}x") is None
    assert f"meta:{fits}x" in capsys.readouterr().err


def test_selector_for_a_config_agent_does_not_warn(tmp_path, capsys):
    root = tmp_path / "agents"
    _agent_dir(root, "triage")

    run_assembly.registry_for(_cfg((root,))).select(["triage:lazy"])

    assert capsys.readouterr().err == ""


def test_locked_subagent_model_still_sees_config_agents(tmp_path):
    """The locked branch already passed prompt_roots; it must keep doing so."""
    root = tmp_path / "agents"
    _agent_dir(root, "coder")

    registry = run_assembly.registry_for(_cfg((root,), lock=True))

    assert registry.resolve("coder") is not None
    assert "model" not in registry.resolve("task").params


def test_later_roots_shadow_earlier_ones(tmp_path):
    early, late = tmp_path / "early", tmp_path / "late"
    _agent_dir(early, "research")
    _agent_dir(late, "research")

    registry = run_assembly.registry_for(_cfg((early, late)))

    assert len([t for t in registry.tools if t.name == "research"]) == 1


def test_cache_does_not_leak_between_different_roots(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    _agent_dir(one, "alpha_agent")
    _agent_dir(two, "beta_agent")

    first = registry_for_roots((one,))
    second = registry_for_roots((two,))

    assert first is not second
    assert first.resolve("alpha_agent") is not None
    assert first.resolve("beta_agent") is None
    assert second.resolve("beta_agent") is not None
    assert second.resolve("alpha_agent") is None


def test_cache_returns_the_same_registry_for_the_same_roots(tmp_path):
    root = tmp_path / "agents"
    _agent_dir(root, "stable_agent")

    assert registry_for_roots((root,)) is registry_for_roots((root,))


def test_flags_are_part_of_the_cache_key(tmp_path):
    root = tmp_path / "agents"
    _agent_dir(root, "flagged_agent")

    with_override = registry_for_roots((root,), flags=("model_override",))
    without = registry_for_roots((root,), flags=())

    assert with_override is not without
    assert "model" in with_override.resolve("task").params
    assert "model" not in without.resolve("task").params


def test_agent_shadowing_a_builtin_tool_name_warns(tmp_path, capsys):
    """A directory named after a builtin can never be selected; say so out loud."""
    root = tmp_path / "agents"
    _agent_dir(root, "read")

    registry = registry_for_roots((root,))

    assert registry.resolve("read").name == "read"
    warning = capsys.readouterr().err
    assert "read" in warning and str(root) in warning


def test_every_directory_in_a_root_is_an_agent(tmp_path):
    root = tmp_path / "agents"
    (root / "notesonly").mkdir(parents=True)
    (root / "notesonly" / "notes.txt").write_text("not a prompt\n", encoding="utf-8")
    (root / "manifestonly").mkdir(parents=True)
    (root / "manifestonly" / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (root / "empty").mkdir(parents=True)
    (root / "plainfile").write_text("not a directory\n", encoding="utf-8")

    registry = registry_for_roots((root,))
    assert registry.resolve("notesonly") is not None
    assert registry.resolve("manifestonly") is not None
    assert registry.resolve("empty") is not None
    assert registry.resolve("plainfile") is None


def test_unreachable_agent_dir_is_skipped_not_fatal(tmp_path, monkeypatch, capsys):
    """A symlinked agent on a sleeping automount host stats as ENODEV.

    Seen live: ~/.config/js/agents/research -> ~/darkstar/... with darkstar's lid
    closed killed every `js -p` run with OSError before the model was called.
    """
    import errno

    root = tmp_path / "agents"
    _agent_dir(root, "alive")
    dead = _agent_dir(root, "asleep")

    real_is_dir = Path.is_dir

    def is_dir(self, *args, **kwargs):
        if self == dead:
            raise OSError(errno.ENODEV, "No such device", str(self))
        return real_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", is_dir)

    registry = run_assembly.registry_for(_cfg((root,)))

    assert registry.resolve("alive") is not None
    assert registry.resolve("asleep") is None
    assert "asleep" in capsys.readouterr().err


def test_symlinked_agent_is_a_tool_before_its_target_is_checked(tmp_path, monkeypatch, capsys):
    """A top-level agent symlink is named a tool before its target is touched,
    so an unreachable target costs only the agents nested beneath it.

    Seen live: sheape lists `research` (-> ~/darkstar/..., lid closed).
    """
    root = tmp_path / "agents"
    target = _agent_dir(tmp_path / "elsewhere", "research")
    root.mkdir()
    link = root / "research"
    link.symlink_to(target)

    real_is_dir, real_glob = Path.is_dir, Path.glob

    def is_dir(self, *args, **kwargs):
        assert self != link, f"followed {self}"
        return real_is_dir(self, *args, **kwargs)

    def glob(self, *args, **kwargs):
        assert self != link, f"globbed {self}"
        return real_glob(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    monkeypatch.setattr(Path, "glob", glob)

    from js.toolkit.registry import _agent_tools

    names = [tool.name for tool in _agent_tools(root, set())]

    assert names == ["research"]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("hops", ["direct", "chain", "parent"])
def test_a_symlinked_agent_on_a_network_mount_is_a_tool_and_is_not_read_through(tmp_path, monkeypatch, hops):
    """Seen live: an agent linked to a host with its lid closed stalled every run 5s."""
    from js import jail, paths

    root = tmp_path / "agents"
    remote = tmp_path / "remote"
    _agent_dir(remote / "group", "leaf")
    (root / "local").mkdir(parents=True)
    target = remote / "group"
    intermediates = set()
    if hops == "chain":
        alias = tmp_path / "group_alias"
        alias.symlink_to(target)
        target = alias
        intermediates.add(alias)
    if hops == "parent":
        alias = tmp_path / "remote_alias"
        alias.symlink_to(remote)
        target = alias / "group"
        intermediates.add(alias)
    (root / "group").symlink_to(target)
    (root / "local" / "remote_leaf").symlink_to(Path(os.path.relpath(target, root / "local")) / "leaf")
    source_link = root / "local" / "source_link" / "01-prompt.md"
    source_link.parent.mkdir()
    source_link.symlink_to(target / "leaf" / "01-prompt.md")
    direct_mount = root / "mounted"
    _agent_dir(direct_mount, "leaf")
    monkeypatch.setattr(jail, "_mounts", lambda: [
        jail._Mount("0:1", Path("/"), remote, "nfs4"),
        jail._Mount("0:2", Path("/"), direct_mount, "nfs4"),
    ])
    real_iterdir, real_stat = Path.iterdir, Path.stat
    read: list[Path] = []
    links = {root / "group", root / "local" / "remote_leaf", source_link, *intermediates}

    def on_mount(path):
        return path.is_relative_to(remote) or path.is_relative_to(direct_mount)

    def iterdir(self):
        if self in links or on_mount(self):
            read.append(self)
        return real_iterdir(self)

    def stat(self, *args, **kwargs):
        if on_mount(self) or (self in links and kwargs.get("follow_symlinks", True)):
            read.append(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "stat", stat)

    assert [name for name, _ in paths.walk_agent_dirs(root)] == ["group", "local"]
    assert paths.agent_names((root,)) == ["group", "local"]
    assert read == []


@pytest.mark.parametrize("link", ["directory", "source"])
def test_an_agent_whose_nested_agent_is_on_a_network_mount_is_selected_without_reading_it(
        tmp_path, monkeypatch, link):
    from js import jail, paths

    root = tmp_path / "agents"
    remote = tmp_path / "remote"
    _agent_dir(remote, "leaf")
    top = root / "top"
    top.mkdir(parents=True)
    if link == "directory":
        (top / "leaf").symlink_to(remote / "leaf")
    else:
        (top / "leaf").mkdir()
        (top / "leaf" / "01-prompt.md").symlink_to(remote / "leaf" / "01-prompt.md")
    monkeypatch.setattr(jail, "_mounts", lambda: [jail._Mount("0:1", Path("/"), remote, "nfs4")])
    real_iterdir, real_stat = Path.iterdir, Path.stat
    read: list[Path] = []

    def iterdir(self):
        if self.resolve().is_relative_to(remote):
            read.append(self)
        return real_iterdir(self)

    def stat(self, *args, **kwargs):
        if kwargs.get("follow_symlinks", True) and self.resolve().is_relative_to(remote):
            read.append(self)
        return real_stat(self, *args, **kwargs)

    def following(real):
        def check(self, *args, **kwargs):
            if kwargs.get("follow_symlinks", True) and self.resolve().is_relative_to(remote):
                read.append(self)
            return real(self, *args, **kwargs)
        return check

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(Path, "is_dir", following(Path.is_dir))
    monkeypatch.setattr(Path, "is_file", following(Path.is_file))

    assert [name for name, _ in paths.walk_agent_dirs(root)] == ["top"]
    assert paths.agent_dirs("top", (root,)) == (top,)
    assert read == []


def test_unreadable_nested_agent_manifest_does_not_hide_descendants(tmp_path, monkeypatch):
    import errno

    from js import paths

    root = tmp_path / "agents"
    leaf = _agent_dir(root / "meta" / "group", "leaf")
    manifest = leaf.parent / "agent.yaml"
    manifest.symlink_to(tmp_path / "unreadable" / "agent.yaml")
    real_is_file = Path.is_file

    def is_file(self, *args, **kwargs):
        if self == manifest:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)
    errors = []
    assert dict(paths.walk_agent_dirs(root, on_error=errors.append)) == {"meta:group:leaf": leaf}
    assert [error.filename for error in errors] == [str(manifest)]
    names, tools = _listed_and_tools(root)
    assert "meta:group:leaf" in names
    assert "meta__group__leaf" in tools


@pytest.mark.parametrize("filename", ["agent.yaml", "01-prompt.md"])
def test_dangling_nested_agent_source_does_not_shadow_the_lower_layer(tmp_path, filename):
    from js import paths

    stock, project = tmp_path / "stock", tmp_path / "project"
    working = _agent_dir(stock / "group", "child")
    broken = project / "group" / "child"
    broken.mkdir(parents=True)
    (broken / filename).symlink_to("missing")

    assert paths.agent_dirs("group:child", (stock, project)) == (working,)
    assert paths.agent_names((project,)) == ["group"]


def test_selecting_an_unreachable_agent_stops_with_a_plain_error(tmp_path, monkeypatch):
    """Skipping is only for the startup scan. `js -a asleep` and a task child
    on `asleep` must stop, cleanly: ENODEV becomes a ValueError, which the task
    worker returns as `ERROR could not load agent ...` to the calling agent."""
    import errno

    import pytest

    from js import paths

    root = tmp_path / "agents"
    dead = _agent_dir(root, "asleep")
    real_is_dir = Path.is_dir

    def is_dir(self, *args, **kwargs):
        if self == dead:
            raise OSError(errno.ENODEV, "No such device", str(self))
        return real_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", is_dir)

    with pytest.raises(ValueError, match="asleep.*No such device"):
        paths.agent_dirs("asleep", (tmp_path / "repo", root, tmp_path / "project"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list an unreadable directory")
def test_an_unlistable_project_agent_does_not_fall_back(tmp_path):
    """A project agent whose directory cannot be listed must not become the
    global agent of the same name, which would run a different agent silently."""
    from js import paths

    repo_root = tmp_path / "repo" / "prompts"
    global_root = tmp_path / "global" / "agents"
    project_root = tmp_path / "project" / ".js" / "etc" / "agents"
    _agent_dir(repo_root, "worker")
    _agent_dir(global_root, "worker")
    project_agent = _agent_dir(project_root, "worker")

    project_agent.chmod(0)
    try:
        with pytest.raises(ValueError, match="worker.*Permission denied"):
            paths.agent_dirs("worker", (repo_root, global_root, project_root))
    finally:
        project_agent.chmod(0o700)


def _listed_and_tools(root: Path) -> tuple[list[str], set[str]]:
    from js import paths
    from js.toolkit.registry import _agent_tools

    return paths.agent_names((root,)), {tool.name for tool in _agent_tools(root, set())}


def test_an_agent_beneath_a_symlinked_group_is_listed_and_a_tool(tmp_path):
    """Discovery agrees with lookup: what `js -a meta:writer` runs is listed and has a tool."""
    from js import paths

    root = tmp_path / "agents"
    root.mkdir()
    writer = _agent_dir(tmp_path / "somewhere" / "meta", "writer")
    (root / "meta").symlink_to(writer.parent)

    names, tools = _listed_and_tools(root)

    assert paths.agent_dirs("meta:writer", (root,)) == (root / "meta" / "writer",)
    assert "meta:writer" in names
    assert "meta__writer" in tools


def test_a_nested_symlink_to_a_directory_without_agent_files_is_not_an_agent(tmp_path):
    """Below the top level a symlinked directory passes the test a real one does."""
    from js import paths

    root = tmp_path / "agents"
    (root / "meta").mkdir(parents=True)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "notes.txt").write_text("not an agent file\n", encoding="utf-8")
    (root / "meta" / "docs").symlink_to(docs)
    group = tmp_path / "group"
    _agent_dir(group, "leaf")
    (root / "meta" / "group").symlink_to(group)

    names, tools = _listed_and_tools(root)

    assert "meta:docs" not in names and "meta__docs" not in tools
    assert "meta:group" not in names and "meta__group" not in tools
    assert "meta:group:leaf" in names and "meta__group__leaf" in tools
    with pytest.raises(ValueError):
        paths.agent_dirs("meta:docs", (root,))


def test_a_symlink_back_up_the_tree_ends_discovery(tmp_path):
    root = tmp_path / "agents"
    leaf = _agent_dir(root / "meta", "leaf")
    (leaf / "loop").symlink_to(root / "meta")
    (root / "back").symlink_to(root)

    names, _ = _listed_and_tools(root)

    assert names == ["back", "meta:leaf"]


def test_an_unlistable_symlinked_agent_target_stays_a_tool_silently(tmp_path, monkeypatch, capsys):
    """Listing a top-level link's target looks for nested agents only; a
    sleeping mount behind it keeps the agent's tool and prints nothing."""
    import errno

    root = tmp_path / "agents"
    target = _agent_dir(tmp_path / "elsewhere", "research")
    root.mkdir()
    link = root / "research"
    link.symlink_to(target)
    real_iterdir = Path.iterdir

    def iterdir(self):
        if self == link:
            raise OSError(errno.ENODEV, "No such device", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)

    names, tools = _listed_and_tools(root)

    assert names == ["research"] and tools == {"research"}
    assert capsys.readouterr().err == ""


def _bucket_root(tmp_path: Path) -> Path:
    root = tmp_path / "agents"
    _agent_dir(root, "reviewer")
    (root / "reviewer" / "agent.yaml").write_text("description: Reviews a change.\n", encoding="utf-8")
    _agent_dir(root, "subagents/coder")
    (root / "subagents" / "coder" / "agent.yaml").write_text("description: Writes code.\n", encoding="utf-8")
    _agent_dir(root, "subagents/triage")
    _agent_dir(root, "subagents/worker")
    _agent_dir(root, "subagents/research/deep")
    return root


def _offered(root: Path, agents_dir: str | None) -> tuple[tuple[str, str], ...]:
    from js.toolkit.registry import _agent_directories, described_agents

    return described_agents(_agent_directories(root), agents_dir)


def test_agents_dir_offers_only_its_agents_by_short_name(tmp_path):
    root = _bucket_root(tmp_path)

    assert _offered(root, "subagents") == (
        ("coder", "Writes code."), ("research:deep", ""), ("triage", ""), ("worker", ""))


def test_agents_dir_unset_or_without_agents_offers_described_agents(tmp_path):
    root = _bucket_root(tmp_path)
    (root / "empty").mkdir()
    for agents_dir in ("", None, "empty", "missing"):
        assert _offered(root, agents_dir) == (("reviewer", "Reviews a change."), ("subagents:coder", "Writes code."))


def test_agents_dir_setting_reaches_the_task_description(tmp_path):
    from js import turn_settings

    root = _bucket_root(tmp_path)
    assert turn_settings.project({"SUBAGENT_AGENTS_DIR": "subagents"})["subagent_agents_dir"] == "subagents"
    assert turn_settings.project({})["subagent_agents_dir"] is None

    cfg = SimpleNamespace(prompt_roots=(root,), lock_subagent_model=False, subagent_agents_dir="subagents")
    bucketed = run_assembly.registry_for(cfg).resolve("task").description
    plain = run_assembly.registry_for(_cfg((root,))).resolve("task").description

    assert "triage" in bucketed and "triage" not in plain


def _task_agent(root: Path, agents_dir: str | None, **args) -> str:
    async def worker(idx, total, item, context, cfg, tools, agent_id, *rest):
        return agent_id

    registry = registry_for_roots((root,))
    ctx = ToolContext()
    ctx.config = _cfg((root,))
    ctx.subagent_agents_dir = agents_dir
    ctx.subagent_agent = "worker"
    ctx.subagent_assembly = subagents.SubagentAssembly(
        registry_factory=lambda *a, **kw: registry, worker=worker)
    return asyncio.run(subagents.dispatch_fan_out_async(registry.resolve("task"), {"tasks": ["test"], **args}, ctx))


def test_agents_dir_resolves_a_short_agent_id(tmp_path):
    root = _bucket_root(tmp_path)

    assert _task_agent(root, "subagents", agent_id="coder") == "subagents:coder"
    assert _task_agent(root, "subagents", agent_id="subagents:coder") == "subagents:coder"
    assert _task_agent(root, "subagents", agent_id="reviewer") == "reviewer"
    assert _task_agent(root, "subagents", agent_id="research:deep") == "subagents:research:deep"
    assert _task_agent(root, None, agent_id="coder") == "coder"


def test_agents_dir_leaves_the_default_agent_alone(tmp_path):
    root = _bucket_root(tmp_path)

    assert _task_agent(root, "subagents") == "worker"
