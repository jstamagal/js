"""The agents of the operator's config roots reach the task tool.

Regression for: `js -p "foo"` printing

    js: tool selector 'reviewer' matched no tool; ignoring

for every agent under ~/.config/js/agents. The run's registry was a module-level
registry built with NO prompt roots, so only the js repo's own prompts/ dir was ever
scanned; cfg.prompt_roots reached the builder solely on the lock_subagent_model branch.
Agents are no longer tools; the same roots now give the task tool its list of the
agents under `subagents/`, and these tests check that list.

These tests go through run_assembly.registry_for rather than calling build_default_registry with
an explicit path — a test that passes the path directly cannot catch this bug, because
the bug was that the path was never passed.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import paths, run_assembly
from js.toolkit import ToolContext, subagents
from js.toolkit.registry import _agent_directories, described_agents, registry_for_roots


def _agent_dir(root: Path, name: str) -> Path:
    agent = root / name
    agent.mkdir(parents=True)
    (agent / "01-prompt.md").write_text("You are a test agent.\n", encoding="utf-8")
    return agent


def _described(root: Path, name: str, description: str) -> Path:
    agent = _agent_dir(root, name)
    (agent / "agent.yaml").write_text(f"description: {description}\n", encoding="utf-8")
    return agent


def _cfg(roots: tuple[Path, ...], *, lock: bool = False) -> SimpleNamespace:
    return SimpleNamespace(prompt_roots=roots, lock_subagent_model=lock)


def _task_text(registry) -> str:
    return registry.resolve("task").description


def test_a_subagent_in_a_config_root_is_in_the_task_list_and_no_agent_is_a_tool(tmp_path):
    root = tmp_path / "agents"
    _described(root, "subagents/reviewer", "Reviews a change.")
    _described(root, "chatty", "Talks to the operator.")

    registry = run_assembly.registry_for(_cfg((root,)))

    assert "reviewer" in _task_text(registry) and "Reviews a change." in _task_text(registry)
    assert "chatty" not in _task_text(registry)
    assert registry.resolve("reviewer") is None and registry.resolve("chatty") is None
    assert not [tool for tool in registry.tools if tool.source == "agent"]


def test_locked_subagent_model_still_sees_config_agents(tmp_path):
    """The locked branch already passed prompt_roots; it must keep doing so."""
    root = tmp_path / "agents"
    _agent_dir(root, "subagents/locked_agent")

    registry = run_assembly.registry_for(_cfg((root,), lock=True))

    assert "locked_agent" in _task_text(registry)
    assert "model" not in registry.resolve("task").params


def test_later_roots_shadow_earlier_ones(tmp_path):
    early, late = tmp_path / "early", tmp_path / "late"
    _described(early, "subagents/research", "Early research.")
    _described(late, "subagents/research", "Late research.")

    text = _task_text(run_assembly.registry_for(_cfg((early, late))))

    assert "Late research." in text and "Early research." not in text


def test_cache_does_not_leak_between_different_roots(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    _agent_dir(one, "subagents/alpha_agent")
    _agent_dir(two, "subagents/beta_agent")

    first = registry_for_roots((one,))
    second = registry_for_roots((two,))

    assert first is not second
    assert "alpha_agent" in _task_text(first) and "beta_agent" not in _task_text(first)
    assert "beta_agent" in _task_text(second) and "alpha_agent" not in _task_text(second)


def test_cache_returns_the_same_registry_for_the_same_roots(tmp_path):
    root = tmp_path / "agents"
    _agent_dir(root, "subagents/stable_agent")

    assert registry_for_roots((root,)) is registry_for_roots((root,))


def test_flags_are_part_of_the_cache_key(tmp_path):
    root = tmp_path / "agents"
    _agent_dir(root, "subagents/flagged_agent")

    with_override = registry_for_roots((root,), flags=("model_override",))
    without = registry_for_roots((root,), flags=())

    assert with_override is not without
    assert "model" in with_override.resolve("task").params
    assert "model" not in without.resolve("task").params


def test_every_directory_in_a_root_is_an_agent(tmp_path):
    root = tmp_path / "agents"
    (root / "notesonly").mkdir(parents=True)
    (root / "notesonly" / "notes.txt").write_text("not a prompt\n", encoding="utf-8")
    (root / "manifestonly").mkdir(parents=True)
    (root / "manifestonly" / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (root / "empty").mkdir(parents=True)
    (root / "plainfile").write_text("not a directory\n", encoding="utf-8")

    assert set(_agent_directories(root)) == {"notesonly", "manifestonly", "empty"}


def test_unreachable_agent_dir_is_skipped_not_fatal(tmp_path, monkeypatch, capsys):
    """A symlinked agent on a sleeping automount host stats as ENODEV.

    Seen live: ~/.config/js/agents/research -> a mount of a laptop with its lid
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

    run_assembly.registry_for(_cfg((root,)))
    assert "asleep" in capsys.readouterr().err

    assert set(_agent_directories(root)) == {"alive"}


def test_symlinked_agent_is_found_before_its_target_is_checked(tmp_path, monkeypatch, capsys):
    """A top-level agent symlink is found before its target is touched,
    so an unreachable target costs only the agents nested beneath it.

    Seen live: sheape lists `research` (-> a sleeping laptop's mount).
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

    assert list(_agent_directories(root)) == ["research"]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("hops", ["direct", "chain", "parent"])
def test_a_symlinked_agent_on_a_network_mount_is_listed_and_is_not_read_through(tmp_path, monkeypatch, hops):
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
    assert sorted(paths.agent_names((root,))) == ["group", "local"]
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

    def on_remote(path: Path) -> bool:
        # os.path.realpath, not Path.resolve: on Python 3.12 resolve() calls
        # the Path.stat patched below, which would call it again without end.
        return Path(os.path.realpath(path)).is_relative_to(remote)

    def iterdir(self):
        if on_remote(self):
            read.append(self)
        return real_iterdir(self)

    def stat(self, *args, **kwargs):
        if kwargs.get("follow_symlinks", True) and on_remote(self):
            read.append(self)
        return real_stat(self, *args, **kwargs)

    def following(real):
        def check(self, *args, **kwargs):
            if kwargs.get("follow_symlinks", True) and on_remote(self):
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
    assert dict(paths.walk_agent_dirs(root, on_error=errors.append)) == {"meta/group/leaf": leaf}
    assert [error.filename for error in errors] == [str(manifest)]
    names, found = _listed(root)
    assert "meta/group/leaf" in names and "meta/group/leaf" in found


@pytest.mark.parametrize("filename", ["agent.yaml", "01-prompt.md"])
def test_dangling_nested_agent_source_does_not_shadow_the_lower_layer(tmp_path, filename):
    from js import paths

    stock, project = tmp_path / "stock", tmp_path / "project"
    working = _agent_dir(stock / "group", "child")
    broken = project / "group" / "child"
    broken.mkdir(parents=True)
    (broken / filename).symlink_to("missing")

    assert paths.agent_dirs("group/child", (stock, project)) == (working,)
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

    with pytest.raises(ValueError, match="(?=.*asleep).*No such device"):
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
        with pytest.raises(ValueError, match="(?=.*worker).*Permission denied"):
            paths.agent_dirs("worker", (repo_root, global_root, project_root))
    finally:
        project_agent.chmod(0o700)


def _listed(root: Path) -> tuple[list[str], set[str]]:
    """What `--list-agents` lists and what the registry finds, which must agree."""
    return paths.agent_names((root,)), set(_agent_directories(root))


def test_an_agent_beneath_a_symlinked_group_is_listed_and_found(tmp_path):
    """Discovery agrees with lookup: what `js -a meta/writer` runs is listed."""
    root = tmp_path / "agents"
    root.mkdir()
    writer = _agent_dir(tmp_path / "somewhere" / "meta", "writer")
    (root / "meta").symlink_to(writer.parent)

    names, found = _listed(root)

    assert paths.agent_dirs("meta/writer", (root,)) == (root / "meta" / "writer",)
    assert "meta/writer" in names and "meta/writer" in found


def test_a_nested_symlink_to_a_directory_without_agent_files_is_not_an_agent(tmp_path):
    """Below the top level a symlinked directory passes the test a real one does."""
    root = tmp_path / "agents"
    (root / "meta").mkdir(parents=True)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "notes.txt").write_text("not an agent file\n", encoding="utf-8")
    (root / "meta" / "docs").symlink_to(docs)
    group = tmp_path / "group"
    _agent_dir(group, "leaf")
    (root / "meta" / "group").symlink_to(group)

    names, found = _listed(root)

    assert "meta/docs" not in names and "meta/docs" not in found
    assert "meta/group" not in names and "meta/group" not in found
    assert "meta/group/leaf" in names and "meta/group/leaf" in found
    with pytest.raises(ValueError):
        paths.agent_dirs("meta/docs", (root,))


def test_a_symlink_back_up_the_tree_ends_discovery(tmp_path):
    root = tmp_path / "agents"
    leaf = _agent_dir(root / "meta", "leaf")
    (leaf / "loop").symlink_to(root / "meta")
    (root / "back").symlink_to(root)

    names, _ = _listed(root)

    assert sorted(names) == ["back", "meta/leaf"]


def test_an_unlistable_symlinked_agent_target_stays_found_silently(tmp_path, monkeypatch, capsys):
    """Listing a top-level link's target looks for nested agents only; a
    sleeping mount behind it keeps the agent and prints nothing."""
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

    names, found = _listed(root)

    assert names == ["research"] and found == {"research"}
    assert capsys.readouterr().err == ""


def _subagents_root(tmp_path: Path) -> Path:
    root = tmp_path / "agents"
    _described(root, "reviewer", "Reviews a change.")
    _described(root, "subagents/do", "Writes code.")
    _agent_dir(root, "subagents/triage")
    _agent_dir(root, "subagents/worker")
    _agent_dir(root, "subagents/research/deep")
    return root


def test_the_task_list_is_every_agent_under_subagents_by_its_name_there(tmp_path):
    root = _subagents_root(tmp_path)

    assert sorted(described_agents(_agent_directories(root))) == [
        ("do", "Writes code."), ("research/deep", ""), ("triage", ""), ("worker", "")]


def _task_agent(root: Path, **args) -> str:
    async def worker(idx, total, item, context, cfg, tools, agent_id, *rest):
        return agent_id

    registry = registry_for_roots((root,))
    ctx = ToolContext()
    ctx.config = _cfg((root,))
    ctx.subagent_worker = worker
    return asyncio.run(subagents.dispatch_fan_out_async(registry.resolve("task"), {"tasks": ["test"], **args}, ctx))


def test_a_task_agent_id_is_a_name_under_subagents_or_its_full_id(tmp_path):
    root = _subagents_root(tmp_path)

    assert _task_agent(root, agent_id="do") == "subagents/do"
    assert _task_agent(root, agent_id="subagents/do") == "subagents/do"
    assert _task_agent(root, agent_id="research/deep") == "subagents/research/deep"
    refused = _task_agent(root)
    assert refused.startswith("ERROR") and "agent_id" in refused
    assert {"do", "research/deep", "triage", "worker"} <= set(re.findall(r"[\w/]+", refused))
    assert "reviewer" not in refused
    for outside in ("reviewer", "subagents", "research", "do:specific"):
        assert _task_agent(root, agent_id=outside).startswith("ERROR"), outside
